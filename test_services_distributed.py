"""Two independent app volumes, a real TLS Redis server and no external credentials."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, redirect_stdout
import io
import json
import os
from pathlib import Path
import shutil
import socket
import sqlite3
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from service import redis
from test_services import HERE, SCRATCH, fixture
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
        cls.tls = certificates(cls.root, cluster=True)
        app = cls.root / "source"
        cls.bundle = cls.root / "bundle"
        shutil.copytree(HERE / "starter", app)
        (app / "main.vel").write_text("import batches\nimport json\n" + PROGRAM.replace("    op = arg(1)", """
    op = arg(1)
    if op == "chain-jobs" { batches.chain(arg(2), arg(3), arg(4))? }
    if op == "extend-jobs" { batches.add(arg(2), arg(3), "part", arg(4))? }
    if op == "after-jobs" { batches.after(arg(2), arg(3), arg(4), "count")? }
    if op == "inspect-jobs" { print(batches.status(arg(2), arg(3))?) }
    if op == "retry-jobs" { batches.retry(arg(2), arg(3))? }
    if op == "forget-jobs" { batches.forget(arg(2), arg(3))? }
    if op == "cancel-jobs" { batches.cancel(arg(2), arg(3))? }
    if op == "cancel-from-json" { batches.cancel(arg(2), json.getString(arg(3), "key")?)? }
"""))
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

    def test_batch_chain_and_hooks_across_volumes(self):
        plan = '[{"name":"gate","payload":"one","tries":1},{"name":"count","payload":"two"}]'
        extra = '[{"name":"count","payload":"three"}]'
        with self.server():
            self.invoke(self.a, "chain-jobs", "daily", plan)
            self.invoke(self.b, "chain-jobs", "daily", plan)
            self.invoke(self.b, "extend-jobs", "daily", extra)
            self.invoke(self.a, "extend-jobs", "daily", extra)
            self.invoke(self.a, "extend-jobs", "daily", plan, error=True)
            self.invoke(self.b, "after-jobs", "daily", "done")
            self.web(self.a, "queue:work", "--concurrency", "3", error=True)
            state = json.loads(self.invoke(self.b, "inspect-jobs", "daily"))
            self.assertEqual((state["total"], state["pending"], state["failed"]), (3, 2, 1))
            self.assertEqual(redis.call("queue:reserve"), "")
            self.invoke(self.a, "enable", "")
            self.invoke(self.b, "retry-jobs", "daily")
            self.web(self.b, "queue:work", "--concurrency", "2")
            self.assertEqual(json.loads(self.web(self.a, "batch:status", "daily"))["state"], "done")
            self.invoke(self.b, "after-jobs", "daily", "done")
            self.assertEqual(redis.call("queue:reserve"), "")
            messages = json.loads(self.web(self.b, "notifications:list", "count"))
            self.assertEqual(len(messages), 3)
            self.assertEqual({m["message"] for m in messages}, {"two", "three", "daily"})
            self.invoke(self.b, "forget-jobs", "daily")
            self.invoke(self.a, "inspect-jobs", "daily", error=True)

    def test_hooks_hold_batch_key_until_acknowledged(self):
        with self.server():
            self.web(self.a, "batch:start", "daily", '[{"name":"count","payload":"one"}]')
            self.invoke(self.a, "cancel-from-json", json.dumps({"key": "daily" + chr(0) + "other"}), error=True)
            self.web(self.b, "batch:after", "daily", "done", "count")
            self.web(self.a, "queue:work", "--limit", "1")
            self.web(self.b, "batch:forget", "daily", error=True)
            hook = json.loads(redis.call("queue:reserve"))
            self.assertEqual(hook["payload"], "daily")
            self.invoke(self.a, "forget-jobs", "daily", error=True)
            self.assertEqual(redis.call("queue:finish", hook["id"], hook["lease"], ""), "1")
            self.invoke(self.a, "forget-jobs", "daily")
            self.web(self.a, "batch:start", "daily", '[{"name":"count","payload":"one"}]')

    def test_batch_fencing_pause_retry_cancel(self):
        job = '{"name":"count","tries":1}'
        plan = "[" + ",".join([job] * 4) + "]"
        with self.server():
            for bad in ("{}", "[]", '[{"name":"good"},{"name":"/"}]', '[{"name":"a","tries":0}]',
                        '[{"name":"x","name":"y"}]', '[{"name":"x","tries":1.0}]'):
                self.web(self.a, "batch:start", "bad", bad, error=True)
                self.invoke(self.a, "chain-jobs", "bad", bad, error=True)
            self.assertEqual(redis.call("queue:reserve"), "")
            self.web(self.a, "batch:start", "p", plan)
            first, second = [json.loads(redis.call("queue:reserve")) for _ in range(2)]
            redis.call("queue:finish", first["id"], first["lease"], "failed")
            self.assertEqual(redis.call("queue:reserve"), "")
            self.web(self.a, "queue:retry", first["id"], error=True)
            self.web(self.b, "queue:cancel", second["id"], error=True)
            self.web(self.b, "batch:retry", "p")
            self.assertTrue(redis.call("queue:reserve"))
            self.invoke(self.a, "cancel-jobs", "p")
            self.assertEqual(redis.call("queue:finish", second["id"], second["lease"], ""), "0")
            self.assertEqual(json.loads(self.web(self.a, "batch:status", "p"))["cancelled"], 4)
            self.assertEqual(json.loads(self.web(self.b, "queue:stats")), [])
            self.web(self.b, "batch:prune", "--hours", "1")
            self.invoke(self.a, "forget-jobs", "p")

    def test_batch_continues_after_exhaustion_and_reports_only_counts(self):
        plan = '[{"name":"gate","tries":1},{"name":"count","payload":"private"}]'
        with self.server():
            self.web(self.a, "batch:start", "continue", plan, "--allow-failures")
            self.web(self.a, "batch:after", "continue", "failed", "count")
            self.web(self.b, "queue:work", error=True)
            data = self.web(self.a, "batch:status", "continue")
            self.assertNotIn("private", data)
            status = json.loads(data)
            self.assertEqual((status["state"], status["completed"], status["failed"]), ("failed", 1, 1))
            self.assertEqual(len(json.loads(self.web(self.b, "notifications:list", "count"))), 2)
            self.web(self.b, "batch:forget", "continue")
            self.assertEqual(json.loads(self.web(self.a, "queue:stats")), [])

    def test_cluster_routing(self):
        from test_redis_cluster import cluster, on
        with cluster(self.home) as ports:
            # Unknown primaries stop installation before any library is changed.
            with patch.dict(os.environ, VELA_REDIS_CLUSTER="127.0.0.1:" + ports[1]):
                self.assertIn("Unapproved", self.web(self.a, "queue:install", error=True))
            with patch.dict(os.environ, VELA_QUEUE="other"):
                self.assertIn("queue:install", self.web(self.a, "queue:stats", error=True))
            self.web(self.a, "queue:install")
            # The seed owns demo:other, node 2 owns demo:many, node 3 owns demo:default.
            for queue in ("other", "many", "default"):
                with patch.dict(os.environ, VELA_QUEUE=queue):
                    self.invoke(self.a, "once", json.dumps({"recipient": "ana", "message": queue}))
                    self.assertEqual(json.loads(self.web(self.b, "queue:stats")),
                                     [{"state": "ready", "count": 1}])
                    self.web(self.b, "queue:work")
            inbox = json.loads(self.web(self.b, "notifications:list", "ana"))
            self.assertEqual(sorted(msg["message"] for msg in inbox), ["default", "many", "other"])
            self.assertEqual(self.invoke(self.a, "count"), "1")
            self.assertEqual(self.invoke(self.b, "count"), "2")
            self.invoke(self.a, "set", "cluster")
            self.assertEqual(self.invoke(self.b, "get"), "cluster")
            self.invoke(self.a, "del")
            with patch.dict(os.environ, VELA_REDIS_CLUSTER="127.0.0.1:" + ports[1]):
                self.assertIn("Unapproved", self.web(self.a, "queue:stats", error=True))
                self.assertIn("unapproved", self.invoke(self.a, "count", error=True))
            # The first TCP connection fails before AUTH. A second seed is safe.
            with socket.socket() as down:
                down.bind(("127.0.0.1", 0))
                with patch.dict(os.environ, VELA_REDIS_PORT=str(down.getsockname()[1])):
                    self.assertEqual(self.invoke(self.a, "count"), "3")
                    self.assertEqual(self.web(self.b, "queue:stats"), "[]")
            # Move an empty slot. The original owner replies ASK until handoff.
            key = "vela:4:prod:sample"
            slot = on(ports[1], "CLUSTER", "KEYSLOT", key)
            src, dst = ports[1], ports[2]
            on(dst, "CLUSTER", "SETSLOT", slot, "IMPORTING", on(src, "CLUSTER", "MYID"))
            on(src, "CLUSTER", "SETSLOT", slot, "MIGRATING", on(dst, "CLUSTER", "MYID"))
            self.invoke(self.a, "set", "moving")
            self.assertEqual(redis.raw("GET", key, key=key), "moving")
            self.assertEqual(self.invoke(self.b, "get"), "moving")
            self.assertEqual(on(dst, "CLUSTER", "COUNTKEYSINSLOT", slot), "1")

    def test_cluster_errors_do_not_replay_writes(self):
        from test_redis_cluster import Fault
        with fixture(Fault) as seed, fixture(Fault) as second:
            seed.context = second.context = self.tls
            seed_port, peer = str(seed.server_address[1]), str(second.server_address[1])
            os.environ.update(VELA_REDIS_PORT=seed_port, VELA_REDIS_CLUSTER="127.0.0.1:" + peer)
            second.reply = b"+OK\r\n"
            for seed.reply in (b"", b"-TRYAGAIN busy\r\n", b"-MOVED 9 :" + peer.encode() + b"\r\n"):
                seed.commands.clear()
                self.invoke(self.a, "count", error=True)
                self.web(self.b, "queue:push", "notify", "{}", error=True)
                self.assertEqual(seed.commands, [b"AUTH", b"EVAL", b"AUTH", b"FCALL"])
                self.assertEqual(second.commands, [])
            # Two misconfigured peers keep redirecting the request back and forth.
            for slot, invoke in ((16337, lambda: self.invoke(self.a, "count", error=True)),
                                 (15166, lambda: self.web(self.b, "queue:stats", error=True))):
                seed.commands.clear()
                second.commands.clear()
                seed.reply = f"-MOVED {slot} :{peer}\r\n".encode()
                second.reply = f"-MOVED {slot} :{seed_port}\r\n".encode()
                self.assertIn("redirects", invoke())
                self.assertEqual(seed.commands.count(b"AUTH") + second.commands.count(b"AUTH"), 5)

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
