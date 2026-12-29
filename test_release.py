"""Private listener, release integrity, secure cookies and optional real TLS proxy."""

from contextlib import closing, contextmanager
from http.client import HTTPConnection, HTTPSConnection
import json
import os
from pathlib import Path
import plistlib
import selectors
import sys
import socket
import sqlite3
import ssl
import subprocess
import tempfile
import time
import unittest

from build import HERE, ROOT, SCRATCH
from deployment import proxy as caddy_proxy, unit

CADDY = os.getenv("VELA_TEST_CADDY")
WEB = [ROOT / "vela", "web"]


class Connection(HTTPConnection):
    def __init__(self, path):
        super().__init__("notes.test")
        self.path = str(path)

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX)
        self.sock.settimeout(8)
        self.sock.connect(self.path)


class Release(unittest.TestCase):
    def setUp(self):
        SCRATCH.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(prefix="release-", dir=SCRATCH)
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("VELA_")}
        self.env.update(TMPDIR=tmp.name, PYTHONDONTWRITEBYTECODE="1")
        self.release = self.base / "release"
        self.key = self.base / "app.key"
        self.path = self.base / "run" / "web.sock"
        self.storage = self.base / "data"
        self.cli("release", HERE / "starter", "-o", self.release)
        self.cli("key:generate", self.key)
        self.cli("migrate", self.release, "--storage", self.storage)
        self.start = ["start", self.release, "--key-file", self.key,
                      "--storage", self.storage, "--socket", self.path, "--origin"]

    def cli(self, *args, ok=True):
        result = subprocess.run([*WEB, *args], env=self.env, text=True,
                                capture_output=True, timeout=90)
        self.assertEqual(result.returncode == 0, ok, result.stderr)
        return result.stdout if ok else result.stderr

    @contextmanager
    def serving(self, origin="https://notes.test"):
        with subprocess.Popen([*WEB, *self.start, origin], env=self.env, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, text=True) as host:
            try:
                with selectors.DefaultSelector() as selector:
                    selector.register(host.stdout, selectors.EVENT_READ)
                    self.assertTrue(selector.select(timeout=15))
                if not host.stdout.readline().startswith("Serving "):
                    self.fail(host.stderr.read())
                yield host
            finally:
                if host.poll() is None:
                    host.terminate()
                    host.wait(timeout=20)
                self.logs = host.stderr.read()

    def get(self, path, status, *, method="GET", **headers):
        headers = {"Host": "notes.test", "X-Forwarded-Proto": "https", **headers}
        with closing(Connection(self.path)) as conn:
            conn.request(method, path, headers=headers)
            reply = conn.getresponse()
            body = reply.read().decode()
            self.assertEqual(reply.status, status, body[:180])
            return reply.headers, body

    def test_select_and_restore(self):
        from argparse import Namespace
        from unittest.mock import patch
        import switch

        first = self.path
        second = first.with_name("second.sock")
        active = first.with_name("active.sock")
        args = Namespace(origin="https://notes.test", active=active, target=first, command="deploy:switch")
        args_cli = ["--active", active, "--origin", args.origin]
        with self.serving():
            self.cli("deploy:switch", *args_cli, "--target", first)
            self.assertEqual(active.resolve(), first)
            self.cli("deploy:switch", *args_cli, "--target", second, ok=False)
            self.assertEqual(active.resolve(), first)
            self.start[self.start.index(first)] = second
            with self.serving():
                self.cli("deploy:switch", *args_cli, "--target", second)
                self.assertEqual(active.resolve(), second)
                self.cli("deploy:rollback", *args_cli)
                self.assertEqual(active.resolve(), first)
                args.target = second
                with patch("switch.probe", side_effect=[None, ValueError("unhealthy")]):
                    with self.assertRaisesRegex(ValueError, "unhealthy"):
                        switch.run(args)
                self.assertEqual(active.resolve(), first)
                self.assertEqual(active.with_name("active.sock.previous").resolve(), second)
                self.path = active
                self.get("/ready", 200)
                self.path = first

    def test_release_secrets_manifest_and_permissions(self):
        self.assertFalse((self.release / "storage").exists())
        self.assertFalse(list(self.release.glob("*.vel")))
        self.assertEqual(self.key.stat().st_mode & 0o777, 0o600)
        self.cli("key:generate", self.key, ok=False)
        self.cli("release", HERE / "starter", "-o", self.release, ok=False)
        self.assertIn("HTTPS", self.cli(*self.start, "http://notes.test", ok=False))
        self.key.chmod(0o644)
        self.assertIn("private key", self.cli(*self.start, "https://notes.test", ok=False))
        self.key.chmod(0o600)
        self.storage.chmod(0o755)
        self.assertIn("private", self.cli(*self.start, "https://notes.test", ok=False))
        self.storage.chmod(0o700)
        (self.release / "views" / "index.html").write_text("changed")
        self.assertIn("content changed", self.cli(*self.start, "https://notes.test", ok=False))

    def test_explicit_domain_origins(self):
        for invalid in ("https://*.notes.test", "https://notes.test", "http://plain.test",
                        "https://pico.test,https://pico.test", "https://pico.test/"):
            self.env["VELA_WEB_ORIGINS"] = invalid
            self.assertIn("VELA_WEB_ORIGINS", self.cli(*self.start, "https://notes.test", ok=False))
        self.env["VELA_WEB_ORIGINS"] = "https://pico.notes.test,https://admin.notes.test:8443"
        with self.serving():
            self.get("/up", 200, Host="pico.notes.test", Origin="https://pico.notes.test")
            self.get("/up", 200, Host="admin.notes.test:8443")
            self.get("/up", 403, Host="pico.notes.test", Origin="https://notes.test")
            self.get("/up", 400, Host="admin.notes.test")
            self.get("/up", 400, Host="other.notes.test", **{"X-Forwarded-Host": "pico.notes.test"})
            self.get("/up", 200)

    def test_secure_requests_logging_and_shutdown(self):
        with self.serving() as host:
            self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
            self.cli(*self.start, "https://notes.test", ok=False)
            self.get("/up", 400, Host="other.test")
            self.get("/up", 400, **{"X-Forwarded-Proto": "http"})
            self.get("/up", 403, Origin="https://other.test")
            self.get("/up", 200)
            self.get("/ready", 200)
            self.get("/auth/register", 403, method="POST")
            self.get("/api/notes", 401, method="POST")
            with closing(sqlite3.connect(self.storage / "app.sqlite3")) as db, db:
                self.assertEqual(db.execute("UPDATE _vx_limits SET hits=60 WHERE hits=2").rowcount, 1)
            for verb in ("PUT", "PATCH", "DELETE", "POST"):
                limited, _ = self.get("/api/notes", 429, method=verb)
                self.assertIn("Retry-After", limited)
            headers, body = self.get("/?private=confidential", 200, **{"X-Request-ID": "confidential"})
            self.assertIn("Sign in", body)
            self.assertRegex(headers["Set-Cookie"], r"^__Host-.*; Secure$")
            self.assertIn("HttpOnly", headers["Set-Cookie"])
            self.assertIn("max-age=", headers["Strict-Transport-Security"])
            self.assertNotEqual(headers["X-Request-ID"], "confidential")
        self.assertEqual(host.returncode, 0)
        self.assertFalse(self.path.exists())
        self.assertNotIn("confidential", self.logs)
        logs = [json.loads(line) for line in self.logs.splitlines()]
        self.assertIn(headers["X-Request-ID"], [r["id"] for r in logs])

    def test_supervisor_restart_and_socket_ownership(self):
        with self.serving() as host:
            self.get("/ready", 200)
            host.kill()
            host.wait(timeout=5)
        owner = Path(str(self.path) + ".owner")
        record = owner.read_bytes()
        self.assertEqual(record[:8], b"vela01\0\0")
        owner.write_bytes(record[:7] + b"!" + record[8:])
        self.cli(*self.start, "https://notes.test", ok=False)
        self.assertTrue(self.path.is_socket())
        owner.write_bytes(record)
        with self.serving():
            self.get("/ready", 200)
        self.path.write_text("unrelated")
        self.cli(*self.start, "https://notes.test", ok=False)
        self.assertEqual(self.path.read_text(), "unrelated")

    @unittest.skipUnless(CADDY, "set VELA_TEST_CADDY for a loopback TLS proxy")
    def test_caddy_https(self):
        with socket.socket() as reserve:
            reserve.bind(("127.0.0.1", 0))
            port = reserve.getsockname()[1]
        origin = f"https://localhost:{port}"
        cert, key = self.base / "tls.crt", self.base / "tls.key"
        config = self.base / "test.cnf"
        config.write_text("[req]\ndistinguished_name=dn\nprompt=no\nx509_extensions=ext\n"
                          "[dn]\nCN=localhost\n[ext]\nsubjectAltName=DNS:localhost\n")
        subprocess.run(["/usr/bin/openssl", "req", "-config", config, "-newkey", "rsa:2048",
                        "-nodes", "-x509", "-days", "1", "-keyout", key, "-out", cert],
                       check=True, capture_output=True)
        proxyfile = self.base / "Caddyfile"
        active = self.path.with_name("active.sock")
        route = ["--active", active, "--origin", origin]
        site = caddy_proxy(origin, active)
        site = site.replace("    reverse_proxy", f"    bind 127.0.0.1\n    tls {cert} {key}\n    reverse_proxy")
        proxyfile.write_text("{\n admin off\n auto_https off\n skip_install_trust\n}\n" + site)
        env = dict(self.env, HOME=str(self.base), XDG_DATA_HOME=str(self.base), XDG_CONFIG_HOME=str(self.base))
        with self.serving(origin), subprocess.Popen([CADDY, "run", "--config", proxyfile], cwd=self.base,
                                                   env=env, stderr=subprocess.PIPE, text=True) as proxy:
            try:
                self.cli("deploy:switch", *route, "--target", self.path)
                ctx = ssl.create_default_context(cafile=str(cert))
                for _ in range(100):
                    if proxy.poll() is not None:
                        self.fail(proxy.stderr.read())
                    try:
                        with closing(HTTPSConnection("localhost", port, context=ctx, timeout=5)) as client:
                            client.request("GET", "/", headers={"Origin": origin})
                            reply = client.getresponse()
                            self.assertEqual(reply.status, 200, reply.read()[:100])
                            self.assertIn("Secure", reply.headers["Set-Cookie"])
                        break
                    except ConnectionRefusedError:
                        time.sleep(0.05)
                else:
                    self.fail("TLS proxy did not start")

                # Distinct synthetic rows make it possible to tell which listener
                # Caddy connected to without relying on process logs or timing.
                other, state = self.path.with_name("next.sock"), self.base / "other"
                self.cli("migrate", self.release, "--storage", state)
                with closing(sqlite3.connect(state / "app.sqlite3")) as db, db:
                    db.execute("INSERT INTO notes(title) VALUES('From second listener')")
                self.start[self.start.index(self.path)] = other
                self.start[self.start.index(self.storage)] = state

                def newest():
                    with closing(HTTPSConnection("localhost", port, context=ctx, timeout=5)) as client:
                        client.request("GET", "/api/notes")
                        reply = client.getresponse()
                        self.assertEqual(reply.status, 200)
                        return json.loads(reply.read())[0]["title"]

                first = newest()
                with self.serving(origin):
                    self.cli("deploy:switch", *route, "--target", other)
                    self.assertEqual(newest(), "From second listener")
                    self.cli("deploy:rollback", *route)
                    self.assertEqual(newest(), first)
            finally:
                proxy.terminate()
                proxy.wait(timeout=15)

    def test_bundle_console_and_queue_share_storage(self):
        args = ["--storage", self.storage]
        rows = self.cli("call", self.release, "notes:list", *args)
        self.assertEqual(len(json.loads(rows)), 2)
        payload = json.dumps({"recipient": "ana", "message": "Ready"})
        self.cli("queue:push", self.release, "notify", payload, *args)
        self.cli("queue:work", self.release, *args)
        inbox = self.cli("notifications:list", self.release, "ana", *args)
        self.assertIn("Ready", inbox)
        self.assertFalse((self.release / "storage").exists())

    def test_release_database_driver_and_routes(self):
        def database(name):
            return self.cli("db:" + name, self.release, "--storage", self.storage)

        self.assertIn("pending", database("status"))
        database("migrate")
        self.assertIn("applied", database("status"))
        database("seed")
        database("rollback")
        self.assertIn("pending", database("status"))
        self.assertIn("GET\t/ready", self.cli("routes", self.release))

    def test_detached_bundle_and_service_plan(self):
        plan = self.base / "supervision"

        def run(*args):
            return subprocess.run([self.release / "web", *args], env=self.env, cwd=self.base,
                                  check=True, capture_output=True, timeout=15, text=True).stdout

        self.assertIn("GET\t/ready", run("routes"))
        traces = self.storage / "traces"
        self.assertEqual(json.loads(run("traces:status", traces))["pending"], 0)
        self.assertEqual(json.loads(run("traces:replay", traces))["replayed"], 0)
        self.assertIn("pending", run("db:status", "--storage", self.storage))
        self.assertIn("No pending", run("migrate", "--storage", self.storage))
        backup = self.storage / "backup.sqlite3"
        restored = self.storage / "restored.sqlite3"
        run("db:snapshot", self.storage / "app.sqlite3", "-o", backup)
        run("db:restore", backup, "-o", restored)
        self.assertIn("OK", run("db:verify", restored))
        self.assertEqual(len(json.loads(run("call", "notes:list", "--storage", self.storage))), 2)
        ticks = run("tick:work", "inspect", "--storage", self.storage, "--interval-ms", "10",
                    "--immediate", "--max-runs", "2")
        self.assertEqual(ticks.splitlines(), ["{}", "{}"])
        run("service:plan", "--origin", "https://notes.test", "--socket", self.path, "--key-file", self.key,
            "--storage", self.storage, "--output", plan)
        self.assertIn(str(self.path), (plan / "Caddyfile").read_text())
        active = self.path.with_name("active.sock")
        alternate = self.base / "alternate"
        run("service:plan", "--origin", "https://notes.test", "--socket", self.path, "--active", active,
            "--key-file", self.key, "--storage", self.storage, "--output", alternate)
        self.assertIn(str(active), (alternate / "Caddyfile").read_text())
        ext = "service" if sys.platform == "linux" else "plist"
        self.assertIn(str(self.path), next(alternate.glob("*.web." + ext)).read_text())
        self.assertEqual(len(list(plan.glob("*." + ext))), 3)
        for manager in ("systemd", "launchd"):
            run("service:plan", "--origin", "https://notes.test", "--socket", self.path, "--key-file",
                self.key, "--storage", self.storage, "--output", self.base / manager, "--manager", manager)
        units = list((self.base / "systemd").glob("*.service"))
        self.assertEqual(len(units), 3)
        for file in units:
            text = file.read_text()
            self.assertIn('ExecStart="' + str(self.release / "web") + '"', text)
            self.assertIn('UMask=0077', text)
            self.assertNotIn(self.key.read_text().strip(), text)
        plan = self.base / "launchd"
        self.assertEqual(len(list(plan.glob("*.plist"))), 3)
        for file in plan.glob("*.plist"):
            self.assertNotIn(self.key.read_text().strip(), file.read_text())
            self.assertEqual(plistlib.loads(file.read_bytes())["Umask"], 0o077)
            if sys.platform == "darwin":
                subprocess.run(["/usr/bin/plutil", "-lint", file], capture_output=True, check=True)


class Units(unittest.TestCase):
    def test_origin_matches_listener(self):
        for origin in ("https://notes.test:65536", "https://notes.test.", "https://test-", "https://a..b"):
            with self.subTest(origin=origin), self.assertRaises(ValueError):
                caddy_proxy(origin, Path("/tmp/notes.sock"))
        self.assertIn("https://a:65535", caddy_proxy("https://a:65535", Path("/tmp/notes.sock")))

    def test_literal_arguments(self):
        text = unit("local.web", ["/opt/a dir/web", "--key-file", "/data/%n/$KEY"])
        self.assertIn('ExecStart="/opt/a dir/web" "--key-file" "/data/%%n/$$KEY"', text)
        with self.assertRaises(ValueError):
            unit("local.web", ["/opt/web", "x\nExecStart=unsafe"])
