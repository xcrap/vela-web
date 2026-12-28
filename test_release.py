"""Private listener, release integrity, secure cookies and optional real TLS proxy."""

from contextlib import closing, contextmanager
from http.client import HTTPConnection, HTTPSConnection
import json
import os
from pathlib import Path
import selectors
import socket
import ssl
import subprocess
import tempfile
import time
import unittest

from build import HERE, ROOT, SCRATCH
from deployment import proxy as caddy_proxy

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
        site = caddy_proxy(origin, self.path)
        site = site.replace("    reverse_proxy", f"    bind 127.0.0.1\n    tls {cert} {key}\n    reverse_proxy")
        proxyfile.write_text("{\n admin off\n auto_https off\n skip_install_trust\n}\n" + site)
        env = dict(self.env, HOME=str(self.base), XDG_DATA_HOME=str(self.base), XDG_CONFIG_HOME=str(self.base))
        with self.serving(origin), subprocess.Popen([CADDY, "run", "--config", proxyfile], cwd=self.base,
                                                   env=env, stderr=subprocess.PIPE, text=True) as proxy:
            try:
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
                        return
                    except ConnectionRefusedError:
                        time.sleep(0.05)
                self.fail("TLS proxy did not start")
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
        self.assertIn("pending", run("db:status", "--storage", self.storage))
        self.assertIn("No pending", run("migrate", "--storage", self.storage))
        self.assertEqual(len(json.loads(run("call", "notes:list", "--storage", self.storage))), 2)
        run("service:plan", "--origin", "https://notes.test", "--socket", self.path, "--key-file", self.key,
            "--storage", self.storage, "--output", plan)
        self.assertIn(str(self.path), (plan / "Caddyfile").read_text())
        self.assertEqual(len(list(plan.glob("*.plist"))), 3)
        for file in plan.glob("*.plist"):
            self.assertNotIn(self.key.read_text().strip(), file.read_text())
            subprocess.run(["/usr/bin/plutil", "-lint", file], capture_output=True, check=True)
