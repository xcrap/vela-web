"""Compiled tenant and channel scoped long-poll fallback over real SQLite."""

import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

from build import HERE, SCRATCH, compile_app

PROGRAM = r'''import polling
import scan

fn number(value: string) -> u64 {
    n = scan.integer(value, 0)
    return u64(n.value)
}

fn main() {
    op = arg(1)
    db = arg(2)
    if op == "install" {
        polling.install(db)?
        print("ok")
    }
    if op == "grant" {
        polling.grant(db, arg(3), arg(4), arg(5))?
        print("ok")
    }
    if op == "revoke" {
        polling.revoke(db, arg(3), arg(4), arg(5))?
        print("ok")
    }
    if op == "publish" { print(text(polling.publish(db, arg(3), arg(4), arg(5), arg(6), arg(7), arg(8))?)) }
    if op == "flood" {
        last = u64(0)
        for i in 0..number(arg(6)) {
            last = polling.publish(db, arg(3), arg(4), arg(5), "", "tick", "{\"i\":" + text(i) + "}")?
        }
        print(text(last))
    }
    if op == "read" {
        cursor = polling.parseCursor(arg(6))?
        print(polling.read(db, arg(3), arg(4), arg(5), cursor, number(arg(7)), number(arg(8)))?)
    }
    if op == "prune" { print(text(polling.prune(db)?)) }
    if op == "budget" {
        first = polling.pollingBudget(number(arg(3)))
        second = polling.pollingBudget(number(arg(3)))
        print(text(first) + " " + text(second))
    }
}
'''


class Polling(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        SCRATCH.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(prefix="polling-", dir=SCRATCH)
        cls.addClassCleanup(tmp.cleanup)
        cls.root = Path(tmp.name)
        cls.program = cls.root / "compiled"
        shutil.copyfile(HERE / "starter/polling.vel", cls.root / "polling.vel")
        (cls.root / "main.vel").write_text(PROGRAM)
        compile_app(cls.root, cls.program)

    def setUp(self):
        env = patch.dict(os.environ, {"VELA_ENV": "testing", "HOME": str(self.root),
                                      "TMPDIR": str(self.root)}, clear=True)
        env.start()
        self.addCleanup(env.stop)
        self.db = self.root / f"{self._testMethodName}.sqlite3"
        sqlite3.connect(self.db).close()
        self.assertEqual(self.run_op("install"), "ok")
        for user in ("ana", "bob", "carol"):
            self.run_op("grant", "acme", "board", user)

    def invoke(self, *args, error=None, env=None):
        """An empty error string accepts any failure message."""
        p = subprocess.run([str(self.program), *args], cwd=self.root, capture_output=True, timeout=40,
                           text=True, env={**os.environ, **(env or {})})
        self.assertEqual(p.returncode == 0, error is None, p.stderr[:500])
        if error:
            self.assertIn(error, p.stderr)
        return p.stdout.removesuffix("\n")

    def run_op(self, op, *args, error=None, env=None):
        return self.invoke(op, str(self.db), *map(str, args), error=error, env=env)

    def publish(self, sender, data="{}", recipient="", event="note", tenant="acme", channel="board", error=None):
        out = self.run_op("publish", tenant, sender, channel, recipient, event, data, error=error)
        return None if error else int(out)

    def read(self, user, cursor=0, limit=100, wait=0, tenant="acme", channel="board", error=None, env=None):
        out = self.run_op("read", tenant, user, channel, cursor, limit, wait, error=error, env=env)
        return None if error else json.loads(out)

    def rows(self, sql, *args):
        con = sqlite3.connect(self.db)
        try:
            with con:
                return con.execute(sql, args).fetchall()
        finally:
            con.close()

    def test_install_is_explicit_and_idempotent(self):
        bare = self.root / "bare.sqlite3"
        sqlite3.connect(bare).close()
        self.invoke("grant", str(bare), "acme", "board", "ana", error="no such table")
        self.assertEqual(self.run_op("install"), "ok")
        tables = {r[0] for r in self.rows("SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertTrue({"_vx_poll_streams", "_vx_poll_members", "_vx_poll_events"} <= tables)

    def test_publish_read_and_cursor(self):
        self.assertEqual(self.read("bob"), {"cursor": 0, "stale": False, "events": []})
        self.assertEqual(self.publish("ana", '{"text":"São Jorge","n":[1,2]}'), 1)
        page = self.read("bob")
        self.assertEqual(page["cursor"], 1)
        self.assertFalse(page["stale"])
        (event,) = page["events"]
        self.assertEqual({k: event[k] for k in ("cursor", "event", "sender", "data")},
                         {"cursor": 1, "event": "note", "sender": "ana", "data": {"text": "São Jorge", "n": [1, 2]}})
        self.assertIsInstance(event["at"], int)
        self.assertEqual(self.read("bob", 1), {"cursor": 1, "stale": False, "events": []})
        self.assertEqual(self.read("ana", 0)["events"][0]["cursor"], 1)

    def test_pages_are_ordered_and_bounded(self):
        for i in range(5):
            self.publish("ana", json.dumps({"i": i}))
        seen, cursor = [], 0
        for expected in ([1, 2], [3, 4], [5]):
            page = self.read("bob", cursor, 2)
            self.assertEqual([e["cursor"] for e in page["events"]], expected)
            cursor = page["cursor"]
            seen += [e["data"]["i"] for e in page["events"]]
        self.assertEqual((cursor, seen), (5, [0, 1, 2, 3, 4]))
        self.assertEqual(len(self.read("bob", 0, 100)["events"]), 5)

    def test_private_events_reach_only_the_recipient(self):
        self.publish("ana", '{"secret":true}', recipient="bob")
        self.publish("ana", '{"public":true}')
        self.publish("ana", '{"secret":2}', recipient="carol")
        self.assertEqual([e["cursor"] for e in self.read("bob")["events"]], [1, 2])
        self.assertEqual([e["cursor"] for e in self.read("carol")["events"]], [2, 3])
        # The sender is not the recipient and does not see it either.
        ana = self.read("ana")
        self.assertEqual([e["data"] for e in ana["events"]], [{"public": True}])
        self.assertEqual(ana["cursor"], 3)
        # A full page of one member never ends before another's private event.
        self.assertEqual(self.read("bob", 0, 1)["cursor"], 1)
        self.assertEqual(self.read("bob", 2, 1), {"cursor": 3, "stale": False, "events": []})
        self.publish("ana", "{}", recipient="dave", error="unknown poll recipient")
        self.assertEqual(self.rows("SELECT head FROM _vx_poll_streams"), [(3,)])

    def test_tenant_channel_and_member_isolation(self):
        self.publish("ana", '{"secret":"acme"}')
        for tenant, channel, user in (("other", "board", "bob"), ("acme", "other", "bob"),
                                      ("acme", "board", "Bob"), ("acme", "board", "dave")):
            self.read(user, tenant=tenant, channel=channel, error="poll channel unavailable")
            self.read(user, tenant=tenant, channel=channel, wait=5000, error="poll channel unavailable")
            self.publish(user, tenant=tenant, channel=channel, error="poll channel unavailable")
        self.run_op("grant", "other", "board", "bob")
        self.assertEqual(self.read("bob", tenant="other"), {"cursor": 0, "stale": False, "events": []})
        # A quoted tenant cannot reach another tenant's stream.
        self.run_op("grant", 'acme","board', "board", "eve")
        self.read("eve", error="poll channel unavailable")
        self.assertEqual(self.read("eve", tenant='acme","board')["events"], [])
        self.assertEqual(self.rows("SELECT count(*) FROM _vx_poll_events"), [(1,)])

    def test_revoke_and_regrant_hide_history(self):
        self.publish("ana", '{"n":1}')
        self.assertEqual(self.run_op("revoke", "acme", "board", "bob"), "ok")
        self.assertEqual(self.run_op("revoke", "acme", "board", "bob"), "ok")
        self.read("bob", error="poll channel unavailable")
        self.publish("bob", error="poll channel unavailable")
        self.publish("ana", '{"n":2}', recipient="bob", error="unknown poll recipient")
        self.publish("ana", '{"n":3}')
        self.run_op("grant", "acme", "board", "bob")
        self.assertEqual(self.read("bob"), {"cursor": 2, "stale": False, "events": []})
        self.publish("ana", '{"n":4}')
        self.assertEqual([e["data"]["n"] for e in self.read("bob")["events"]], [4])
        # A repeated grant keeps the original start.
        self.run_op("grant", "acme", "board", "carol")
        self.assertEqual(len(self.read("carol")["events"]), 3)

    def test_member_limit(self):
        con = sqlite3.connect(self.db)
        with con:
            (stream,) = con.execute("SELECT stream FROM _vx_poll_streams").fetchone()
            con.executemany("INSERT INTO _vx_poll_members VALUES (?,?,0)", [(stream, f"u{i}") for i in range(997)])
        con.close()
        self.run_op("grant", "acme", "board", "late", error="poll member limit reached")
        self.run_op("grant", "acme", "board", "ana")
        self.assertEqual(self.rows("SELECT count(*) FROM _vx_poll_members"), [(1000,)])

    def test_count_retention_and_stale_cursors(self):
        self.assertEqual(self.run_op("flood", "acme", "ana", "board", 1003), "1003")
        self.assertEqual(self.rows("SELECT count(*), min(seq), max(seq) FROM _vx_poll_events"), [(1000, 4, 1003)])
        self.assertEqual(self.read("bob", 0, wait=5000), {"cursor": 1003, "stale": True, "events": []})
        self.assertEqual(self.read("bob", 2), {"cursor": 1003, "stale": True, "events": []})
        page = self.read("bob", 3)
        self.assertFalse(page["stale"])
        self.assertEqual([e["cursor"] for e in page["events"]], list(range(4, 104)))
        self.assertEqual(page["cursor"], 103)
        self.assertEqual(self.read("bob", 1004, wait=5000), {"cursor": 1003, "stale": True, "events": []})
        # A member admitted after the loss missed nothing it was entitled to.
        self.run_op("grant", "acme", "board", "dave")
        self.assertEqual(self.read("dave", 0), {"cursor": 1003, "stale": False, "events": []})

    def test_age_retention_and_prune(self):
        for i in range(3):
            self.publish("ana", json.dumps({"i": i}))
        self.rows("UPDATE _vx_poll_events SET created_at=unixepoch()-3600 WHERE seq<=2")
        self.assertEqual(self.read("bob", 0), {"cursor": 3, "stale": True, "events": []})
        self.assertEqual(self.read("bob", 1)["stale"], True)
        self.assertEqual([e["cursor"] for e in self.read("bob", 2)["events"]], [3])
        self.assertEqual(self.run_op("prune"), "2")
        self.assertEqual(self.run_op("prune"), "0")
        self.assertEqual(self.rows("SELECT seq FROM _vx_poll_events"), [(3,)])
        self.assertEqual(self.rows("SELECT head, floor_seq FROM _vx_poll_streams"), [(3, 2)])
        self.rows("UPDATE _vx_poll_events SET created_at=unixepoch()-3500")
        self.assertEqual([e["cursor"] for e in self.read("bob", 2)["events"]], [3])

    def test_invalid_inputs(self):
        for tenant in ("", "a" * 129, "ac\nme"):
            self.read("bob", tenant=tenant, error="invalid poll tenant")
            self.run_op("grant", tenant, "board", "bob", error="invalid poll tenant")
        for channel in ("", "a/b", "a b", "c" * 65, 'a"b'):
            self.read("bob", channel=channel, error="invalid poll channel")
            self.publish("ana", channel=channel, error="invalid poll channel")
        for user in ("", "u" * 129, "b\x7f"):
            self.read(user, error="invalid poll member")
            self.publish(user, error="invalid poll member")
            self.publish("ana", recipient=user or "x\n", error="invalid poll member")
        for event in ("", "bad event", "e" * 65):
            self.publish("ana", event=event, error="invalid poll event")
        for data in ("", "not json", '{"a":', json.dumps({"x": "y" * 8190})):
            self.publish("ana", data, error="invalid poll data")
        self.assertEqual(self.publish("ana", json.dumps({"x": "y" * 8183})), 1)
        for limit in (0, 101):
            self.read("bob", limit=limit, error="invalid poll limit")
        self.read("bob", wait=25001, error="invalid poll wait")
        for cursor in ("", "-1", "1a", " 1", "1" * 20):
            self.read("bob", cursor, error="invalid poll cursor")
        self.assertEqual(self.rows("SELECT head FROM _vx_poll_streams"), [(1,)])

    def elapsed_read(self, *args, **kwargs):
        start = time.monotonic()
        page = self.read(*args, **kwargs)
        return page, time.monotonic() - start

    def test_wait_is_bounded(self):
        page, took = self.elapsed_read("bob", 0, wait=0)
        self.assertEqual(page["events"], [])
        page, took = self.elapsed_read("bob", 0, wait=400)
        self.assertEqual(page, {"cursor": 0, "stale": False, "events": []})
        self.assertGreaterEqual(took, 0.4)
        self.assertLess(took, 3)
        # Ready events and stale cursors return without waiting for the budget.
        self.publish("ana")
        page, took = self.elapsed_read("bob", 0, wait=20000)
        self.assertEqual(len(page["events"]), 1)
        self.assertLess(took, 3)
        page, took = self.elapsed_read("bob", 9, wait=20000)
        self.assertTrue(page["stale"])
        self.assertLess(took, 3)

    def test_publish_wakes_a_waiting_reader(self):
        reader = subprocess.Popen([str(self.program), "read", str(self.db), "acme", "bob", "board", "0", "10", "4000"],
                                  cwd=self.root, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            time.sleep(0.3)
            started = time.monotonic()
            self.publish("ana", '{"wake":1}', recipient="carol")
            self.publish("ana", '{"wake":2}', recipient="bob")
            out, err = reader.communicate(timeout=15)
        finally:
            if reader.poll() is None:
                reader.kill()
                reader.wait()
        self.assertEqual(reader.returncode, 0, err)
        self.assertLess(time.monotonic() - started, 3)
        page = json.loads(out)
        self.assertEqual(([e["data"] for e in page["events"]], page["cursor"]), ([{"wake": 2}], 2))

    def test_worker_deadline_caps_the_wait(self):
        for setting, requested, expected in (
                (None, 25000, "5000 5000"), (None, 300, "300 300"), ("1000", 25000, "500 500"),
                ("120000", 25000, "25000 25000"), ("60000", 0, "0 0"), ("abc", 25000, "50 50"),
                ("99", 25000, "50 50"), ("120001", 25000, "50 50")):
            env = {"VELA_REQUEST_TIMEOUT_MS": setting} if setting else None
            self.assertEqual(self.invoke("budget", str(self.db), str(requested), env=env), expected)
        page, took = self.elapsed_read("bob", 0, wait=25000, env={"VELA_REQUEST_TIMEOUT_MS": "1000"})
        self.assertEqual(page["events"], [])
        self.assertGreaterEqual(took, 0.5)
        self.assertLess(took, 2.5)


if __name__ == "__main__":
    unittest.main()
