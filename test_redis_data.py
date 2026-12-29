"""Authenticated data commands, a complete pipelined write, and a real cluster."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from build import HERE, SCRATCH, compile_app
from test_services import Relay, fixture
from test_services_production import certificates, secure_redis
from test_redis_cluster import cluster


SOURCE = """
import redis

fn main() {
    scope = arg(2)
    if arg(1) == "pipe" { print(redis.pipeline(scope, arg(3))?) }
    if arg(1) == "tx" { print(redis.transaction(scope, arg(3))?) }
    if arg(1) == "get" { print(redis.hget(scope, "author", "name")?) }
    if arg(1) == "typed" {
        if redis.hset(scope, "author", "name", arg(3))? != 1 { fail("new field") }
        redis.rpush(scope, "books", "two")?
        redis.lpush(scope, "books", "one")?
        redis.sadd(scope, "topics", "fiction")?
        if !redis.sismember(scope, "topics", "fiction")? { fail("set") }
        redis.zadd(scope, "ranked", 30, "b")?
        redis.zadd(scope, "ranked", 20, "a")?
        if !redis.expire(scope, "author", 300)? { fail("expire") }
        print(redis.lrange(scope, "books", 0, -1)?)
        print(redis.zrange(scope, "ranked", 0, -1)?)
        print(redis.smembers(scope, "topics")?)
    }
}
"""


class Wire(Relay):
    # Withhold the first data reply until both commands arrive.
    def handle(self):
        for index in range(3):
            size = self.rfile.readline()
            if not size:
                return
            fields = []
            for _ in range(int(size[1:])):
                count = int(self.rfile.readline()[1:])
                fields.append(self.rfile.read(count))
                self.rfile.read(2)
            self.server.commands.append(fields[0])
            if index == 0:
                self.wfile.write(b"+OK\r\n")
        self.wfile.write(self.server.reply)


@unittest.skipUnless(os.getenv("VELA_TEST_REDIS_SERVER"), "set VELA_TEST_REDIS_SERVER for Redis 7+ TLS")
class RedisData(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        SCRATCH.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(dir=SCRATCH)
        cls.addClassCleanup(tmp.cleanup)
        cls.home = Path(tmp.name)
        cls.context = certificates(cls.home, cluster=True)
        cls.program = cls.home / "program"
        shutil.copyfile(HERE / "starter/redis.vel", cls.home / "redis.vel")
        (cls.home / "main.vel").write_text(SOURCE)
        compile_app(cls.home, cls.program)

    def setUp(self):
        env = patch.dict(os.environ, {"VELA_TEST_REDIS_SERVER": os.environ["VELA_TEST_REDIS_SERVER"],
                         "VELA_ENV": "production", "VELA_REDIS_CA": str(self.home / "ca.pem"),
                         "VELA_REDIS_HOST": "127.0.0.1", "VELA_REDIS_USER": "default",
                         "VELA_REDIS_PASSWORD": "only-this-test", "VELA_REDIS_NAMESPACE": "demo"}, clear=True)
        env.start()
        self.addCleanup(env.stop)

    def run_app(self, op, data, scope="default", error=False):
        result = subprocess.run([self.program, op, scope, data if isinstance(data, str) else json.dumps(data)],
                                timeout=12, text=True, capture_output=True)
        self.assertEqual(result.returncode == 0, not error, result.stderr[:180])
        self.assertNotIn("only-this-test", result.stderr)
        return result.stdout.strip()

    def test_typed_data_and_isolation(self):
        with secure_redis(self.home) as port:
            os.environ["VELA_REDIS_PORT"] = port
            rows = self.run_app("typed", "São Miguel")
            self.assertEqual([json.loads(r) for r in rows.splitlines()], [["one", "two"], ["a", "b"], ["fiction"]])
            self.assertEqual(self.run_app("get", ""), "São Miguel")
            self.run_app("get", "", scope="different", error=True)
            with patch.dict(os.environ, VELA_REDIS_NAMESPACE="other"):
                self.run_app("get", "", error=True)
            plan = [["LPOP", "books"], ["HGET", "author", "missing"], ["ZSCORE", "ranked", "a"],
                    ["SREM", "topics", "fiction"], ["GET", "missing"]]
            self.assertEqual(json.loads(self.run_app("tx", plan)), ["one", None, "20", 1, None])

    def test_validate_entire_batch_before_writing(self):
        with secure_redis(self.home) as port:
            os.environ["VELA_REDIS_PORT"] = port
            for row in [["EVAL", "ignored"], ["MULTI"], ["SET", "key", "x", "y"], ["GET", ""],
                        ["LPUSH", "key", None], ["GET", "bad\x00key"], ["ZADD", "z", "NaN", "x"]]:
                self.run_app("pipe", [["SET", "counter", "bad"], row], error=True)
            self.run_app("tx", [["GET", "key"]] * 65, error=True)
            self.run_app("pipe", [["GET", "key"]], scope="bad{tag}", error=True)
            self.assertEqual(json.loads(self.run_app("pipe", [["GET", "counter"]])), [None])

    def test_one_write_and_no_replay(self):
        with fixture(Wire) as server:
            server.context = self.context
            os.environ["VELA_REDIS_PORT"] = str(server.server_address[1])
            for reply, error in ((b":1\r\n$1\r\nx\r\n", False), (b"", True), (b":1\r\n*1000000\r\n", True)):
                server.commands.clear()
                server.reply = reply
                rows = self.run_app("pipe", [["INCRBY", "n", "1"], ["GET", "key"]], error=error)
                if not error:
                    self.assertEqual(json.loads(rows), [1, "x"])
                self.assertEqual(server.commands, [b"AUTH", b"INCRBY", b"GET"])

    def test_execution_error_is_not_a_rollback(self):
        with secure_redis(self.home) as port:
            os.environ["VELA_REDIS_PORT"] = port
            plan = [["INCRBY", "count", "1"], ["SADD", "count", "wrong type"], ["INCRBY", "count", "1"]]
            self.run_app("tx", plan, error=True)
            self.assertEqual(json.loads(self.run_app("pipe", [["GET", "count"]])), ["2"])
            self.assertEqual(json.loads(self.run_app("pipe", [["SET", "empty", ""], ["GET", "empty"]])), ["OK", ""])

    def test_cluster_routing(self):
        with cluster(self.home):
            for op in ("tx", "pipe"):
                rows = self.run_app(op, [["SET", "a", "plain"], ["SET", "b", "two"], ["GET", "b"]])
                self.assertEqual(json.loads(rows), ["OK", "OK", "two"])
