"""Loopback-only tests for the compiled authentication and session module."""

from contextlib import closing
from hashlib import pbkdf2_hmac, sha256
from http.client import HTTPConnection
from http.cookies import SimpleCookie
import json
import os
from base64 import b64encode
from pathlib import Path
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
from threading import Timer
import unittest
from urllib.parse import urlsplit

from build import compile_app
from migrations import migrate
import services

HERE = Path(__file__).resolve().parent
SCRATCH = HERE.parents[1] / ".build"
# Linux links libsodium at build time. On macOS encryption is an optional adapter.
SODIUM = sys.platform == "linux" or Path("/opt/homebrew/opt/libsodium/lib/libsodium.dylib").is_file()
ACCOUNT = {"email": "Test+Demo@example.org", "password": "vela alta sobre a água"}
IDENTITY = {"id": 1, "email": ACCOUNT["email"].lower()}

# The fixture also exercises storing, reading and removing arbitrary session data.
APP = """import web
import auth
import json

fn handle(request: web.Request) -> web.Response {
    if request.path == "/protected" && request.method == "POST" {
        if !auth.authenticated(request) { return web.error(403, "Denied") }
        return web.data(200, "true")
    }
    if request.path != "/session" { return auth.dispatch(request) }
    if request.method == "POST" {
        if !auth.verify(request) { return web.error(403, "Invalid CSRF token") }
        value = json.getString(request.body, "name")
        if value.ok {
            if !auth.put("name", value.value) { return web.error(500, "Could not save") }
        } else if !auth.forget("name") { return web.error(500, "Could not delete") }
    }
    name = auth.get("name")
    if !name.ok { return web.error(404, "Missing") }
    return web.data(200, json.quote(name.value))
}

fn main() {
    request = web.request()
    response = handle(request)
    if request.method != "--routes" { web.send(response) }
}
"""


class AuthHarness(unittest.TestCase):
    source = APP
    production = False

    def environment(self):
        env = {k: v for k, v in os.environ.items() if not k.startswith("VELA_")}
        env["VELA_ENV"] = "production" if self.production else "testing"
        env["VELA_REGISTRATION"] = "1"
        env["VELA_APP_KEY"] = "AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxwdHh8="
        return env

    @classmethod
    def setUpClass(cls):
        SCRATCH.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(prefix="auth-", dir=SCRATCH)
        cls.addClassCleanup(tmp.cleanup)
        cls.app = Path(tmp.name)
        cls.program = cls.app / "server"
        for path in (HERE / "starter").glob("*.vel"):
            shutil.copyfile(path, cls.app / path.name)
        shutil.copytree(HERE / "starter/migrations", cls.app / "migrations")
        if cls.source is None:
            shutil.copytree(HERE / "starter/views", cls.app / "views")
        else:
            (cls.app / "main.vel").write_text(cls.source)
        compile_app(cls.app, cls.program)

    def setUp(self):
        path = self.app / (self._testMethodName + ".sqlite3")
        migrate(self.app, path)
        services.prepare(path)
        self.db = sqlite3.connect(path)
        self.addCleanup(self.db.close)
        self.database = path
        self.start_worker(self.environment())

    def start_worker(self, env):
        if hasattr(self, "worker"):
            self.stop(self.worker)
        proc = subprocess.Popen([self.program, "--serve", "0", self.database], cwd=self.app,
                                stdout=subprocess.PIPE, text=True, env=env)
        self.worker = proc
        self.addCleanup(self.stop, proc)
        timer = Timer(15, proc.kill)
        timer.start()
        try:
            url = proc.stdout.readline().strip()
        finally:
            timer.cancel()
        self.assertTrue(url.startswith("Serving http://127.0.0.1:"), url)
        self.port = urlsplit(url.split()[1]).port

    def rotated_environment(self, previous=True):
        env = self.environment()
        if previous:
            extra = b64encode(b"x" * 32).decode()
            env["VELA_APP_PREVIOUS_KEYS"] = extra + "," + env["VELA_APP_KEY"]
        env["VELA_APP_KEY"] = b64encode(bytes(reversed(range(32)))).decode()
        return env

    def rotate(self, previous=True):
        self.start_worker(self.rotated_environment(previous))

    def rewrap(self, *, apply=False, previous=True, fail=False):
        env = self.rotated_environment(previous)
        result = subprocess.run([self.program, "--auth-rewrap", self.database, "--apply" if apply else "--plan"],
                                cwd=self.app, env=env, text=True, capture_output=True, timeout=15)
        for key in ("VELA_APP_KEY", "VELA_APP_PREVIOUS_KEYS", "VELA_AUTH_DATABASE_URL"):
            if env.get(key):
                self.assertNotIn(env[key], result.stdout + result.stderr)
        if fail:
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(result.stdout, "")
            return
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def stop(self, proc):
        if proc.returncode is not None:
            return
        with proc:
            proc.send_signal(signal.SIGINT)
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()

    def request(self, status, path, cookie="", token="", data=None, *, auth=None, method=None):
        headers = {}
        if auth is not None:
            headers["Authorization"] = auth
        if cookie:
            headers["Cookie"] = cookie
        if token:
            headers["X-CSRF-Token"] = token
        if data is not None:
            headers["Content-Type"] = "application/json"
        with closing(HTTPConnection("127.0.0.1", self.port, timeout=10)) as client:
            client.request(method or ("GET" if data is None else "POST"), path,
                           None if data is None else json.dumps(data), headers)
            reply = client.getresponse()
            body = json.loads(reply.read())
            self.assertEqual(reply.status, status, (path, body))
            raw = reply.getheader("Set-Cookie")
            if raw:
                morsel, = SimpleCookie(raw).values()
                self.assertEqual(bool(morsel["secure"]), self.production)
                self.assertEqual(morsel.key.startswith("__Host-"), self.production)
                self.assertTrue(morsel["httponly"])
                self.assertEqual(morsel["samesite"], "Lax")
                self.assertEqual(morsel["path"], "/")
                self.assertEqual(morsel["max-age"], "28800" if morsel.value else "0")
            return raw.split(";")[0] if raw else "", body

    def session(self, cookie=""):
        issued, body = self.request(200, "/auth/csrf", cookie)
        self.assertRegex(body["csrf"], r"^[0-9a-f]{64}$")
        self.assertEqual(bool(issued), not cookie)
        return issued or cookie, body["csrf"]

    def register(self):
        guest, token = self.session()
        cookie, body = self.request(201, "/auth/register", guest, token, ACCOUNT)
        self.assertEqual(body, IDENTITY)
        self.assertNotEqual(cookie, guest)
        return self.session(cookie)


class Authentication(AuthHarness):
    def test_shared_auth_never_falls_back_to_local_users(self):
        session = self.register()
        for url in ("", "postgresql://", str(self.database)):
            self.start_worker(dict(self.environment(), VELA_AUTH_DATABASE_URL=url, VELA_WORKERS="1"))
            self.assertFalse(self.request(503, "/auth/csrf")[0])
            self.request(503, "/auth/me", session[0])
            self.request(503, "/auth/logout", *session, {})
        self.start_worker(self.environment())
        self.assertEqual(self.request(200, "/auth/me", session[0])[1], IDENTITY)

    def test_registration_login_rotation_and_logout(self):
        self.assertFalse(self.request(401, "/auth/me")[0])
        guest, token = self.session()
        self.request(403, "/auth/register", guest, data=ACCOUNT)
        self.request(403, "/auth/register", guest, self.session()[1], ACCOUNT)
        self.request(422, "/auth/register", guest, token, dict(ACCOUNT, password="á" * 14))
        self.request(422, "/auth/register", guest, token, dict(ACCOUNT, email="missing-at"))
        cookie, body = self.request(201, "/auth/register", guest, data=dict(ACCOUNT, _token=token, admin=True))
        self.assertEqual(body, IDENTITY)
        self.assertNotEqual(cookie, guest)
        self.request(401, "/auth/me", guest)
        self.assertEqual(self.request(200, "/auth/me", cookie)[1], IDENTITY)
        self.request(403, "/auth/admin", cookie)
        self.request(403, "/auth/logout", cookie, token, {})
        _, fresh = self.session(cookie)
        self.assertNotEqual(fresh, token)
        self.request(409, "/auth/register", cookie, fresh, dict(ACCOUNT, email=IDENTITY["email"]))
        salt, stored, rounds = self.db.execute("SELECT salt,password_hash,rounds FROM auth_users").fetchone()
        self.assertEqual(len(salt), 16)
        self.assertEqual(rounds, 600000)
        self.assertEqual(stored, pbkdf2_hmac("sha256", ACCOUNT["password"].encode(), salt, rounds))
        revoked, _ = self.request(200, "/auth/logout", cookie, fresh, {})
        self.assertTrue(revoked.endswith("="))
        self.request(401, "/auth/me", cookie)
        guest, token = self.session()
        self.request(401, "/auth/login", guest, token, dict(ACCOUNT, password="wrong"))
        signed, body = self.request(200, "/auth/login", guest, token, ACCOUNT)
        self.assertEqual(body, IDENTITY)
        self.assertNotIn(signed, (guest, cookie))
        self.request(403, "/auth/login", guest, token, ACCOUNT)
        self.request(401, "/auth/me", signed + "; " + signed)

    def test_deleted_account_does_not_recycle_upload_owner(self):
        cookie, csrf = self.register()
        _, item = self.request(201, "/auth/tokens", cookie, csrf, {"name": "retired"})
        with self.db:
            self.db.execute("DELETE FROM auth_users WHERE id=?", (IDENTITY["id"],))
        self.request(401, "/auth/me", cookie)
        self.request(401, "/auth/me", auth="Bearer " + item["token"])
        _, replacement = self.request(201, "/auth/register", *self.session(),
                                      dict(ACCOUNT, email="new-owner@example.org"))
        self.assertNotEqual(replacement["id"], IDENTITY["id"])

    def test_permission_changes_end_sessions(self):
        cookie, _ = self.register()
        self.request(403, "/auth/admin", cookie)
        with self.db:
            self.db.execute("INSERT INTO auth_permissions VALUES(1, 'admin')")
        self.request(401, "/auth/admin", cookie)
        signed, _ = self.request(200, "/auth/login", *self.session(), ACCOUNT)
        self.assertEqual(self.request(200, "/auth/admin", signed)[1], IDENTITY)
        with self.db:
            self.db.execute("DELETE FROM auth_permissions")
        self.request(401, "/auth/admin", signed)

    def test_session_values_and_expiry(self):
        cookie, token = self.session()
        raw_id = cookie.split("=", 1)[1]
        stored, = self.db.execute("SELECT token_hash FROM auth_sessions").fetchone()
        self.assertEqual(stored, sha256(raw_id.encode()).digest())
        self.request(404, "/session", cookie)
        for value in ("", "Pico\n☀️"):
            self.assertEqual(self.request(200, "/session", cookie, token, {"name": value})[1], value)
            self.assertEqual(self.request(200, "/session", cookie)[1], value)
        self.request(404, "/session", self.session()[0])
        self.request(404, "/session", cookie, token, {})
        self.request(200, "/session", cookie, token, {"name": "guest"})
        signed, _ = self.request(201, "/auth/register", cookie, token, ACCOUNT)
        self.request(404, "/session", signed)
        self.assertEqual(self.db.execute("SELECT count(*) FROM auth_values").fetchone(), (0,))
        with self.db:
            self.db.execute("UPDATE auth_sessions SET last_used = last_used - 1801")
        self.request(401, "/auth/me", signed)
        signed, _ = self.request(200, "/auth/login", *self.session(), ACCOUNT)
        with self.db:
            self.db.execute("UPDATE auth_sessions SET created = created - 28801")
        self.request(401, "/auth/me", signed)

    def test_token_management_and_bearer_authentication(self):
        path = "/auth/tokens"
        label = {"name": "Field notebook"}
        guest, token = self.session()
        self.request(401, path, guest, token, label)
        cookie, csrf = self.register()
        self.request(403, path, cookie, data=label)
        self.request(403, path, cookie, csrf, dict(label, permission="admin"))
        self.request(422, path, cookie, csrf, dict(label, name=""))
        issued, item = self.request(201, path, cookie, csrf, label)
        self.assertFalse(issued)
        raw = item.pop("token")
        self.assertRegex(raw, r"^vxt_[0-9a-f]{64}$")
        stored, = self.db.execute("SELECT token_hash FROM auth_tokens").fetchone()
        self.assertEqual(stored, sha256(raw.encode()).digest())
        self.assertEqual(self.request(200, path, cookie, csrf)[1], [item])
        bearer = "Bearer " + raw
        self.assertEqual(self.request(200, "/auth/me", auth=bearer)[1], IDENTITY)
        self.request(403, "/auth/admin", auth=bearer)
        self.request(200, "/protected", data={}, auth=bearer)
        self.request(403, "/protected", cookie, data={})
        self.request(200, "/protected", cookie, csrf, {})
        for malformed in ("", "Basic nope", "Bearer invalid", bearer + "x"):
            self.request(401, "/auth/me", cookie, auth=malformed)
            self.request(403, "/protected", cookie, csrf, {}, auth=malformed)
        self.request(403, path, cookie, csrf, label, auth=bearer)
        self.request(403, path, data=label, auth=bearer)
        self.request(403, path, auth=bearer)
        resource = f"{path}/{item['id']}"
        self.request(403, resource, auth=bearer, method="DELETE")
        second, _ = self.request(201, "/auth/register", *self.session(), dict(ACCOUNT, email="other@example.org"))
        self.request(404, resource, *self.session(second), method="DELETE")
        self.request(200, resource, cookie, csrf, method="DELETE")
        self.request(401, "/auth/me", auth=bearer)
        self.assertEqual(self.request(200, path, cookie, csrf)[1], [])

    def test_personal_token_scope_expiry_and_revocation(self):
        self.register()
        with self.db:
            self.db.execute("INSERT INTO auth_permissions VALUES(1, 'admin')")
        signed, _ = self.request(200, "/auth/login", *self.session(), ACCOUNT)
        credentials = self.session(signed)
        def mint(**options):
            _, item = self.request(201, "/auth/tokens", *credentials, {"name": "demo", **options})
            return "Bearer " + item["token"]
        self.request(403, "/auth/admin", auth=mint())
        admin = mint(permission="admin")
        self.request(200, "/auth/admin", auth=admin)
        with self.db:
            self.db.execute("UPDATE auth_tokens SET expires=0")
        self.request(401, "/auth/me", auth=admin)
        admin = mint(permission="admin")
        with self.db:
            self.db.execute("DELETE FROM auth_permissions")
        self.request(401, "/auth/admin", auth=admin)

    def outbox_code(self, purpose):
        recipient, message, state = self.db.execute(
            "SELECT recipient,body,state FROM _vx_mail ORDER BY id DESC LIMIT 1").fetchone()
        self.assertEqual((recipient, state), (IDENTITY["email"], "local"))
        token = message.splitlines()[-1]
        self.assertRegex(token, r"^[0-9a-f]{64}$")
        stored, = self.db.execute("SELECT token_hash FROM auth_codes WHERE purpose=?", (purpose,)).fetchone()
        self.assertEqual(stored, sha256(token.encode()).digest())
        return token

    def test_optional_mailbox_verification_and_throttling(self):
        send, verify = "/auth/email/send", "/auth/email/verify"
        cookie, csrf = self.register()
        address = {"email": ACCOUNT["email"]}
        self.assertEqual(self.request(200, "/auth/email/status", cookie)[1], {"verified": False})
        self.request(403, send, cookie, data=address)
        other = self.request(202, send, cookie, csrf, {"email": "absent@example.org"})
        self.assertEqual(self.db.execute("SELECT count(*) FROM _vx_mail").fetchone(), (0,))
        self.assertEqual(self.request(202, send, cookie, csrf, address), other)
        previous = self.outbox_code("verify")
        self.request(202, send, cookie, csrf, address)
        current = self.outbox_code("verify")
        self.assertNotEqual(previous, current)
        self.request(422, verify, cookie, csrf, {"token": previous})
        self.request(403, verify, cookie, data={"token": current})
        self.request(200, verify, cookie, csrf, {"token": current})
        self.request(422, verify, cookie, csrf, {"token": current})
        self.assertEqual(self.request(200, "/auth/email/status", cookie)[1], {"verified": True})
        for _ in range(3):
            self.assertEqual(self.request(202, send, *self.session(), address), other)
        self.request(429, send, *self.session(), address)
        self.assertEqual(self.db.execute("SELECT count(*) FROM _vx_mail").fetchone(), (2,))

    def test_recovery_revokes_other_credentials(self):
        forgot, reset = "/auth/password/forgot", "/auth/password/reset"
        signed, csrf = self.register()
        _, item = self.request(201, "/auth/tokens", signed, csrf, {"name": "old"})
        guest = self.session()
        email = {"email": ACCOUNT["email"]}
        other = self.request(202, forgot, *guest, {"email": "absent@example.org"})
        self.assertEqual(self.db.execute("SELECT count(*) FROM _vx_mail").fetchone(), (0,))
        self.assertEqual(self.request(202, forgot, *guest, email), other)
        code = self.outbox_code("reset")
        self.request(422, "/auth/email/verify", *guest, {"token": code})
        replacement = "replacement password 🏝️"
        with self.db:
            self.db.execute("UPDATE auth_codes SET expires=0")
        self.request(422, reset, *guest, {"token": code, "password": replacement})
        self.request(202, forgot, *guest, email)
        code = self.outbox_code("reset")
        body = {"token": code, "password": replacement}
        self.request(403, reset, guest[0], data=body)
        self.request(422, reset, *guest, dict(body, password="short"))
        # A failed outbox write must roll back both revocation and consumption.
        with self.db:
            self.db.execute("CREATE TRIGGER offline BEFORE INSERT ON _vx_mail "
                            "BEGIN SELECT RAISE(ABORT, 'outbox offline'); END")
        self.request(500, reset, *guest, body)
        self.request(200, "/auth/me", signed)
        self.assertEqual(self.outbox_code("reset"), code)
        with self.db:
            self.db.execute("DROP TRIGGER offline")
        self.request(200, reset, *guest, body)
        self.request(422, reset, *guest, body)
        self.request(401, "/auth/me", signed)
        self.request(401, "/auth/me", guest[0])
        self.request(401, "/auth/me", auth="Bearer " + item["token"])
        self.request(401, "/auth/login", *guest, ACCOUNT)
        self.request(200, "/auth/login", *guest, dict(ACCOUNT, password=replacement))
        for message, state in self.db.execute("SELECT body,state FROM _vx_mail"):
            self.assertNotIn(replacement, message)
            self.assertEqual(state, "local")

    def test_throttle_persists_across_guest_sessions(self):
        self.register()
        for _ in range(5):
            self.request(401, "/auth/login", *self.session(), dict(ACCOUNT, password="incorrect"))
        self.request(429, "/auth/login", *self.session(), dict(ACCOUNT, email=IDENTITY["email"]))
        with self.db:
            self.db.execute("UPDATE auth_attempts SET expires=0")
        self.request(200, "/auth/login", *self.session(), ACCOUNT)
        self.assertEqual(self.db.execute("SELECT count(*) FROM auth_attempts").fetchone(), (0,))


if __name__ == "__main__":
    unittest.main()
