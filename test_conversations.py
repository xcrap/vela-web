"""Compiled tenant and user scoped conversation memory over real SQLite and fake AI replies."""

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from build import HERE, SCRATCH, compile_app

PROGRAM = r'''import ai
import conversations
import scan
import testing

fn number(value: string) -> u64 {
    n = scan.integer(value, 0)
    return u64(n.value)
}

fn main() {
    testing.preventStrayRequests()?
    op = arg(1)
    db = arg(2)
    if op == "install" {
        conversations.install(db)?
        print("ok")
    }
    if op == "create" { print(conversations.create(db, arg(3), arg(4), arg(5))?) }
    if op == "list" { print(conversations.list(db, arg(3), arg(4), number(arg(5)))?) }
    if op == "read" { print(conversations.read(db, arg(3), arg(4), arg(5))?) }
    if op == "rename" {
        conversations.rename(db, arg(3), arg(4), arg(5), arg(6))?
        print("ok")
    }
    if op == "delete" {
        conversations.delete(db, arg(3), arg(4), arg(5))?
        print("ok")
    }
    if op == "append" {
        version = conversations.append(db, arg(3), arg(4), arg(5), number(arg(6)), arg(7), arg(8))?
        print(text(version))
    }
    if op == "messages" {
        pending = conversations.prepare(db, arg(3), arg(4), arg(5), arg(6))?
        print(text(pending.version))
        print(pending.messages)
    }
    if op == "chat" {
        testing.serviceReply("ai", "POST", "/chat/completions", 200, arg(8))?
        result = conversations.chat(db, arg(3), arg(4), arg(5), number(arg(6)), "demo", arg(7))
        testing.assertCount("ai", "POST", number(arg(9)))?
        if !result.ok { fail(result.error) }
        print(result.value)
    }
    if op == "race" {
        testing.answer("late reply")?
        pending = conversations.prepare(db, arg(3), arg(4), arg(5), "first")?
        conversations.append(db, arg(3), arg(4), arg(5), pending.version, "other", "winner")?
        reply = ai.chat("demo", pending.messages, "")?
        conversations.append(db, arg(3), arg(4), arg(5), pending.version, "first", reply)?
        print("stored")
    }
}
'''


def body(content="Hello", finish="stop"):
    return json.dumps({"choices": [{"finish_reason": finish,
                                    "message": {"role": "assistant", "content": content}}]})


class Conversations(unittest.TestCase):
    def invoke(self, *args, error=None):
        """An empty error string accepts any failure message."""
        p = subprocess.run([str(self.program), *args], cwd=self.root, capture_output=True, timeout=15, text=True)
        self.assertEqual(p.returncode == 0, error is None, p.stderr[:500])
        if error:
            self.assertIn(error, p.stderr)
        return p.stdout.removesuffix("\n")

    @classmethod
    def setUpClass(cls):
        SCRATCH.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(prefix="conversations-", dir=SCRATCH)
        cls.addClassCleanup(tmp.cleanup)
        cls.root = Path(tmp.name)
        cls.program = cls.root / "compiled"
        for name in ("conversations", "ai", "aiProviders", "httpClient", "testing"):
            shutil.copyfile(HERE / f"starter/{name}.vel", cls.root / f"{name}.vel")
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

    def run_op(self, op, *args, error=None):
        return self.invoke(op, str(self.db), *map(str, args), error=error)

    def read(self, tenant, user, cid, error=None):
        out = self.run_op("read", tenant, user, cid, error=error)
        return None if error else json.loads(out)

    def rows(self, sql, *args):
        con = sqlite3.connect(self.db)
        try:
            return con.execute(sql, args).fetchall()
        finally:
            con.close()

    def test_install_is_explicit_and_idempotent(self):
        other = self.root / "bare.sqlite3"
        sqlite3.connect(other).close()
        self.invoke("create", str(other), "acme", "ana", "Trip", error="no such table")
        self.assertEqual(self.run_op("install"), "ok")
        tables = {r[0] for r in self.rows("SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertTrue({"_vx_conversations", "_vx_conversation_turns"} <= tables)

    def test_create_list_rename_read_delete(self):
        a = self.run_op("create", "acme", "ana", "Trip to Pico")
        b = self.run_op("create", "acme", "ana", "São Jorge")
        for cid in (a, b):
            self.assertRegex(cid, r"^[0-9a-f]{32}$")
        self.assertNotEqual(a, b)
        listed = json.loads(self.run_op("list", "acme", "ana", 10))
        self.assertEqual([r["id"] for r in listed], [b, a])
        self.assertEqual(listed[0]["title"], "São Jorge")
        self.assertEqual((listed[0]["version"], listed[0]["turns"]), (0, 0))
        self.assertEqual(len(json.loads(self.run_op("list", "acme", "ana", 1))), 1)
        self.assertEqual(self.run_op("rename", "acme", "ana", a, "Flores"), "ok")
        self.assertEqual(self.read("acme", "ana", a),
                         {"id": a, "title": "Flores", "version": 0, "turns": []})
        self.assertEqual(self.run_op("append", "acme", "ana", a, 0, "Hi", "Hello"), "1")
        self.assertEqual(self.run_op("delete", "acme", "ana", a), "ok")
        self.read("acme", "ana", a, error="unknown conversation")
        self.run_op("delete", "acme", "ana", a, error="unknown conversation")
        self.run_op("append", "acme", "ana", a, 1, "Hi", "Hello", error="unknown conversation")
        self.assertEqual(self.rows("SELECT count(*) FROM _vx_conversation_turns"), [(0,)])
        self.assertEqual([r["id"] for r in json.loads(self.run_op("list", "acme", "ana", 10))], [b])

    def test_tenant_and_user_isolation(self):
        cid = self.run_op("create", "acme", "ana", "Private")
        self.run_op("append", "acme", "ana", cid, 0, "secret question", "secret answer")
        for tenant, user in (("other", "ana"), ("acme", "bob"), ("acme", "Ana")):
            self.read(tenant, user, cid, error="unknown conversation")
            self.run_op("messages", tenant, user, cid, "x", error="unknown conversation")
            self.run_op("append", tenant, user, cid, 1, "x", "y", error="unknown conversation")
            self.run_op("rename", tenant, user, cid, "Stolen", error="unknown conversation")
            self.run_op("delete", tenant, user, cid, error="unknown conversation")
            self.run_op("chat", tenant, user, cid, 1, "x", body(), 0, error="unknown conversation")
            self.assertEqual(self.run_op("list", tenant, user, 10), "[]")
        # Quoted owner parts cannot be shifted between tenant and user.
        left = self.run_op("create", "a", 'b","c', "Left")
        self.run_op("create", 'a","b', "c", "Right")
        self.read('a","b', "c", left, error="unknown conversation")
        self.assertEqual([r["title"] for r in json.loads(self.run_op("list", "a", 'b","c', 10))], ["Left"])
        kept = self.read("acme", "ana", cid)
        self.assertEqual((kept["title"], kept["version"], len(kept["turns"])), ("Private", 1, 2))

    def test_invalid_inputs(self):
        cid = self.run_op("create", "acme", "ana", "Valid")
        for tenant, user in (("", "ana"), ("acme", ""), ("a" * 129, "ana"), ("ac\nme", "ana"), ("acme", "a\x7f")):
            self.run_op("create", tenant, user, "Title", error="invalid conversation owner")
            self.run_op("list", tenant, user, 5, error="invalid conversation owner")
            self.run_op("read", tenant, user, cid, error="invalid conversation owner")
        for bad in ("", "../" + cid[3:], cid.upper(), cid[:31], cid + "0", "g" * 32):
            self.run_op("read", "acme", "ana", bad, error="invalid conversation id")
            self.run_op("delete", "acme", "ana", bad, error="invalid conversation id")
        for title in ("", "x" * 201, "bad\ttitle"):
            self.run_op("create", "acme", "ana", title, error="invalid conversation title")
            self.run_op("rename", "acme", "ana", cid, title, error="invalid conversation title")
        for limit in (0, 101):
            self.run_op("list", "acme", "ana", limit, error="invalid conversation limit")
        big = "x" * 65537
        for prompt, reply in (("", "ok"), ("hi", ""), (big, "ok"), ("hi", big)):
            self.run_op("append", "acme", "ana", cid, 0, prompt, reply, error="invalid conversation turn")
        self.run_op("chat", "acme", "ana", cid, 0, "", body(), 0, error="invalid conversation turn")
        self.assertEqual(self.read("acme", "ana", cid)["version"], 0)
        self.assertEqual(self.rows("SELECT count(*) FROM _vx_conversation_turns"), [(0,)])

    def test_chat_stores_pair_after_complete_reply(self):
        cid = self.run_op("create", "acme", "ana", "Islands")
        self.assertEqual(self.run_op("chat", "acme", "ana", cid, 0, "Name an island", body("Pico"), 1), "Pico")
        out = self.run_op("messages", "acme", "ana", cid, "Its height?").split("\n", 1)
        self.assertEqual(out[0], "1")
        self.assertEqual(json.loads(out[1]), [
            {"role": "user", "content": "Name an island"}, {"role": "assistant", "content": "Pico"},
            {"role": "user", "content": "Its height?"}])
        self.assertEqual(self.run_op("chat", "acme", "ana", cid, 1, "Its height?", body("2351 m"), 1), "2351 m")
        turns = self.read("acme", "ana", cid)
        self.assertEqual(turns["version"], 2)
        self.assertEqual([t["content"] for t in turns["turns"]], ["Name an island", "Pico", "Its height?", "2351 m"])
        self.assertEqual([t["role"] for t in turns["turns"]], ["user", "assistant"] * 2)

    def test_incomplete_or_invalid_replies_store_nothing(self):
        cid = self.run_op("create", "acme", "ana", "Guarded")
        self.run_op("chat", "acme", "ana", cid, 0, "q", body("partial", "length"), 1,
                    error="incomplete chat response")
        self.run_op("chat", "acme", "ana", cid, 0, "q", body(""), 1, error="invalid chat reply")
        self.run_op("chat", "acme", "ana", cid, 0, "q", body(None), 1, error="")
        self.run_op("chat", "acme", "ana", cid, 0, "q", '{"choices":[]}', 1, error="")
        self.run_op("chat", "acme", "ana", cid, 0, "q", body("x" * 65537), 1, error="invalid chat reply")
        self.assertEqual(self.read("acme", "ana", cid), {"id": cid, "title": "Guarded", "version": 0, "turns": []})

    def test_snapshot_matches_the_version_during_appends(self):
        cid = self.run_op("create", "acme", "ana", "Snapshot")
        def writer():
            for i in range(10):
                self.assertEqual(self.run_op("append", "acme", "ana", cid, i, f"q{i}", f"a{i}"), str(i + 1))
        with ThreadPoolExecutor(1) as pool:
            writes = pool.submit(writer)
            for _ in range(12):
                state = self.read("acme", "ana", cid)
                self.assertEqual(len(state["turns"]), 2 * state["version"])
            writes.result()
        self.assertEqual(self.read("acme", "ana", cid)["version"], 10)

    def test_stale_reply_and_write_guards(self):
        cid = self.run_op("create", "acme", "ana", "Busy")
        self.assertEqual(self.run_op("append", "acme", "ana", cid, 0, "one", "first"), "1")
        self.run_op("append", "acme", "ana", cid, 0, "two", "lost", error="conversation changed")
        self.run_op("append", "acme", "ana", cid, 5, "two", "lost", error="conversation changed")
        # A stale caller is refused before any model request is made.
        self.run_op("chat", "acme", "ana", cid, 0, "two", body("late"), 0, error="conversation changed")
        # A write that lands while the reply is in flight wins; the late reply is dropped.
        self.run_op("race", "acme", "ana", cid, error="conversation changed")
        state = self.read("acme", "ana", cid)
        self.assertEqual(state["version"], 2)
        self.assertEqual([t["content"] for t in state["turns"]], ["one", "first", "other", "winner"])

    def test_turns_are_bounded_and_ordered(self):
        cid = self.run_op("create", "acme", "ana", "Long")
        (scope,) = self.rows("SELECT scope FROM _vx_conversations WHERE id=?", cid)[0]
        con = sqlite3.connect(self.db)
        with con:
            con.executemany("INSERT INTO _vx_conversation_turns VALUES (?,?,?,?)",
                            [(scope, i, ("user", "assistant")[i % 2], f"turn {i}") for i in range(198)])
            con.execute("UPDATE _vx_conversations SET positions=198, version=99 WHERE scope=?", (scope,))
        con.close()
        self.assertEqual(self.run_op("append", "acme", "ana", cid, 99, "newest", "reply"), "100")
        turns = self.read("acme", "ana", cid)["turns"]
        self.assertEqual(len(turns), 100)
        self.assertEqual([t["content"] for t in turns[:2]], ["turn 100", "turn 101"])
        self.assertEqual([t["content"] for t in turns[-2:]], ["newest", "reply"])
        self.assertEqual(json.loads(self.run_op("list", "acme", "ana", 1))[0]["turns"], 100)
        self.assertEqual(self.rows("SELECT min(position), max(position) FROM _vx_conversation_turns"), [(100, 199)])


if __name__ == "__main__":
    unittest.main()
