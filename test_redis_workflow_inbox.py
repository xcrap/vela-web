"""Workflow signals shared by independent app volumes over loopback Redis TLS."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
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
from service import redis
from test_auth import AuthHarness
from test_services_production import certificates, secure_redis
from test_workflow_inbox import APP

PROGRAM = r"""import workflow

fn main() {
    op = arg(1)
    db = arg(2)
    key = arg(3)
    name = arg(4)
    if op == "awaits" {
        if workflow.awaits(db, key, name)? { print("yes") }
        else { print("no") }
    }
    if op == "inbox" { print(workflow.inbox(db, key)?) }
    if op == "entry" { print(workflow.entry(db, key, name)?) }
    if op == "withdraw" { workflow.withdraw(db, key, name)? }
    if op == "resume" { workflow.resume(db, key, name, arg(5))? }
    if op == "suspension" {
        s = workflow.suspension(db, key)?
        print(s.signal)
        print(text(s.deadline))
        if s.paused { print("paused") }
        if s.delivered { print("delivered") }
    }
}
"""


@contextmanager
def shared_queue(root):
    with tempfile.TemporaryDirectory(dir=root) as path:
        home = Path(path)
        certificates(home)
        with secure_redis(home) as port:
            settings = {"VELA_ENV": "testing", "VELA_QUEUE_DRIVER": "redis", "VELA_REDIS_NAMESPACE": "demo",
                        "VELA_QUEUE": "signals", "VELA_REDIS_HOST": "127.0.0.1", "VELA_REDIS_PORT": port,
                        "VELA_REDIS_TLS": "1", "VELA_REDIS_CA": str(home / "ca.pem"),
                        "VELA_REDIS_PASSWORD": "only-this-test"}
            env = {k: v for k, v in os.environ.items() if not k.startswith("VELA_")}
            with patch.dict(os.environ, {**env, **settings}, clear=True):
                redis.install()
                yield settings


@unittest.skipUnless(os.getenv("VELA_TEST_REDIS_SERVER"), "set VELA_TEST_REDIS_SERVER for Redis 7+ TLS")
class RedisWorkflowInbox(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        SCRATCH.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(dir=SCRATCH)
        cls.addClassCleanup(tmp.cleanup)
        cls.app = Path(tmp.name)
        cls.program = cls.app / "client"
        for name in ("services", "workflow"):
            shutil.copyfile(HERE / f"starter/{name}.vel", cls.app / f"{name}.vel")
        (cls.app / "main.vel").write_text(PROGRAM)
        compile_app(cls.app, cls.program)

    def setUp(self):
        store = shared_queue(self.app)
        store.__enter__()
        self.addCleanup(store.__exit__, None, None, None)

    def call(self, operation, *args, key="run", error=False):
        # The writer and reader deliberately have different storage paths.
        path = self.app / ("east.sqlite" if operation == "resume" else "west.sqlite")
        result = subprocess.run([self.program, operation, path, key, *args], cwd=self.app, text=True,
                                capture_output=True, timeout=15)
        self.assertEqual(result.returncode, 1 if error else 0, result.stderr)
        self.assertFalse(path.exists())
        return result.stderr if error else result.stdout.removesuffix("\n")

    def test_order_empty_payload_withdraw_and_queue_scope(self):
        plan = '[{"wait":"shipped"},{"wait":"approved"}]'
        redis.call("workflow:start", "run", plan)
        self.assertEqual(self.call("awaits", "shipped"), "yes")
        self.assertEqual(self.call("awaits", "unknown"), "no")
        self.call("resume", "shipped", "+São Jorge\n")
        self.call("resume", "approved", "")
        self.assertEqual(json.loads(self.call("inbox")), [{"name": "approved", "payload": ""},
                                                         {"name": "shipped", "payload": "+São Jorge\n"}])
        self.assertEqual(self.call("entry", "approved"), "")
        self.assertEqual(self.call("entry", "shipped"), "+São Jorge\n")
        with patch.dict(os.environ, VELA_QUEUE="other"):
            self.assertEqual(self.call("awaits", "shipped"), "no")
            self.assertIn("unknown workflow", self.call("inbox", error=True))
            self.assertIn("no workflow inbox entry", self.call("entry", "approved", error=True))
        self.call("withdraw", "approved")
        self.assertIn("invalid workflow state", self.call("withdraw", "approved", error=True))
        self.assertEqual(redis.call("workflow:claim"), "advanced")
        self.assertEqual(self.call("awaits", "shipped"), "no")
        self.assertEqual(self.call("inbox"), "[]")
        self.assertEqual(redis.call("workflow:result", "run", "0"), "+São Jorge\n")

    def test_suspension_delivery_while_paused_and_retry(self):
        redis.call("workflow:start", "run", '[{"wait":"ship","timeout":120}]')
        self.assertIn("workflow not suspended", self.call("suspension", error=True))
        self.assertEqual(redis.call("workflow:claim"), "advanced")
        name, deadline = self.call("suspension").splitlines()
        self.assertEqual(name, "ship")
        self.assertGreater(int(deadline), int(time.time()))
        redis.call("workflow:pause", "run")
        self.call("resume", "ship", "yes")
        self.assertEqual(self.call("suspension").splitlines(), ["ship", deadline, "paused", "delivered"])
        self.assertEqual(redis.call("workflow:claim"), "")
        self.call("withdraw", "ship", error=True)
        redis.call("workflow:continue", "run")
        self.assertEqual(self.call("suspension").splitlines(), ["ship", deadline, "delivered"])
        self.call("withdraw", "ship", error=True)
        self.assertEqual(redis.call("workflow:claim"), "advanced")
        self.assertEqual(self.call("inbox"), "[]")
        self.assertEqual(self.call("awaits", "ship"), "no")
        self.call("resume", "ship", "late", error=True)
        self.assertEqual(redis.call("workflow:result", "run", "0"), "yes")
        redis.call("workflow:forget", "run")
        self.assertIn("unknown workflow", self.call("suspension", error=True))

    def test_withdraw_racing_consumption_has_one_winner(self):
        redis.call("workflow:start", "run", '[{"wait":"go"}]')
        self.call("resume", "go", "go")
        with ThreadPoolExecutor(2) as pool:
            claim = pool.submit(redis.call, "workflow:claim")
            removed = redis.call("workflow:withdraw", "run", "go")
            self.assertEqual(claim.result(), "advanced")
        self.assertIn(removed, ("0", "1"))
        state = json.loads(redis.call("workflow:status", "run"))["state"]
        self.assertEqual(state, "waiting" if removed == "1" else "done")
        self.assertEqual(self.call("inbox"), "[]")
        if state == "waiting":
            self.assertEqual(self.call("suspension").splitlines(), ["go", "0"])
            redis.call("workflow:cancel", "run")
        self.assertEqual(self.call("awaits", "go"), "no")
        self.call("suspension", error=True)

    def test_bounded_snapshot_preserves_individual_payloads(self):
        names = [f"wait{i}" for i in range(12)]
        redis.call("workflow:start", "run", json.dumps([{"wait": name} for name in names]))
        payload = "\x01" * 16384  # JSON expansion exceeds the snapshot bound.
        for name in names:
            redis.call("workflow:resume", "run", name, payload)
        with self.assertRaisesRegex(ValueError, "exceeds 1 MiB"):
            redis.call("workflow:inbox", "run")
        self.call("inbox", error=True)
        self.assertEqual(self.call("entry", names[-1]), payload)
        redis.call("workflow:cancel", "run")
        self.assertEqual(self.call("awaits", names[0]), "no")
        redis.call("workflow:forget", "run")
        redis.call("workflow:start", "run", '[{"wait":"wait0"}]')
        self.assertEqual(self.call("inbox"), "[]")


@unittest.skipUnless(os.getenv("VELA_TEST_REDIS_SERVER"), "set VELA_TEST_REDIS_SERVER for Redis 7+ TLS")
class RedisWorkflowLinks(AuthHarness):
    source = APP

    def environment(self):
        return {**super().environment(), **self.settings}

    def setUp(self):
        store = shared_queue(self.app)
        self.settings = store.__enter__()
        self.addCleanup(store.__exit__, None, None, None)
        super().setUp()

    def test_live_wait_required_and_replay_rejected(self):
        intent = {"key": "order", "signal": "approved", "payload": "yes"}
        self.request(422, "/link", data=intent)
        redis.call("workflow:start", "order", '[{"wait":"approved"}]')
        self.request(422, "/link", data={**intent, "signal": "other"})
        self.assertEqual(redis.call("workflow:claim"), "advanced")
        url = self.request(200, "/link", data=intent)[1]
        origin = f"http://127.0.0.1:{self.port}"
        self.assertTrue(url.startswith(origin + "/resume?"))
        path = url[len(origin):]
        self.request(403, path.replace("payload=yes", "payload=no"))
        self.request(200, path)
        self.assertEqual(self.request(409, path)[1]["error"], "workflow signal already delivered")
        self.assertEqual(self.request(200, "/entry?run=order&signal=approved")[1], "yes")
        self.assertEqual(redis.call("workflow:claim"), "advanced")
        self.request(422, "/link", data=intent)
        self.request(409, path)
        self.assertEqual(self.request(200, "/inbox?run=order")[1], [])
