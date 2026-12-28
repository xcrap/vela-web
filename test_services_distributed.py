"""Two independent app volumes, a real TLS Redis server and no external credentials."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, redirect_stdout
import io
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from service import redis
from test_services import HERE, SCRATCH
from test_services_production import certificates, secure_redis, PROGRAM
import release


@unittest.skipUnless(os.getenv("VELA_TEST_REDIS_SERVER"), "set VELA_TEST_REDIS_SERVER for Redis 7+ TLS")
class Distributed(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        SCRATCH.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(prefix="services-dist-", dir=SCRATCH)
        cls.addClassCleanup(tmp.cleanup)
        cls.root = Path(tmp.name)
        certificates(cls.root)
        app = cls.root / "source"
        cls.bundle = cls.root / "bundle"
        shutil.copytree(HERE / "starter", app)
        (app / "main.vel").write_text(PROGRAM)
        with redirect_stdout(io.StringIO()):
            release.build(app, cls.bundle)

    def setUp(self):
        self.home = self.root / self._testMethodName
        self.home.mkdir()
        for name in ("ca.pem", "server.pem", "server.key"):
            shutil.copyfile(self.root / name, self.home / name)
        self.a, self.b = self.home / "east", self.home / "west"
        env = patch.dict(os.environ, {"HOME": str(self.home), "TMPDIR": str(self.home),
                         "VELA_TEST_REDIS_SERVER": os.environ["VELA_TEST_REDIS_SERVER"],
                         "VELA_ENV": "production", "VELA_REDIS_CA": str(self.home / "ca.pem"),
                         "VELA_REDIS_HOST": "127.0.0.1", "VELA_REDIS_USER": "default",
                         "VELA_REDIS_PASSWORD": "only-this-test", "VELA_REDIS_TLS": "1",
                         "VELA_QUEUE_DRIVER": "redis", "VELA_REDIS_NAMESPACE": "demo"}, clear=True)
        env.start()
        self.addCleanup(env.stop)
        self.web(self.a, "migrate")
        self.web(self.b, "migrate")

    @contextmanager
    def server(self, install=True):
        with secure_redis(self.home, persistent=True) as port:
            os.environ["VELA_REDIS_PORT"] = port
            if install:
                self.web(self.a, "queue:install")
            yield

    def execute(self, command, error=False):
        result = subprocess.run(command, cwd=self.bundle, timeout=30, text=True, capture_output=True)
        self.assertEqual(result.returncode == 0, not error, result.stderr[:400])
        return (result.stderr if error else result.stdout).strip()

    def web(self, volume, name, *args, error=False):
        return self.execute([self.bundle / "web", name, *args, "--storage", volume], error)

    def invoke(self, volume, name, *args, error=False):
        return self.execute([self.bundle / "server", name, volume / "app.sqlite3", *args], error)

    def test_persistent_workflow(self):
        plan = [{"job": "welcome", "payload": {"name": "Ana", "recipient": "ana"}},
                {"wait": "approved"}, {"job": "gate", "from": 0, "tries": 1}, {"job": "notify", "from": 2}]
        with self.server():
            self.invoke(self.a, "start", "report", json.dumps(plan))
            self.web(self.b, "queue:work")
            self.assertEqual(json.loads(self.invoke(self.a, "status", "report"))["state"], "waiting")
            self.web(self.a, "workflow:pause", "report")
            self.invoke(self.b, "resume", "report", "approved")
            self.web(self.b, "queue:work")
            self.assertEqual(json.loads(self.invoke(self.a, "status", "report"))["state"], "paused")
        # Reload the function library, cursor, results and signals from Redis AOF.
        with self.server(install=False):
            self.web(self.b, "workflow:continue", "report")
            self.web(self.a, "queue:work", error=True)
            failed = json.loads(self.web(self.b, "workflow:status", "report"))
            self.assertEqual((failed["state"], len(failed["completed"])), ("failed", 2))
            self.assertEqual(json.loads(self.invoke(self.b, "result", "report"))["message"], "Welcome, Ana!")
            self.web(self.a, "flag:set", "gate", "true")
            self.web(self.b, "workflow:retry", "report")
            self.web(self.b, "queue:work")
            self.assertEqual(json.loads(self.web(self.a, "workflow:list"))[0]["state"], "done")
            self.assertEqual(len(json.loads(self.web(self.b, "notifications:list", "ana"))), 1)
            self.web(self.a, "workflow:forget", "report")
            self.invoke(self.b, "result", "report", error=True)
            self.web(self.a, "workflow:start", "report", '[{"sleep":60}]')
            self.web(self.b, "workflow:cancel", "report")
            self.assertEqual(json.loads(self.invoke(self.a, "status", "report"))["state"], "cancelled")

    def test_workflow_controls(self):
        plan = '[{"wait":"approved"},{"job":"gate","from":0,"tries":1}]'
        with self.server():
            self.invoke(self.a, "start", "controls", plan)
            self.web(self.b, "queue:work")
            self.invoke(self.a, "pause", "controls")
            self.invoke(self.b, "resume", "controls", "granted")
            for op in ("pause", "retry", "remove"):
                self.invoke(self.a, op, "controls", error=True)
            self.invoke(self.b, "unpause", "controls")
            self.web(self.a, "queue:work", error=True)
            self.invoke(self.a, "enable", "")
            self.invoke(self.b, "retry", "controls")
            self.web(self.b, "queue:work")
            self.assertEqual(self.invoke(self.a, "result", "controls"), "granted")
            self.invoke(self.b, "cancel", "controls", error=True)
            self.invoke(self.b, "remove", "controls")
            self.invoke(self.a, "result", "controls", error=True)
            self.invoke(self.a, "start", "controls", plan)
            self.invoke(self.b, "cancel", "controls")
            self.assertEqual(json.loads(self.invoke(self.a, "status", "controls"))["state"], "cancelled")

    def test_parallel_retries_across_volumes(self):
        plan = [{"parallel": [{"job": "count", "payload": "once"}, {"job": "gate", "payload": "ok"}], "tries": 1}]
        with self.server():
            self.web(self.a, "workflow:start", "parallel", json.dumps(plan))
            self.web(self.a, "queue:work", error=True)
            self.invoke(self.b, "enable", "")
            self.web(self.b, "workflow:retry", "parallel")
            self.web(self.b, "queue:work")
            self.assertEqual(json.loads(self.invoke(self.a, "result", "parallel")), ["recorded", "ok"])
            self.assertEqual(len(json.loads(self.web(self.a, "notifications:list", "count"))), 1)
            self.assertEqual(json.loads(self.web(self.b, "notifications:list", "count")), [])

    def test_coordination(self):
        with self.server():
            old = self.invoke(self.a, "acquire")
            self.invoke(self.b, "acquire", error=True)
            self.assertEqual(self.invoke(self.b, "refresh", old), old)
            self.invoke(self.b, "release", old)
            new = self.invoke(self.a, "acquire")
            self.invoke(self.b, "release", old, error=True)
            self.assertEqual(self.invoke(self.a, "release", new), new)
            with ThreadPoolExecutor(4) as pool:
                results = list(pool.map(lambda v: self.invoke(v, "count"), [self.a, self.b] * 4))
            self.assertEqual(sorted(results), list("12345678"))

    def test_scheduler_queues_events_and_flags(self):
        with self.server():
            payload = '{"recipient":"a","message":"Scheduled"}'
            self.invoke(self.a, "listen", "notify")
            self.web(self.b, "event:emit", "started", payload)
            self.invoke(self.b, "once", payload)
            self.invoke(self.a, "once", payload)
            self.invoke(self.a, "debounce", payload)
            self.invoke(self.b, "debounce", '{"recipient":"a","message":"Changed"}')
            self.web(self.a, "schedule:add", "notify", payload, "--every", "3600")
            self.web(self.a, "queue:pause")
            with ThreadPoolExecutor(2) as pool:
                ticks = list(pool.map(lambda v: self.web(v, "schedule:run"), (self.a, self.b)))
                self.assertEqual(sum("Queued 1" in line for line in ticks), 1)
            self.web(self.a, "queue:work")
            self.assertEqual(json.loads(self.web(self.b, "queue:stats")), [{"state": "ready", "count": 4}])
            with patch.dict(os.environ, VELA_QUEUE="other"):
                self.assertEqual(self.web(self.a, "queue:stats"), "[]")
            self.web(self.b, "queue:resume")
            with ThreadPoolExecutor(2) as pool:
                list(pool.map(lambda v: self.web(v, "queue:work", "--concurrency", "2"), (self.a, self.b)))
            inbox = [row for v in (self.a, self.b) for row in json.loads(self.web(v, "notifications:list", "a"))]
            self.assertEqual(len(inbox), 4)
            self.assertEqual(sum(r["message"] == "Changed" for r in inbox), 1)
            self.assertEqual(self.web(self.b, "flag:list"), "[]")
            self.invoke(self.a, "enable", "ana")
            self.assertEqual(json.loads(self.web(self.b, "flag:list"))[0]["scope"], "ana")
            self.assertEqual(self.invoke(self.b, "flag", "ana"), "true")
            self.assertEqual(self.invoke(self.a, "flag", "another"), "false")
            with sqlite3.connect(self.a / "app.sqlite3") as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM _vx_jobs").fetchone()[0], 0)
            db.close()

    def test_expired_leases_and_commands(self):
        with self.server():
            job = redis.call("queue:push", "notify", "{}", 0, "id", 2, 1)
            old = json.loads(redis.call("queue:reserve"))
            self.assertEqual(redis.call("queue:reserve"), "")
            redis.raw("ZADD", redis.namespace() + "reserved", 0, job)
            new = json.loads(redis.call("queue:reserve"))
            self.assertEqual(new["attempts"], 2)
            self.assertEqual(redis.call("queue:finish", job, old["lease"], ""), "0")
            redis.call("queue:finish", job, new["lease"], "failed")
            failed = json.loads(self.web(self.b, "queue:failed"))
            self.assertEqual(failed[0]["id"], job)
            self.assertNotIn("payload", failed[0])
            self.web(self.a, "queue:retry", job)
            current = json.loads(redis.call("queue:reserve"))
            self.web(self.b, "queue:cancel", job)
            self.assertEqual(redis.call("queue:current", job, current["lease"]), "0")
            self.assertEqual(redis.call("queue:stats"), "[]")
            self.invoke(self.b, "later", "hello")
            self.assertEqual(json.loads(redis.call("queue:stats"))[0]["state"], "delayed")
            self.web(self.a, "queue:restart")
            self.assertEqual(redis.call("queue:generation"), "1")
            with patch.dict(os.environ, VELA_REDIS_PASSWORD="bad-password"):
                error = self.web(self.a, "queue:stats", error=True)
                self.assertNotIn("bad-password", error)
                self.invoke(self.a, "once", "no", error=True)
            with patch.dict(os.environ, VELA_REDIS_NAMESPACE=""):
                self.web(self.a, "queue:stats", error=True)
                self.invoke(self.a, "once", "no", error=True)


if __name__ == "__main__":
    unittest.main()
