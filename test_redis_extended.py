"""Namespaced Redis commands, bounded waits and conditional Lua with a private TLS server."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

from build import HERE, SCRATCH, compile_app
from test_services_production import certificates, secure_redis


APP = r'''import redis
import json

fn main() {
    scope = arg(1)
    op = arg(2)
    if op == "typed" {
        redis.set(scope, "n", "0")?
        if redis.setNx(scope, "n", "no")? { fail("overwrote a value") }
        if redis.decr(scope, "n")? != "-1" { fail("lost negative counter") }
        if redis.incr(scope, "n")? != "0" { fail("counter") }
        redis.setEx(scope, "text", "São", 90)?
        if !redis.exists(scope, "text")? || redis.ttl(scope, "text")? == "-1" { fail("missing TTL") }
        print(redis.get(scope, "text")?)
    }
    if op == "command" { print(redis.command(scope, arg(3))?) }
    if op == "tx" { print(redis.transaction(scope, arg(3))?) }
    if op == "missing" { print(redis.whenMissing(scope, "n", arg(3))?) }
    if op == "equal" { print(redis.whenEqual(scope, "n", arg(4), arg(3))?) }
    if op == "publish" { print(redis.publish(scope, "notices", arg(3))?) }
    if op == "listen" { print(redis.subscribe(scope, "notices")?) }
    if op == "left" { print(redis.blpop(scope, "list", 250)?) }
    if op == "right" { print(redis.brpop(scope, "list", 250)?) }
    if op == "zero" { print(redis.blpop(scope, "list", 0)?) }
    if op == "large" { print(redis.brpop(scope, "list", 3001)?) }
}
'''


@unittest.skipUnless(os.getenv("VELA_TEST_REDIS_SERVER"), "set VELA_TEST_REDIS_SERVER for Redis 7+ TLS")
class RedisExtended(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        SCRATCH.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(dir=SCRATCH)
        cls.addClassCleanup(tmp.cleanup)
        cls.home = Path(tmp.name)
        certificates(cls.home, cluster=True)
        cls.program = cls.home / "program"
        shutil.copyfile(HERE / "starter/redis.vel", cls.home / "redis.vel")
        (cls.home / "main.vel").write_text(APP)
        compile_app(cls.home, cls.program)

    def setUp(self):
        env = patch.dict(os.environ, {"VELA_TEST_REDIS_SERVER": os.environ["VELA_TEST_REDIS_SERVER"],
                         "VELA_ENV": "production", "VELA_REDIS_CA": str(self.home / "ca.pem"),
                         "VELA_REDIS_HOST": "127.0.0.1", "VELA_REDIS_USER": "default",
                         "VELA_REDIS_PASSWORD": "only-this-test", "VELA_REDIS_NAMESPACE": "demo"}, clear=True)
        env.start()
        self.addCleanup(env.stop)
        server = secure_redis(self.home)
        os.environ["VELA_REDIS_PORT"] = server.__enter__()
        self.addCleanup(server.__exit__, None, None, None)

    def invoke(self, op, data="", expected="", *, scope="shop", error=False):
        result = subprocess.run([self.program, scope, op, data if isinstance(data, str) else json.dumps(data), expected],
                                timeout=12, capture_output=True, text=True)
        self.assertEqual(result.returncode == 0, not error, result.stderr[:240])
        self.assertNotIn("only-this-test", result.stderr)
        return result.stdout.rstrip("\n")

    def test_string_helpers_and_multi_key_commands(self):
        self.assertEqual(self.invoke("typed"), "São")
        self.assertEqual(self.invoke("command", ["MSET", "a", "1", "b", "2"]), "OK")
        plan = [["MGET", "a", "b", "c"], ["EXISTS", "b", "c"], ["DEL", "a", "b"]]
        self.assertEqual(json.loads(self.invoke("tx", plan, scope="other")), [[None] * 3, 0, 0])
        self.assertEqual(json.loads(self.invoke("tx", plan)), [["1", "2", None], 1, 2])

    def test_conditional_script_binds_arguments_and_rejects_bad_plans(self):
        value = "São 'quoted' [1] \n"
        plan = [["MSET", "n", value, "b", "2"], ["MGET", "b", "n"]]
        self.assertEqual(json.loads(self.invoke("missing", plan)), ["OK", ["2", value]])
        self.assertEqual(self.invoke("missing", [["DEL", "n"]]), "null")
        self.assertEqual(self.invoke("equal", [["DEL", "n"]], "wrong"), "null")
        self.invoke("equal", [["DEL", "n"], ["EVAL", "x", "0"]], value, error=True)
        self.assertEqual(self.invoke("equal", [["DEL", "n", "b"]], value), "[2]")

    def test_invalid_key_positions_and_multiple_command_injection(self):
        for row in (["MSET", "a", "1", "", "2"], ["MGET", "a", None], ["MSET", "a", "1", "b"],
                    ["EVAL", "noop", "0"], ["SUBSCRIBE", "notices"], ["BLPOP", "list", "1"],
                    '["SET","a","1"],["SET","b","2"]'):
            self.invoke("command", row, error=True)
        self.assertEqual(json.loads(self.invoke("command", ["MGET", "a", "b"])), [None, None])

    def test_blocking_pops_timeout_and_order(self):
        self.invoke("tx", [["RPUSH", "list", "one"], ["RPUSH", "list", "two"]])
        self.invoke("zero", error=True)
        self.invoke("large", error=True)
        self.invoke("left", scope="other", error=True)
        self.assertEqual(self.invoke("right"), "two")
        self.assertEqual(self.invoke("left"), "one")
        self.invoke("left", error=True)

    def test_pubsub_is_scoped_and_closes_after_one_message(self):
        with subprocess.Popen([self.program, "shop", "listen"], text=True, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE) as listener:
            try:
                self.assertEqual(self.invoke("publish", "wrong", scope="other"), "0")
                deadline = time.monotonic() + 4
                while self.invoke("publish", "Olá") != "1":
                    self.assertLess(time.monotonic(), deadline)
                    time.sleep(0.01)
                out, err = listener.communicate(timeout=8)
                self.assertEqual(listener.returncode, 0, err)
                self.assertEqual(out.strip(), "Olá")
            finally:
                if listener.poll() is None:
                    listener.kill()
        self.assertEqual(self.invoke("publish", "again"), "0")

    def test_cluster_rejects_pubsub_and_waits(self):
        with patch.dict(os.environ, VELA_REDIS_CLUSTER="127.0.0.1:12345"):
            for op in ("listen", "publish", "left", "right"):
                self.invoke(op, error=True)
