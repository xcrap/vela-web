"""Two independent native servers. Postgres listens only on a private Unix socket."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from http.client import HTTPConnection
import json
import os
import select
import sqlite3
import subprocess
import time
import unittest
from urllib.parse import quote

from migrations import migrate
import services
from test_auth import ACCOUNT, APP, HERE, IDENTITY, AuthHarness
from test_auth_factors import BASE, PASSWORD, totp
from test_orm import postgres_bin

SCHEMA = HERE / "starter/database/auth_postgres.sql"
FIXTURE = 'import context\n' + APP.replace('    if request.path != "/session"', '''
    if request.path == "/limit" {
        limit = context.throttle("signup", 2, 60)
        if limit.status != 0 { return limit }
        return web.data(200, "{}")
    }
    if request.path == "/settings" {
        return web.data(200, auth.authTokens("FORM", "", "", "", auth.csrf()))
    }
    if request.path == "/flash" && auth.verify(request) && auth.flash("name", "Hello") {
        return web.data(200, "true")
    }
    if request.path != "/session"''')


@unittest.skipUnless(os.environ.get("VELA_WEB_TEST_SERVERS") == "1",
                     "set VELA_WEB_TEST_SERVERS=1 for disposable servers")
class SharedAuth(AuthHarness):
    source = FIXTURE

    @classmethod
    def psql(cls):
        return [cls.pg_bin / "psql", "-XAtq", "-v", "ON_ERROR_STOP=1",
                "-h", cls.app, "-U", "owner", "-d", "postgres"]

    @classmethod
    def sql(cls, statement):
        return subprocess.run(cls.psql(),
                              input="SET client_min_messages=warning;\n" + statement, cwd=cls.app, env=cls.pg_env,
                              check=True, text=True, stdout=subprocess.PIPE, timeout=10).stdout.strip()

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.pg_bin = postgres_bin()
        cls.pg_env = {"PATH": "/usr/bin:/bin", "HOME": str(cls.app), "TMPDIR": str(cls.app)}
        cluster = cls.app / "pgdata"
        subprocess.run([cls.pg_bin / "initdb", "-D", cluster, "-U", "owner", "--no-locale", "--encoding=UTF8",
                        "--auth-local=trust", "--auth-host=reject", "--no-sync"], cwd=cls.app, env=cls.pg_env,
                       check=True, timeout=30, stdout=subprocess.DEVNULL)
        with (cls.app / "postgres.log").open("wb") as stream:
            pg = subprocess.Popen([cls.pg_bin / "postgres", "-D", cluster, "-k", cls.app, "-c", "listen_addresses=", "-F"],
                                  cwd=cls.app, env=cls.pg_env, stdout=stream, stderr=stream)
        cls.addClassCleanup(cls.stop_postgres, pg)
        for _ in range(150):
            if pg.poll() is not None:
                raise RuntimeError((cls.app / "postgres.log").read_text())
            if subprocess.run([cls.pg_bin / "pg_isready", "-h", cls.app, "-U", "owner", "-d", "postgres"],
                              cwd=cls.app, env=cls.pg_env, capture_output=True, timeout=5).returncode == 0:
                break
            time.sleep(0.1)
        else:
            raise TimeoutError("Isolated authentication server did not start")
        cls.sql(SCHEMA.read_text() + """
            CREATE ROLE app LOGIN;
            GRANT USAGE ON SCHEMA vela_auth TO app;
            GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA vela_auth TO app;
            REVOKE INSERT, UPDATE, DELETE ON vela_auth.auth_schema, vela_auth.auth_permissions FROM app;
            GRANT USAGE ON ALL SEQUENCES IN SCHEMA vela_auth TO app;
        """)
        cls.url = f"postgresql://app@/postgres?host={quote(str(cls.app), safe='')}"

    @staticmethod
    def stop_postgres(pg):
        if pg.poll() is None:
            pg.terminate()
            try:
                pg.wait(timeout=10)
            except subprocess.TimeoutExpired:
                pg.kill()
                pg.wait()

    def environment(self):
        env = {k: v for k, v in super().environment().items() if not k.startswith("PG")}
        return dict(env, VELA_AUTH_DATABASE_URL=self.url, VELA_WORKERS="1", HOME=str(self.app))

    def setUp(self):
        self.sql("TRUNCATE vela_auth.auth_users, vela_auth.auth_sessions, vela_auth.auth_attempts, "
                 "vela_auth._vx_limits RESTART IDENTITY CASCADE")
        super().setUp()
        self.peer = peer = AuthHarness()
        self.addCleanup(peer.doCleanups)
        peer.app = self.app
        peer.program = self.program
        peer.database = self.app / "other-volume" / self.database.name
        peer.database.parent.mkdir(exist_ok=True)
        migrate(peer.app, peer.database)
        services.prepare(peer.database)
        peer.db = sqlite3.connect(peer.database)
        peer.addCleanup(peer.db.close)
        peer.start_worker(self.environment())

    def test_session_rotation_flash_and_logout(self):
        peer = self.peer
        guest, csrf = self.session()
        name = "Lagoa 🐋 ' ? $"
        self.request(200, "/session", guest, csrf, {"name": name})
        self.assertEqual(peer.request(200, "/session", guest)[1], name)
        peer.request(403, "/auth/register", guest, data=ACCOUNT)
        cookie, who = peer.request(201, "/auth/register", guest, csrf, ACCOUNT)
        self.assertEqual(who, IDENTITY)
        self.request(401, "/auth/me", guest)
        self.request(404, "/session", cookie)
        _, token = self.session(cookie)
        self.assertEqual(peer.session(cookie), (cookie, token))
        self.request(200, "/flash", cookie, token, {})
        self.assertEqual(peer.request(200, "/session", cookie)[1], "Hello")
        self.request(404, "/session", cookie)
        peer.request(200, "/auth/logout", cookie, token, {})
        self.request(401, "/auth/me", cookie)
        self.assertEqual(self.sql("SELECT count(*) FROM vela_auth.auth_sessions"), "0")
        for volume in (peer.db, self.db):
            for table in ("auth_sessions", "auth_users", "auth_values", "auth_attempts"):
                self.assertEqual(volume.execute(f"SELECT count(*) FROM {table}").fetchone(), (0,))

    def test_abilities_and_revocation(self):
        peer = self.peer
        cookie, _ = self.register()
        self.sql("INSERT INTO vela_auth.auth_permissions VALUES (1,'admin')")
        peer.request(401, "/auth/me", cookie)
        cookie, _ = peer.request(200, "/auth/login", *self.session(), ACCOUNT)
        session = self.session(cookie)
        _, item = self.request(201, "/auth/tokens", *session, {"name": "Field", "abilities": ["admin"]})
        bearer = "Bearer " + item.pop("token")
        self.assertEqual(peer.request(200, "/auth/tokens", *session)[1], [item])
        self.assertEqual(peer.request(200, "/settings", cookie)[1]["tokens"][0]["access"], "admin")
        peer.request(200, "/auth/admin", auth=bearer)
        self.sql("DELETE FROM vela_auth.auth_permissions")
        self.request(401, "/auth/me", cookie)
        peer.request(401, "/auth/me", auth=bearer)

    def test_throttles_and_expiry(self):
        peer = self.peer
        cookie, _ = self.register()
        self.sql("UPDATE vela_auth.auth_sessions SET last_used=last_used-1801")
        peer.request(401, "/auth/me", cookie)
        for host in (self, peer, self, peer, self):
            host.request(401, "/auth/login", *host.session(), dict(ACCOUNT, password="wrong"))
        peer.request(429, "/auth/login", *self.session(), ACCOUNT)
        self.request(200, "/limit")
        peer.request(200, "/limit")
        self.request(429, "/limit")
        self.sql("UPDATE vela_auth._vx_limits SET expires=0")
        peer.request(200, "/limit")
        for volume in (peer.db, self.db):
            self.assertEqual(volume.execute("SELECT count(*) FROM _vx_limits").fetchone(), (0,))

    def test_local_outbox_and_shared_recovery(self):
        peer = self.peer
        cookie, _ = self.register()
        guest = peer.session()
        self.request(202, "/auth/password/forgot", *guest, ACCOUNT)
        code = self.db.execute("SELECT body FROM _vx_mail").fetchone()[0].splitlines()[-1]
        new = dict(ACCOUNT, password="uma frase ainda mais comprida")
        with peer.db:
            peer.db.execute("CREATE TRIGGER offline BEFORE INSERT ON _vx_mail "
                            "BEGIN SELECT RAISE(ABORT, 'outbox offline'); END")
        peer.request(500, "/auth/password/reset", *guest, dict(new, token=code))
        self.request(200, "/auth/me", cookie)
        with peer.db:
            peer.db.execute("DROP TRIGGER offline")
        peer.request(200, "/auth/password/reset", *guest, dict(new, token=code))
        self.request(422, "/auth/password/reset", *guest, dict(new, token=code))
        self.request(401, "/auth/me", cookie)
        self.request(200, "/auth/login", *guest, new)
        self.assertEqual(peer.db.execute("SELECT subject FROM _vx_mail").fetchall(), [("Password changed",)])

    def during_email_change(self, request, *, change_first):
        change = "UPDATE vela_auth.auth_users SET email='new@example.org' WHERE id=1"
        lock = change + " RETURNING id" if change_first else "SELECT id FROM vela_auth.auth_users WHERE id=1 FOR UPDATE"
        with ThreadPoolExecutor(max_workers=1) as pool, subprocess.Popen(
                self.psql(), cwd=self.app, env=self.pg_env, text=True,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE) as editor:
            editor.stdin.write(f"BEGIN; SET LOCAL lock_timeout='500ms'; {lock};\n")
            editor.stdin.flush()
            self.assertTrue(select.select([editor.stdout], [], [], 5)[0])
            self.assertEqual(editor.stdout.readline().strip(), "1")
            pending = pool.submit(request)
            # Wait for the worker to reach the held row, not an arbitrary sleep.
            for _ in range(60):
                if pending.done() or self.sql("SELECT EXISTS(SELECT FROM pg_stat_activity WHERE usename='app' "
                                              "AND cardinality(pg_blocking_pids(pid))>0)") == "t":
                    break
                time.sleep(0.01)
            else:
                self.fail("Recovery request never reached the locked account")
            editor.communicate(("" if change_first else change + "; ") + "COMMIT;\n", timeout=5)
            self.assertEqual(editor.returncode, 0)
            pending.result(timeout=10)

    def test_recovery_does_not_send_to_a_previous_address(self):
        self.register()
        guest = self.peer.session()
        self.during_email_change(lambda: self.request(202, "/auth/password/forgot", *guest, ACCOUNT),
                                 change_first=True)
        self.assertEqual(self.sql("SELECT count(*) FROM vela_auth.auth_codes"), "0")
        self.assertEqual(self.db.execute("SELECT count(*) FROM _vx_mail").fetchone(), (0,))
        self.request(202, "/auth/password/forgot", *guest, dict(ACCOUNT, email="new@example.org"))
        self.assertEqual(self.db.execute("SELECT recipient FROM _vx_mail").fetchall(), [("new@example.org",)])

    def test_verification_waits_for_account_before_consuming_code(self):
        self.register()
        guest = self.session()
        self.request(202, "/auth/email/send", *guest, ACCOUNT)
        code = self.db.execute("SELECT body FROM _vx_mail").fetchone()[0].splitlines()[-1]
        self.during_email_change(lambda: self.peer.request(422, "/auth/email/verify", *guest, {"token": code}),
                                 change_first=False)
        self.assertEqual(self.sql("SELECT email FROM vela_auth.auth_users WHERE verified_at IS NULL"), "new@example.org")
        self.assertEqual(self.sql("SELECT count(*) FROM vela_auth.auth_codes"), "0")

    def test_shared_authenticator_migration(self):
        session = self.register()
        _, setup = self.request(200, BASE + "/enroll", *session, PASSWORD)
        code = totp(setup["secret"], int(time.time()) // 30)
        self.peer.request(200, BASE + "/confirm", *session, {"code": code})
        self.assertEqual(self.rewrap(), {"store": "postgresql", "mode": "plan", "confirmed": 1,
                                         "pending": 0, "needs_rewrap": 1, "updated": 0})
        self.rewrap(apply=True, previous=False, fail=True)
        self.assertEqual(self.rewrap(apply=True)["updated"], 1)
        self.assertEqual(self.rewrap(previous=False)["needs_rewrap"], 0)
        self.assertEqual(self.db.execute("SELECT count(*) FROM auth_factors").fetchone(), (0,))
        self.rotate(previous=False)
        cookie, _ = self.request(202, "/auth/login", *self.session(), ACCOUNT)
        code = totp(setup["secret"], int(time.time()) // 30 + 1)
        self.request(200, BASE + "/challenge", *self.session(cookie), {"code": code})

    def test_cross_host_challenge(self):
        peer = self.peer
        session = self.register()
        _, setup = self.request(200, BASE + "/enroll", *session, PASSWORD)
        code = totp(setup["secret"], int(time.time()) // 30)
        _, result = peer.request(200, BASE + "/confirm", *session, {"code": code})
        proof = {"code": result["recovery_codes"][0]}
        for status in (200, 422):
            pending, _ = self.request(202, "/auth/login", *peer.session(), ACCOUNT)
            peer.request(status, BASE + "/challenge", *self.session(pending), proof)

    def test_one_time_proof_and_limits_are_atomic(self):
        self.register()
        session = self.session()
        self.peer.request(202, "/auth/email/send", *session, ACCOUNT)
        proof = self.peer.db.execute("SELECT body FROM _vx_mail").fetchone()[0].splitlines()[-1]
        sessions = [self.session(), self.peer.session()]

        def verify(index):
            host = (self, self.peer)[index]
            cookie, token = sessions[index]
            with closing(HTTPConnection("127.0.0.1", host.port, timeout=10)) as client:
                client.request("POST", "/auth/email/verify", json.dumps({"token": proof}),
                               {"Content-Type": "application/json", "Cookie": cookie, "X-CSRF-Token": token})
                return client.getresponse().status

        def limit(index):
            with closing(HTTPConnection("127.0.0.1", (self, self.peer)[index % 2].port, timeout=10)) as client:
                client.request("GET", "/limit")
                return client.getresponse().status

        with ThreadPoolExecutor(max_workers=4) as pool:
            self.assertCountEqual(pool.map(verify, range(2)), [200, 422])
            self.assertCountEqual(pool.map(limit, range(8)), [200] * 2 + [429] * 6)

    def test_disconnected_worker_recovers_on_a_new_request(self):
        cookie, _ = self.register()
        self.sql("SELECT pg_terminate_backend(pid, 5000) FROM pg_stat_activity WHERE usename='app'")
        self.request(503, "/auth/me", cookie)
        self.assertEqual(self.request(200, "/auth/me", cookie)[1], IDENTITY)

    def test_unavailable_store_denies_access(self):
        cookie, csrf = self.register()
        self.sql("REVOKE USAGE ON SCHEMA vela_auth FROM app")
        try:
            self.peer.request(503, "/auth/me", cookie)
            self.request(503, "/auth/logout", cookie, csrf, {})
            self.request(503, "/limit")
            self.assertEqual(self.request(503, "/auth/csrf")[0], "")
        finally:
            self.sql("GRANT USAGE ON SCHEMA vela_auth TO app")
        self.peer.request(200, "/auth/me", cookie)


if __name__ == "__main__":
    unittest.main()
