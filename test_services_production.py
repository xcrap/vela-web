"""Production paths tested with synthetic data, private certificates and loopback sockets."""

import argparse
from contextlib import contextmanager, redirect_stdout
import io
import json
import os
from pathlib import Path
import shutil
import socket
import sqlite3
import ssl
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs

from build import compile_app
import services
from test_services import fixture, Relay, HERE, SCRATCH


def certificates(root, *, cluster=False):
    # A test CA and server with loopback-only names. Nothing enters Keychain.
    config = root / "openssl.conf"
    config.write_text("""[req]
distinguished_name=dn
prompt=no
[dn]
CN=fixture.test
[ca]
basicConstraints=critical,CA:TRUE
keyUsage=critical,keyCertSign,cRLSign
[server]
basicConstraints=critical,CA:FALSE
extendedKeyUsage=serverAuth
subjectAltName=IP:127.0.0.1,DNS:localhost
""")
    def openssl(*args):
        subprocess.run(["/usr/bin/openssl", *args], cwd=root, check=True, capture_output=True, timeout=30,
                       env={"HOME": str(root), "TMPDIR": str(root)})
    openssl("req", "-config", config, "-newkey", "rsa:2048", "-nodes", "-sha256", "-x509",
            "-days", "1", "-keyout", "ca.key", "-out", "ca.pem", "-extensions", "ca")
    names = config.read_text().replace("fixture.test", "localhost")
    if cluster:  # Every Redis node is also a client on the cluster bus.
        names = names.replace("serverAuth", "serverAuth,clientAuth")
    config.write_text(names)
    openssl("req", "-config", config, "-newkey", "rsa:2048", "-nodes", "-sha256",
            "-keyout", "server.key", "-out", "server.csr", "-subj", "/CN=localhost")
    openssl("x509", "-req", "-days", "1", "-sha256", "-in", "server.csr", "-CA", "ca.pem",
            "-CAkey", "ca.key", "-set_serial", "47", "-out", "server.pem", "-extfile", config,
            "-extensions", "server")
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(root / "server.pem", root / "server.key")
    return ctx


class Gateway(Relay):
    def handle(self):
        request = self.rfile.readline().decode().strip()
        headers = {}
        for line in self.rfile:
            if line == b"\r\n":
                break
            key, value = line.decode().split(":", 1)
            headers[key.lower()] = value.strip()
        body = self.rfile.read(int(headers["content-length"])).decode()
        self.server.commands.append((request, headers, body))
        self.wfile.write(f"HTTP/1.1 {self.server.status} Test\r\nContent-Length: 0\r\n\r\n".encode())


@contextmanager
def secure_redis(root, *, persistent=False):
    # Redis may dispatch by argv[0] through a symlink on Debian.
    binary = Path(os.environ["VELA_TEST_REDIS_SERVER"]).absolute()
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = str(sock.getsockname()[1])
    log = root / "secure-redis.log"
    log.unlink(missing_ok=True)
    command = [binary, "--bind", "127.0.0.1", "--port", "0", "--tls-port", port,
               "--tls-cert-file", root / "server.pem", "--tls-key-file", root / "server.key",
               "--tls-ca-cert-file", root / "ca.pem", "--tls-auth-clients", "no",
               "--requirepass", "only-this-test", "--save", "", "--appendonly", "yes" if persistent else "no",
               "--appendfsync", "always", "--dir", root,
               "--logfile", log]
    with subprocess.Popen(command, cwd=root, env={"HOME": str(root), "TMPDIR": str(root)}) as server:
        try:
            for _ in range(500):
                if server.poll() is not None:
                    raise RuntimeError(log.read_text() if log.exists() else "Redis startup failed")
                if log.exists() and "Ready to accept connections" in log.read_text():
                    break
                time.sleep(0.01)
            else:
                raise RuntimeError("Redis did not become ready")
            yield port
        finally:
            if server.poll() is None:
                server.terminate()
                try:
                    server.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    server.kill()


PROGRAM = """
import coordination
import workflow
import services
import jobs
import events
import features
import testing

fn main() {
    op = arg(1)
    if op == "--job-stdin" {
        data = services.jobInput()?
        if arg(2) == "count" {
            services.notify(arg(4), "count", data)?
            print("recorded")
            return
        }
        if arg(2) == "double" {
            print(data + data)
            return
        }
        if arg(2) == "gate" {
            if !features.enabled(arg(4), "gate", "") { fail("retry requested") }
            print(data)
        } else {
            print(jobs.run(arg(4), arg(2), data)?)
        }
        return
    }
    db = arg(2)
    if op == "fakes" {
        testing.fake("event")?
        testing.fake("queue")?
        testing.fake("notification")?
        testing.fake("mail")?
        testing.fake("workflow")?
        services.enqueue(db, "notify", "one")?
        services.enqueue(db, "notify", "two")?
        events.emit(db, "launched", "three")?
        services.mail(db, "ana@example.test", "Hi", "test")?
        services.notify(db, "ana", "notice")?
        services.slack(db, "example")?
        workflow.start(db, "report", arg(3))?
        testing.assertCount("workflow", "report", 1)?
        testing.assertCount("queue", "notify", 2)?
        testing.assertCount("event", "launched", 1)?
        testing.assertCount("mail", "Hi", 1)?
        testing.assertCount("notification", "", 2)?
        print(testing.recorded("queue", "notify")?)
        testing.restore("queue")?
    }
    if op == "acquire" { print(coordination.acquire(db, "report", 120)?) }
    if op == "refresh" { print(coordination.refresh(db, "report", arg(3), 120)?) }
    if op == "release" { print(coordination.release(db, "report", arg(3))?) }
    if op == "count" { print(coordination.increment(db, "visits", 120)?) }
    if op == "set" { services.redisPut("prod", "sample", arg(3), 60)? }
    if op == "get" { print(services.redisGet("prod", "sample")?) }
    if op == "del" { services.redisForget("prod", "sample")? }
    if op == "slack" { services.slack(db, arg(3))? }
    if op == "sms" { services.sms(db, arg(3), arg(4))? }
    if op == "start" { workflow.start(db, arg(3), arg(4))? }
    if op == "resume" { workflow.resume(db, arg(3), "approved", arg(4))? }
    if op == "pause" { workflow.pause(db, arg(3))? }
    if op == "unpause" { workflow.unpause(db, arg(3))? }
    if op == "retry" { workflow.retry(db, arg(3))? }
    if op == "cancel" { workflow.cancel(db, arg(3))? }
    if op == "remove" { workflow.forget(db, arg(3))? }
    if op == "status" { print(workflow.status(db, arg(3))?) }
    if op == "result" { print(workflow.result(db, arg(3), 0)?) }
    if op == "enable" { features.define(db, "gate", arg(3), "true", 100)? }
    if op == "forget" { features.forget(db, "gate", arg(3))? }
    if op == "flag" { print(features.value(db, "gate", arg(3))?) }
    if op == "listen" { events.listen(db, "started", arg(3))? }
    if op == "detach" { events.forget(db, "started", arg(3))? }
    if op == "emit" { events.emit(db, "started", arg(3))? }
    if op == "once" { services.unique(db, "notify", arg(3), "once")? }
    if op == "debounce" { services.debounce(db, "notify", arg(3), "edit", 0)? }
    if op == "later" { services.delayed(db, "notify", arg(3), 120)? }
}
"""


class Production(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        SCRATCH.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(prefix="services-prod-", dir=SCRATCH)
        cls.addClassCleanup(tmp.cleanup)
        cls.root = Path(tmp.name)
        cls.context = certificates(cls.root)
        cls.program = cls.root / "compiled"
        for name in ("workflow", "features", "events", "services", "jobs", "testing", "coordination"):
            shutil.copyfile(HERE / f"starter/{name}.vel", cls.root / f"{name}.vel")
        (cls.root / "main.vel").write_text(PROGRAM)
        compile_app(cls.root, cls.program)
        cls.parser = argparse.ArgumentParser()
        services.add_commands(cls.parser.add_subparsers(dest="command"))

    def setUp(self):
        self.database = self.root / (self._testMethodName + ".sqlite3")
        services.prepare(self.database)
        self.db = sqlite3.connect(self.database)
        self.addCleanup(self.db.close)
        env = patch.dict(os.environ, {"VELA_ENV": "production", "HOME": str(self.root),
                                     "TMPDIR": str(self.root)}, clear=True)
        env.start()
        self.addCleanup(env.stop)

    def cli(self, name, *args):
        values = self.parser.parse_args([name, str(self.root), *args])
        with redirect_stdout(io.StringIO()) as output:
            services.run(values, self.root, self.database, self.program)
        return output.getvalue()

    def invoke(self, name, *args, error=None):
        proc = subprocess.run([self.program, name, self.database, *args], cwd=self.root,
                              capture_output=True, timeout=12)
        self.assertEqual(proc.returncode == 0, not error, proc.stderr.decode()[:300])
        if error:
            self.assertIn(error, proc.stderr.decode())
        return proc.stdout.decode().removesuffix("\n")

    @unittest.skipUnless(os.getenv("VELA_TEST_REDIS_SERVER"), "set VELA_TEST_REDIS_SERVER for a TLS-enabled Redis")
    def test_authenticated_redis(self):
        with patch.dict(os.environ, VELA_TEST_REDIS_SERVER=REDIS_SERVER), secure_redis(self.root) as port:
            os.environ.update(VELA_REDIS_PORT=port, VELA_REDIS_HOST="localhost")
            self.invoke("set", "secret", error="authentication required")
            os.environ.update(VELA_REDIS_USER="default", VELA_REDIS_PASSWORD="wrong", VELA_REDIS_TLS="0")
            self.invoke("set", "secret", error="TLS required")
            os.environ["VELA_REDIS_TLS"] = "1"
            self.invoke("get", error="establish Redis connection")
            os.environ["VELA_REDIS_CA"] = str(self.root / "ca.pem")
            self.invoke("get", error="authentication failed")
            os.environ["VELA_REDIS_PASSWORD"] = "only-this-test"
            text = "São Jorge\r\n" * 2500
            self.invoke("set", text)
            self.assertEqual(self.invoke("get"), text)
            self.invoke("del")
            self.invoke("get", error="cache miss")

    def test_fakes(self):
        self.invoke("fakes", error="VELA_ENV=testing")
        with patch.dict(os.environ, VELA_ENV="testing"):
            calls = json.loads(self.invoke("fakes", '[{"wait":"ack"}]'))
            self.assertEqual([v["payload"] for v in calls], ["one", "two"])
            for table in ("_vx_jobs", "_vx_mail", "_vx_notifications", "_vx_runs"):
                self.assertEqual(self.db.execute("SELECT COUNT(*) FROM " + table).fetchone(), (0,))

    def test_local_parallel_retries(self):
        plan = [{"parallel": [{"job": "count", "payload": "once"}, {"job": "gate", "payload": "ok"}], "tries": 1}]
        self.cli("workflow:start", "parallel", json.dumps(plan))
        with self.assertRaisesRegex(ValueError, "attempt"):
            self.cli("queue:work")
        self.invoke("enable", "")
        self.cli("workflow:retry", "parallel")
        self.cli("queue:work")
        self.assertEqual(json.loads(self.invoke("result", "parallel")), ["recorded", "ok"])
        self.assertEqual(len(json.loads(self.cli("notifications:list", "count"))), 1)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM _vx_branches").fetchone()[0], 0)
        with self.assertRaisesRegex(ValueError, "8 parallel"):
            self.cli("workflow:start", "invalid", '[{"parallel":[]}]')

    def test_local_coordination(self):
        old = self.invoke("acquire")
        self.invoke("acquire", error="lock unavailable")
        self.assertEqual(self.invoke("refresh", old), old)
        with self.db:
            self.db.execute("UPDATE _vx_locks SET expires_at=0")
        new = self.invoke("acquire")
        self.invoke("release", old, error="lock unavailable")
        self.assertEqual(self.invoke("release", new), new)
        self.assertEqual([self.invoke("count"), self.invoke("count")], ["1", "2"])
        with self.db:
            self.db.execute("UPDATE _vx_counters SET expires_at=0")
        self.assertEqual(self.invoke("count"), "1")

    def test_workflow_controls(self):
        plan = '[{"wait":"approved"},{"job":"gate","from":0,"tries":1}]'
        self.invoke("start", "controls", plan)
        self.cli("queue:work")
        self.invoke("pause", "controls")
        self.invoke("resume", "controls", "granted")
        for op in ("pause", "retry", "remove"):
            self.invoke(op, "controls", error="invalid workflow state")
        self.invoke("unpause", "controls")
        with self.assertRaisesRegex(ValueError, "attempt"):
            self.cli("queue:work")
        self.invoke("enable", "")
        self.invoke("retry", "controls")
        self.cli("queue:work")
        self.assertEqual(self.invoke("result", "controls"), "granted")
        self.invoke("cancel", "controls", error="invalid workflow state")
        self.invoke("remove", "controls")
        self.invoke("result", "controls", error="step not completed")
        self.invoke("start", "controls", plan)
        self.invoke("resume", "controls", "new")
        self.invoke("cancel", "controls")
        self.invoke("remove", "controls")
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM _vx_signals").fetchone()[0], 0)

    def test_local_controls(self):
        self.cli("workflow:start", "timer", '[{"wait":"ack","timeout":60}]')
        self.cli("queue:work")
        self.cli("workflow:pause", "timer")
        self.cli("workflow:resume", "timer", "ack", "payload")
        self.cli("queue:work")
        self.assertEqual(json.loads(self.invoke("status", "timer"))["state"], "paused")
        self.cli("workflow:continue", "timer")
        self.cli("queue:work")
        self.assertEqual(self.invoke("result", "timer"), "payload")
        self.cli("workflow:forget", "timer")
        self.cli("workflow:start", "timer", '[{"wait":"ack","timeout":60}]')
        self.cli("queue:work")
        with self.db:
            self.db.execute("UPDATE _vx_runs SET available_at=0,deadline=0")
        with self.assertRaisesRegex(ValueError, "attempt"):
            self.cli("queue:work")
        self.assertEqual(json.loads(self.invoke("status", "timer"))["error"], "signal timed out")
        self.cli("queue:pause")
        self.invoke("debounce", '{"recipient":"a","message":"old"}')
        self.cli("queue:push", "notify", '{"recipient":"a","message":"new"}', "--debounce", "--unique", "edit")
        self.cli("queue:work")
        self.assertEqual(json.loads(self.cli("queue:stats"))[0]["count"], 1)
        self.cli("queue:resume")
        self.cli("queue:work", "--concurrency", "2")
        self.assertEqual(json.loads(self.cli("notifications:list", "a"))[0]["message"], "new")

    def test_cancel_active_job(self):
        from concurrent.futures import ThreadPoolExecutor
        self.cli("queue:push", "hold", "example", "--timeout", "8")
        marker = self.root / "held"
        child = self.root / "blocking"
        child.write_text("#!/usr/bin/python3\nimport signal, pathlib\npathlib.Path('held').touch()\nsignal.pause()\n")
        child.chmod(0o700)
        args = self.parser.parse_args(["queue:work", str(self.root)])
        with ThreadPoolExecutor(1) as pool:
            result = pool.submit(services.run, args, self.root, self.database, child)
            for _ in range(300):
                if marker.exists():
                    break
                time.sleep(0.01)
            self.assertTrue(marker.exists())
            self.cli("queue:cancel", "1")
            result.result(timeout=5)
        self.assertEqual(self.cli("queue:stats").strip(), "[]")

    def test_upgrade_preserves_jobs_and_outbox(self):
        old = self.root / "old.sqlite3"
        db = sqlite3.connect(old)
        self.addCleanup(db.close)
        db.executescript("""
            CREATE TABLE _vx_jobs(id INTEGER PRIMARY KEY, name TEXT, payload TEXT,
                available_at INTEGER, attempts INTEGER, generation INTEGER, error TEXT, failed_at INTEGER);
            INSERT INTO _vx_jobs VALUES(1, 'notify', '{}', 0, 0, 0, NULL, NULL);
            CREATE TABLE _vx_mail(id INTEGER PRIMARY KEY, recipient TEXT, subject TEXT, body TEXT,
                state TEXT, created_at INTEGER);
            INSERT INTO _vx_mail VALUES(7,'demo@example.test','Old','Body','local',0);
        """)
        services.prepare(old)
        services.prepare(old)
        self.assertEqual(services.reserve(db).timeout, 30)
        row = db.execute("SELECT id,state,body,channel,length(envelope) FROM _vx_mail").fetchone()
        self.assertEqual(row, (7, "local", "Body", "mail", 32))

    def test_reclaimed_job_deduplicates_output(self):
        from service.queue import execute
        for name, payload in (("notify", '{"recipient":"a","message":"hi"}'),
                              ("mail", '{"to":"a@example.test","subject":"x","body":"hello"}')):
            self.cli("queue:push", name, payload)
            job = services.reserve(self.db)
            self.assertIsNone(execute(self.root, self.database, self.program, name, job.payload, 30,
                                      token=f"job:{job.number}")[1])
            # Simulate the worker dying after committing its side effect.
            with self.db:
                self.db.execute("UPDATE _vx_jobs SET available_at=0")
            self.cli("queue:work")
        self.assertEqual(len(json.loads(self.cli("mail:list"))), 1)
        self.assertEqual(len(json.loads(self.cli("notifications:list", "a"))), 1)

    def test_step_output_limit(self):
        from service.queue import execute
        for size in (8192, 8193, 16384):
            output, error = execute(self.root, self.database, self.program, "double", "a" * size, 15, result=True)
            if size == 8192:
                self.assertIsNone(error)
                self.assertEqual(len(output), size * 2)
            else:
                self.assertEqual(error, "invalid step result")

    def test_checkpoints_signals_and_retries(self):
        plan = [{"job": "welcome", "payload": {"name": "Ana", "recipient": "ana"}},
                {"wait": "approved"}, {"sleep": 3600}, {"job": "gate", "from": 0, "tries": 1},
                {"job": "notify", "from": 3}]
        self.cli("workflow:start", "report", json.dumps(plan))
        self.cli("workflow:start", "report", json.dumps(plan))
        with self.assertRaisesRegex(sqlite3.IntegrityError, "different plan"):
            self.cli("workflow:start", "report", json.dumps(plan[:1]))
        self.cli("queue:work", "--limit", "1")
        self.assertEqual(json.loads(self.invoke("result", "report"))["message"], "Welcome, Ana!")
        services.prepare(self.database)
        self.cli("queue:work")
        self.assertEqual(json.loads(self.invoke("status", "report"))["state"], "waiting")
        self.invoke("resume", "report", "yes")
        self.cli("queue:work")
        self.assertEqual(json.loads(self.invoke("status", "report"))["state"], "sleeping")
        with self.db:
            self.db.execute("UPDATE _vx_runs SET available_at=0 WHERE run_key='report'")
        with self.assertRaisesRegex(ValueError, "attempt"):
            self.cli("queue:work")
        failed = self.cli("workflow:status", "report")
        self.assertNotIn("Ana", failed)
        self.assertEqual(json.loads(failed)["state"], "failed")
        self.assertEqual(len(json.loads(failed)["completed"]), 3)
        self.invoke("enable", "")
        self.cli("workflow:retry", "report")
        self.cli("queue:work")
        done = json.loads(self.cli("workflow:status", "report"))
        self.assertEqual((done["state"], len(done["completed"])), ("done", 5))
        self.assertEqual(json.loads(self.cli("notifications:list", "ana"))[0]["message"], "Welcome, Ana!")
        with self.assertRaisesRegex(sqlite3.IntegrityError, "completed wait"):
            self.cli("workflow:resume", "report", "approved", "late")

    def test_validation_early_signal_and_cancel(self):
        with self.assertRaisesRegex(ValueError, "previous"):
            self.cli("workflow:start", "bad", '[{"job":"welcome","from":0}]')
        self.invoke("start", "evaluation", '[{"wait":"approved"},{"job":"gate","from":0}]')
        self.cli("workflow:resume", "evaluation", "approved", "first")
        self.cli("queue:work", "--limit", "1")
        self.assertEqual(self.invoke("result", "evaluation"), "first")
        self.cli("workflow:cancel", "evaluation")
        self.cli("queue:work")
        self.assertEqual(json.loads(self.cli("workflow:list"))[0]["state"], "cancelled")

    def test_flags_events_unique_and_recurring(self):
        self.cli("flag:set", "gate", '{"variant":"a"}')
        self.assertEqual(self.invoke("flag", "ana"), '{"variant":"a"}')
        self.invoke("enable", "ana")
        self.cli("flag:set", "gate", "true", "--percent", "0")
        self.assertEqual(self.invoke("flag", "ana"), "true")
        self.invoke("forget", "ana")
        self.assertEqual(self.invoke("flag", "ana"), "false")
        self.cli("flag:set", "gate", "true", "--percent", "50")
        self.assertEqual(self.invoke("flag", "ana"), self.invoke("flag", "ana"))
        payload = '{"recipient":"a","message":"hi","name":"Ana"}'
        self.invoke("listen", "notify")
        self.cli("event:listen", "started", "welcome")
        self.invoke("emit", payload)
        self.invoke("detach", "notify")
        self.assertEqual(len(json.loads(self.cli("event:list"))), 1)
        self.invoke("later", payload)
        self.invoke("once", payload)
        self.assertIn("already", self.cli("queue:push", "notify", payload, "--unique", "once"))
        self.cli("schedule:add", "notify", payload, "--every", "3600")
        self.cli("schedule:run")
        with self.db:
            self.db.execute("UPDATE _vx_schedules SET next_at=0")
        self.assertIn("Queued 0", self.cli("schedule:run"))
        self.assertEqual(json.loads(self.cli("queue:stats")), [{"state": "delayed", "count": 1},
                                                               {"state": "ready", "count": 4}])
        self.cli("queue:work")
        self.assertEqual(len(json.loads(self.cli("notifications:list", "a"))), 3)

    def test_private_smtp(self):
        with self.db:
            for state, age in (("local", 0), ("private", 0), ("private", 1200)):
                self.db.execute("""INSERT INTO _vx_mail(recipient,subject,body,state,created_at)
                    VALUES ('test@example.test','Secret','synthetic',?,unixepoch()-?)""", (state, age))
        self.assertIsNone(json.loads(self.cli("mail:list"))[0]["subject"])
        with self.assertRaisesRegex(ValueError, "production"):
            self.cli("mail:show", "2")
        with patch.dict(os.environ, VELA_ENV="development"), self.assertRaisesRegex(ValueError, "private"):
            self.cli("mail:show", "2")
        with fixture(Relay) as server:
            server.context = self.context
            os.environ.update(VELA_SMTP_HOST="127.0.0.1", VELA_SMTP_PORT=str(server.server_address[1]),
                              VELA_MAIL_FROM="test@example.test", VELA_SMTP_CA=str(self.root / "ca.pem"))
            self.cli("mail:work")
            self.assertEqual(b"".join(server.commands).count(b"synthetic"), 1)
        self.assertEqual(self.db.execute("SELECT state,body FROM _vx_mail ORDER BY id").fetchall(),
                         [("local", "synthetic"), ("sent", ""), ("expired", "")])

    def test_webhook_delivery(self):
        self.invoke("slack", "Notice")
        self.invoke("sms", "+15555550101", "São Jorge")
        self.invoke("sms", "invalid", "Hi", error="international")
        with fixture(Gateway) as server:
            server.context = self.context
            server.status = 200
            url = "https://127.0.0.1:" + str(server.server_address[1])
            os.environ.update(VELA_NOTIFY_CA=str(self.root / "ca.pem"), VELA_SLACK_WEBHOOK=url+"/slack",
                              VELA_SMS_URL=url+"/sms", VELA_SMS_TOKEN="test-only", VELA_SMS_FROM="+15555550000")
            self.cli("mail:work", "--channel", "slack")
            self.assertEqual(json.loads(server.commands[-1][2])["text"], "Notice")
            self.cli("mail:work", "--channel", "sms")
            self.assertEqual(server.commands[-1][1]["authorization"], "Bearer test-only")
            self.assertEqual(json.loads(server.commands[-1][2])["body"], "São Jorge")
            os.environ["VELA_SMS_ACCOUNT"] = "test"
            self.invoke("sms", "+15555550101", "More")
            server.status = 429
            with self.assertRaisesRegex(ValueError, "unconfirmed"):
                self.cli("mail:work", "--channel", "sms")
            self.assertEqual(parse_qs(server.commands[-1][2])["Body"], ["More"])
            token = server.commands[-1][1]["idempotency-key"]
            self.assertEqual(self.cli("mail:work", "--channel", "sms"), "")
            with self.db:
                self.db.execute("UPDATE _vx_mail SET next_at=0 WHERE id=3")
            server.status = 503
            with self.assertRaisesRegex(ValueError, "unconfirmed"):
                self.cli("mail:work", "--channel", "sms")
            self.assertEqual(json.loads(self.cli("mail:list"))[0]["state"], "uncertain")
            with self.assertRaisesRegex(ValueError, "confirmed"):
                self.cli("mail:retry", "3")
            self.cli("mail:retry", "3", "--confirmed")
            server.status = 201
            self.cli("mail:work", "--channel", "sms")
            self.assertEqual(server.commands[-1][1]["idempotency-key"], token)
            os.environ["VELA_SMS_URL"] = "http://127.0.0.1/"
            with self.assertRaisesRegex(ValueError, "HTTPS"):
                self.cli("mail:work", "--channel", "sms")


REDIS_SERVER = os.getenv("VELA_TEST_REDIS_SERVER", "")

if __name__ == "__main__":
    unittest.main()
