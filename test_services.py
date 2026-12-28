"""Compile the service API, run real job handlers, and use loopback-only relays."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager, redirect_stdout
import io
import json
import os
from pathlib import Path
import shutil
import socket
import socketserver
import sqlite3
import ssl
import subprocess
import tempfile
from threading import Thread
import time
import unittest
from unittest.mock import patch

import services
from build import compile_app

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
SCRATCH = ROOT / ".build"


@contextmanager
def fixture(handler):
    with socketserver.TCPServer(("127.0.0.1", 0), handler) as server:
        server.commands = []
        server.values = {}
        worker = Thread(target=server.serve_forever, args=(0.03,))
        worker.start()
        try:
            yield server
        finally:
            server.shutdown()
            worker.join()


class Redis(socketserver.StreamRequestHandler):
    timeout = 5

    def handle(self):
        count = int(self.rfile.readline()[1:])
        fields = []
        for _ in range(count):
            size = int(self.rfile.readline()[1:])
            fields.append(self.rfile.read(size))
            self.rfile.read(2)
        self.server.commands.append(fields)
        op, key, *args = fields
        values = self.server.values
        if op == b"SET" and args[-1] == b"NX" and key in values:
            self.wfile.write(b"$-1\r\n")
        elif op == b"SET":
            values[key] = args[0]
            self.wfile.write(b"+OK\r\n")
        elif op == b"DEL":
            self.wfile.write(b":1\r\n" if values.pop(key, None) is not None else b":0\r\n")
        elif key in values:
            data = values.pop(key) if op == b"GETDEL" else values[key]
            self.wfile.write(b"$%d\r\n%s\r\n" % (len(data), data))
        else:
            self.wfile.write(b"$-1\r\n")


class Relay(socketserver.StreamRequestHandler):
    timeout = 5

    def setup(self):
        self.request.settimeout(self.timeout)
        self.request = self.server.context.wrap_socket(self.request, server_side=True)
        super().setup()

    def finish(self):
        try:
            super().finish()
        finally:
            self.request.close()

    def handle(self):
        self.wfile.write(b"220 loopback.test ready\r\n")
        for line in self.rfile:
            self.server.commands.append(line)
            if line.lower() == b"data\r\n":
                self.wfile.write(b"354 Proceed\r\n")
                for data in self.rfile:
                    if data == b".\r\n":
                        break
                    self.server.commands.append(data)
            if line.upper() == b"QUIT\r\n":
                self.wfile.write(b"221 Bye\r\n")
                return
            self.wfile.write(b"250 OK\r\n")


PROGRAM = """
import services
fn main() {
    op = arg(1)
    if op == "--job" {
        if arg(2) != "notify" { fail("unknown job") }
        services.notify(arg(4), "inbox", arg(3))?
        return
    }
    db = arg(2)
    if op == "push" { services.enqueue(db, "notify", arg(3))? }
    if op == "periodic" { services.schedule(db, "notify", arg(3), 3600)? }
    if op == "stop" { services.unschedule(db, "notify")? }
    if op == "inbox" { print(services.notifications(db, arg(3))?) }
    if op == "read" { services.markRead(db, arg(3), 1)? }
    if op == "unread" { print(services.unread(db, arg(3))?) }
    if op == "unreadCount" { print(services.unreadCount(db, arg(3))?) }
    if op == "readAll" { services.markAllRead(db, arg(3))? }
    if op == "markUnread" { services.markUnread(db, arg(3), 1)? }
    if op == "mail" { services.mail(db, "staff@example.test", arg(3), "Body line")? }
    if op == "set" { services.put(db, "key", arg(3), 120)? }
    if op == "badTTL" { services.put(db, "key", arg(3), 0)? }
    if op == "get" { print(services.get(db, "key")?) }
    if op == "add" { print(services.add(db, "key", arg(3), 120)?) }
    if op == "pull" { print(services.pull(db, "key")?) }
    if op == "remember" || op == "redisRemember" {
        value = arg(3)
        if op == "remember" {
            print(services.remember(db, "key", 120, fn[value]() {
                if value == "fail" { return failure("loader failed") }
                return success(value)
            })?)
        } else {
            print(services.redisRemember("demo", "key", 120, fn[value]() {
                if value == "fail" { return failure("loader failed") }
                return success(value)
            })?)
        }
    }
    if op == "race" {
        print(services.remember(db, "key", 120, fn[db]() {
            services.put(db, "key", "changed", 60)?
            return success("old")
        })?)
    }
    if op == "redisAdd" { print(services.redisAdd("demo", "key", arg(3), 120)?) }
    if op == "redisPull" { print(services.redisPull("demo", "key")?) }
    if op == "del" { services.forget(db, "key")? }
    if op == "redisSet" { services.redisPut("demo", arg(3), arg(4), 3600)? }
    if op == "redisGet" { print(services.redisGet("demo", arg(3))?) }
    if op == "redisDel" { services.redisForget("demo", arg(3))? }
}
"""


class Services(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        SCRATCH.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(prefix="services-", dir=SCRATCH)
        cls.addClassCleanup(tmp.cleanup)
        cls.app = Path(tmp.name)
        cls.program = cls.app / "fixture"
        shutil.copyfile(HERE / "starter/services.vel", cls.app / "services.vel")
        (cls.app / "main.vel").write_text(PROGRAM)
        compile_app(cls.app, cls.program)
        cls.parser = argparse.ArgumentParser()
        services.add_commands(cls.parser.add_subparsers(dest="command"))

    def setUp(self):
        env = patch.dict(os.environ, {k: v for k, v in os.environ.items()
                                      if not k.startswith("VELA_") or k == "VELA_TEST_REDIS_SERVER"}, clear=True)
        env.start()
        self.addCleanup(env.stop)
        self.database = self.app / (self._testMethodName + ".sqlite3")
        services.prepare(self.database)
        self.db = sqlite3.connect(self.database)
        self.addCleanup(self.db.close)

    def cli(self, name, *args):
        parsed = self.parser.parse_args([name, str(self.app), *args])
        with redirect_stdout(io.StringIO()) as output:
            services.run(parsed, self.app, self.database, self.program)
        return output.getvalue()

    def invoke(self, name, *args, error=None):
        p = subprocess.run([self.program, name, self.database, *args], capture_output=True, timeout=10)
        self.assertEqual(p.returncode == 0, not error, p)
        if error:
            self.assertIn(error, p.stderr.decode())
        return p.stdout.decode().removesuffix("\n")

    def test_scaffold_jobs(self):
        app = self.app / "CLI project"
        env = {k: v for k, v in os.environ.items() if not k.startswith("VELA_")}
        env.update(TMPDIR=str(self.app), PYTHONDONTWRITEBYTECODE="1")

        def web(command, *args):
            result = subprocess.run([ROOT / "vela", "web", command, app, *args],
                                    capture_output=True, timeout=90, text=True, env=env)
            self.assertEqual(result.returncode, 0, result.stderr)
            return result.stdout

        web("new")
        web("migrate")
        web("queue:push", "mail", '{"to":"ana@example.test","subject":"Report","body":"Ready"}')
        web("schedule:add", "notify", '{"recipient":"ana","message":"Alert"}', "--every", "3600")
        web("schedule:run")
        web("schedule:remove", "notify")
        web("queue:work")
        self.assertEqual(json.loads(web("mail:list"))[0]["state"], "pending")
        self.assertEqual(json.loads(web("mail:show", "1"))["body"], "Ready")
        self.assertEqual(json.loads(web("notifications:list", "ana"))[0]["message"], "Alert")
        self.assertEqual(json.loads(web("queue:failed")), [])

    def test_release_uses_shared_storage(self):
        bundle = self.app / "Test bundle"
        storage = self.app / "Persistent data"
        env = {k: v for k, v in os.environ.items() if not k.startswith("VELA_")}
        env.update(TMPDIR=str(self.app), PYTHONDONTWRITEBYTECODE="1")
        command = [ROOT / "vela", "web"]
        subprocess.run([*command, "release", HERE / "starter", "-o", bundle], env=env,
                       stdout=subprocess.DEVNULL, check=True, timeout=90)

        def run(name, *args):
            result = subprocess.run([*command, name, bundle, *args, "--storage", storage], env=env,
                                    capture_output=True, timeout=30, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            return result.stdout

        run("migrate")
        plan = [{"job": "welcome", "payload": {"recipient": "ana", "name": "Ana"}},
                {"wait": "approved"}, {"job": "notify", "from": 0}]
        run("workflow:start", "welcome", json.dumps(plan))
        run("queue:work")
        self.assertEqual(json.loads(run("workflow:status", "welcome"))["state"], "waiting")
        run("workflow:resume", "welcome", "approved", "yes")
        run("queue:work")
        self.assertEqual(json.loads(run("notifications:list", "ana"))[0]["message"], "Welcome, Ana!")
        self.assertTrue((storage / "app.sqlite3").exists())
        self.assertFalse((bundle / "storage").exists())

    def test_delivery_and_schedule(self):
        self.invoke("push", "Água & vento")
        self.invoke("periodic", "one")
        self.invoke("periodic", "two")
        self.db.execute("UPDATE _vx_schedules SET next_at=unixepoch()-7201")
        self.db.commit()
        self.cli("schedule:run")
        self.cli("schedule:run")
        self.cli("queue:work", "--limit", "1")
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM _vx_jobs").fetchone(), (1,))
        self.cli("queue:work")
        services.prepare(self.database)
        inbox = json.loads(self.invoke("inbox", "inbox"))
        self.assertEqual([m["message"] for m in inbox], ["two", "Água & vento"])
        self.assertEqual(self.invoke("inbox", "other"), "[]")
        self.invoke("read", "other")
        self.assertIsNone(json.loads(self.invoke("inbox", "inbox"))[-1]["read_at"])
        self.invoke("read", "inbox")
        self.assertIsNotNone(json.loads(self.invoke("inbox", "inbox"))[-1]["read_at"])
        self.invoke("stop")
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM _vx_schedules").fetchone(), (0,))

    def test_unread_recipient_scope(self):
        with self.db:
            self.db.executemany("INSERT INTO _vx_notifications(recipient,message) VALUES ('ana',?)",
                                [(str(i),) for i in range(101)])
            self.db.execute("INSERT INTO _vx_notifications(recipient,message) VALUES ('rui','private')")
        self.assertEqual(self.invoke("unreadCount", "ana"), "101")
        rows = json.loads(self.invoke("unread", "ana"))
        self.assertEqual([x["message"] for x in rows], [str(i) for i in range(100, 0, -1)])
        self.invoke("readAll", "ana")
        self.assertEqual(self.invoke("unreadCount", "rui"), "1")
        self.invoke("markUnread", "rui")
        self.assertEqual(self.invoke("unread", "ana"), "[]")
        self.invoke("markUnread", "ana")
        self.assertEqual(json.loads(self.invoke("unread", "ana"))[0]["id"], 1)
        self.invoke("read", "ana")
        self.assertEqual(self.invoke("unreadCount", "ana"), "0")

    def test_leases_and_failed_jobs(self):
        self.invoke("push", "hello")
        first = services.reserve(self.db)
        with closing(sqlite3.connect(self.database)) as other:
            self.assertIsNone(services.reserve(other))
            with other:
                other.execute("UPDATE _vx_jobs SET available_at=0")
            second = services.reserve(other)
            with self.assertRaisesRegex(ValueError, "lease expired"):
                services.finish(self.db, first, None)
            with redirect_stdout(io.StringIO()):
                services.finish(other, second, None)
        self.cli("queue:push", "missing", "{}")
        for _ in range(3):
            with self.db:
                self.db.execute("UPDATE _vx_jobs SET available_at=0")
            with self.assertRaisesRegex(ValueError, "attempt"):
                self.cli("queue:work")
        failed = self.db.execute("SELECT id, attempts FROM _vx_jobs WHERE failed_at IS NOT NULL").fetchone()
        self.assertEqual(failed[1], 3)
        self.assertIsNone(services.reserve(self.db))
        self.cli("queue:retry", str(failed[0]))
        retried = services.reserve(self.db)
        self.assertEqual(retried[3], 1)
        self.invoke("push", "x" * 16385, error="CHECK constraint failed")
        with self.assertRaises(sqlite3.IntegrityError):
            self.cli("queue:push", "bad job", "payload")

    def test_cache(self):
        self.invoke("set", "")
        self.assertEqual(self.invoke("get"), "")
        self.invoke("set", "A 'quoted' value")
        self.assertEqual(self.invoke("get"), "A 'quoted' value")
        self.invoke("badTTL", "ignored", error="invalid cache TTL")
        with self.db:
            self.db.execute("UPDATE _vx_cache SET expires_at=unixepoch()")
        self.invoke("get", error="cache miss")
        self.invoke("set", "fresh")
        self.invoke("del")
        self.invoke("get", error="cache miss")
        self.invoke("set", "fresh")
        self.cli("cache:clear")
        self.invoke("get", error="cache miss")

    def cache_claims(self, add, pull, remember):
        self.invoke(remember, "fail", error="loader failed")
        self.invoke(pull, error="cache miss")
        self.assertEqual(self.invoke(remember, ""), "")
        self.assertEqual(self.invoke(remember, "fail"), "")
        self.assertEqual(self.invoke(add, "replacement"), "false")
        self.assertEqual(self.invoke(pull), "")
        with ThreadPoolExecutor(max_workers=4) as pool:
            values = ["one", "two", "three", "four"]
            claims = list(pool.map(lambda value: self.invoke(add, value), values))
            self.assertCountEqual(claims, ["true", "false", "false", "false"])
            winner = values[claims.index("true")]
            reads = list(pool.map(lambda _: subprocess.run([self.program, pull, self.database],
                              capture_output=True, timeout=10, text=True), values))
            self.assertEqual([r.stdout.strip() for r in reads if not r.returncode], [winner])
            self.assertEqual([r.stderr.strip() for r in reads if r.returncode], ["cache miss"] * 3)

    def test_cache_claims(self):
        self.cache_claims("add", "pull", "remember")
        self.assertEqual(self.invoke("race"), "changed")
        with self.db:
            self.db.execute("UPDATE _vx_cache SET expires_at=unixepoch()")
        self.assertEqual(self.invoke("add", "fresh"), "true")
        self.assertEqual(self.invoke("pull"), "fresh")
        with self.db:
            self.db.execute("DROP TABLE _vx_cache")
        self.invoke("remember", "fail", error="no such table")

    def test_redis_protocol(self):
        with patch.dict(os.environ, VELA_REDIS_PORT=""):
            self.invoke("redisGet", "key", error="VELA_REDIS_PORT")
        with fixture(Redis) as server, patch.dict(os.environ, VELA_REDIS_PORT=str(server.server_address[1])):
            key, value = "clé\r\nDEL", "Olá\r\n$100"
            self.invoke("redisSet", key, value)
            self.assertEqual(self.invoke("redisGet", key), value)
            self.assertEqual(server.commands[0], [b"SET", ("vela:4:demo:" + key).encode(),
                                                  value.encode(), b"EX", b"3600"])
            self.invoke("redisSet", key, "")
            self.assertEqual(self.invoke("redisGet", key), "")
            self.invoke("redisDel", key)
            self.invoke("redisGet", key, error="cache miss")
            self.cache_claims("redisAdd", "redisPull", "redisRemember")
            server.values[b"vela:4:demo:bad"] = b"bad\x00data"
            self.invoke("redisGet", "bad", error="UTF-8")

    @unittest.skipUnless(os.getenv("VELA_TEST_REDIS_SERVER"), "set VELA_TEST_REDIS_SERVER for a disposable Redis")
    def test_local_redis(self):
        # Never use an existing Redis instance. Require this child's own
        # readiness message before exposing the selected port to the test.
        # Redis may dispatch by argv[0] through a symlink on Debian.
        binary = Path(os.environ["VELA_TEST_REDIS_SERVER"]).absolute()
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = str(sock.getsockname()[1])
        log = self.app / "redis.log"
        command = [binary, "--bind", "127.0.0.1", "--port", port, "--protected-mode", "yes",
                   "--save", "", "--appendonly", "no", "--dir", self.app, "--logfile", log]
        with subprocess.Popen(command, cwd=self.app, env={"HOME": str(self.app), "TMPDIR": str(self.app)}) as server:
            try:
                for _ in range(500):
                    if server.poll() is not None:
                        self.fail(log.read_text() if log.exists() else "Redis startup failed")
                    if log.exists() and "Ready to accept connections" in log.read_text():
                        break
                    time.sleep(0.01)
                else:
                    self.fail("Redis did not become ready")
                with patch.dict(os.environ, VELA_REDIS_PORT=port):
                    self.invoke("redisSet", "key", "Test São Jorge")
                    self.assertEqual(self.invoke("redisGet", "key"), "Test São Jorge")
                    with socket.create_connection(("127.0.0.1", int(port)), timeout=3) as sock:
                        sock.sendall(b"TTL vela:4:demo:key\r\n")
                        with sock.makefile("rb") as reader:
                            self.assertTrue(0 < int(reader.readline()[1:]) <= 3600)
                    self.invoke("redisDel", "key")
                    self.invoke("redisGet", "key", error="cache miss")
                    self.cache_claims("redisAdd", "redisPull", "redisRemember")
            finally:
                if server.poll() is None:
                    server.terminate()
                    try:
                        server.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        server.kill()

    def test_local_outbox_is_explicit_and_never_sent(self):
        with self.db:
            self.db.execute("INSERT INTO _vx_mail(recipient, subject, body, state) "
                            "VALUES ('ana@example.test', 'Verify', 'Private fixture', 'local')")
        self.assertNotIn("body", json.loads(self.cli("mail:list"))[0])
        self.assertEqual(json.loads(self.cli("mail:show", "1"))["body"], "Private fixture")
        with self.assertRaisesRegex(ValueError, "Unknown mail"):
            self.cli("mail:show", "2")
        with patch.dict(os.environ, VELA_SMTP_HOST="127.0.0.1", VELA_MAIL_FROM="app@example.test",
                        VELA_SMTP_USER="", VELA_SMTP_PASSWORD="", VELA_SMTP_PORT="465"), \
                patch("service.delivery.ssl.create_default_context"), patch("service.delivery.smtplib.SMTP_SSL") as smtp:
            with self.assertRaisesRegex(ValueError, "pending or failed"):
                self.cli("mail:send", "1")
            smtp.assert_not_called()

    def test_tls_outbox(self):
        self.invoke("mail", "Subject\r\nBcc: other@example.test", error="invalid mail")
        self.invoke("mail", "Fixture")
        with patch.dict(os.environ, VELA_SMTP_HOST=""):
            with self.assertRaisesRegex(ValueError, "VELA_SMTP_HOST"):
                self.cli("mail:send", "1")
        self.assertEqual(self.db.execute("SELECT state FROM _vx_mail").fetchall(), [("pending",)])
        cert, key = self.app / "cert.pem", self.app / "key.pem"
        config = self.app / "local.cnf"
        config.write_text("[req]\ndistinguished_name=dn\nprompt=no\nx509_extensions=ext\n"
                          "[dn]\nCN=localhost\n[ext]\nsubjectAltName=IP:127.0.0.1\n")
        subprocess.run(["/usr/bin/openssl", "req", "-config", config, "-newkey", "rsa:2048", "-nodes",
                        "-x509", "-days", "1", "-keyout", key, "-out", cert],
                       cwd=self.app, check=True, capture_output=True, env={**os.environ, "HOME": str(self.app)})
        with fixture(Relay) as server, patch.dict(os.environ, VELA_SMTP_HOST="127.0.0.1",
                                                VELA_SMTP_PORT=str(server.server_address[1]),
                                                VELA_MAIL_FROM="app@example.test", VELA_SMTP_CA=str(cert),
                                                VELA_SMTP_USER="", VELA_SMTP_PASSWORD=""):
            server.context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            server.context.load_cert_chain(cert, key)
            self.cli("mail:send", "1")
            with self.assertRaisesRegex(ValueError, "pending or failed"):
                self.cli("mail:send", "1")
        self.assertIn(b"Body line\r\n", server.commands)
        self.assertEqual(self.db.execute("SELECT state FROM _vx_mail").fetchall(), [("sent",)])


if __name__ == "__main__":
    unittest.main()
