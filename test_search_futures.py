"""A separate model worker must commit its outbox together with the write."""

import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile
import unittest

from build import HERE, SCRATCH, compile_app


SOURCE = r'''import db
import orm
import ormAsync
import ormBatch
import ormsearch
import ormSearchProfile
import ormSemantic

fn run(path: string, action: string) -> Result {
    if action == "setup" { return ormsearch.install(path) }
    books = orm.table(path, "books")
    row = orm.where(books, "id", "1")
    profile = ormSearchProfile.Profile("books", "id, title, size", "title", "size", "size")
    vectors = ormSemantic.Index("books_v1", "body", "embedding", 2)
    if action == "scope" {
        ormSearchProfile.watchBoth(orm.where(books, "visible", "1"), profile, vectors)?
    } else {
        ormSearchProfile.watchBoth(books, profile, vectors)?
    }
    orm.observe(path, "books")?
    if action == "new" {
        ticket = ormAsync.insert(path, "books", "{\"title\":\"New\"}", 10000)?
        ormSearchProfile.forget(path, "books")?
        return db.await(ticket)
    }
    if action == "bulk" {
        ormSearchProfile.watchBulk(path, "books")?
        return db.await(ormAsync.increment(orm.where(books, "visible", "1"), "size", i64(1), 10000)?)
    }
    if action == "many" || action == "merge" || action == "undo" {
        ormSearchProfile.watchBulk(path, "books")?
        if action == "many" {
            return db.await(ormAsync.insertMany(path, "books", "[{\"title\":\"Next\"},{\"title\":\"Last\"}]", 10000)?)
        }
        rows = "[{\"id\":12,\"title\":\"First\",\"size\":7},{\"id\":13,\"title\":\"Latest\",\"size\":3}]"
        if action == "merge" { return db.await(ormAsync.upsert(path, "books", rows, "title", "size", 10000)?) }
        pending = ormBatch.upsert(ormBatch.start(path), "books", rows, "title", "size")?
        pending = ormBatch.insertMany(pending, "books", "[{\"title\":\"New\"},{\"title\":\"First\"}]")?
        result = db.await(ormAsync.transaction(pending, 10000)?)
        if result.ok { return failure("Expected duplicate title to fail") }
        return success("null")
    }
    if action == "related" {
        return db.await(ormAsync.createRelated(path, "books", "size", "{\"id\":4}", "{\"title\":\"Child\"}", 10000)?)
    }
    if action == "remove" { return db.await(ormAsync.delete(row, 10000)?) }
    if action == "scope" { return db.await(ormAsync.update(row, "{\"visible\":0}", 10000)?) }
    if action == "body" { return db.await(ormAsync.update(row, "{\"body\":\"Text\"}", 10000)?) }
    if action == "vector" { return db.await(ormAsync.update(row, "{\"embedding\":\"[1,0]\"}", 10000)?) }
    if action == "add" { return db.await(ormAsync.increment(row, "size", i64(1), 10000)?) }
    if action == "lookup" {
        return db.await(ormAsync.firstOrCreate(path, "books", "title", "First", "{}", 10000)?)
    }
    if action == "save" {
        return db.await(ormAsync.updateOrCreate(path, "books", "title", "First", "{\"size\":4}", 10000)?)
    }
    if action == "reject" || action == "cancel" {
        ticket = ormAsync.update(row, "{\"title\":\"Discard\"}", 10000)?
        if action == "cancel" { db.cancel(ticket)? }
        reply = db.await(ticket)
        if reply.ok { return failure("Unexpected success") }
        return success("null")
    }
    batch = ormBatch.update(ormBatch.start(path), row, "{\"title\":\"Published\"}")?
    batch = ormBatch.insert(batch, "books", "{\"title\":\"Second\"}")?
    if action == "conflict" {
        batch = ormBatch.insert(batch, "books", "{\"id\":1,\"title\":\"Conflict\"}")?
    }
    response = db.await(ormAsync.transaction(batch, 10000)?)
    if action == "conflict" {
        if response.ok { return failure("Expected rollback") }
        return success("null")
    }
    return response
}

fn main() {
    value = run(arg(1), arg(2))?
    if db.pending() != 0 { fail("Leaked ticket") }
    if arg(2) != "setup" { print("[" + value + "," + orm.events(arg(1))? + "]") }
}
'''


class SearchFutures(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        SCRATCH.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(prefix="search-futures-", dir=SCRATCH)
        cls.addClassCleanup(tmp.cleanup)
        cls.home = Path(tmp.name)
        cls.program = cls.home / "client"
        for name in ("db", "orm", "ormAsync", "ormBatch", "ormVector", "ormsearch", "searchOutbox",
                     "ormSearchProfile", "ormSearchQuery", "ormSemantic", "strings", "support", "embeddings",
                     "ai", "aiProviders", "services", "httpClient"):
            shutil.copyfile(HERE / f"starter/{name}.vel", cls.home / f"{name}.vel")
        (cls.home / "main.vel").write_text(SOURCE)
        compile_app(cls.home, cls.program)
        cls.env = {"VELA_ENV": "testing", "HOME": tmp.name, "TMPDIR": tmp.name, "PATH": os.environ["PATH"]}

    def setUp(self):
        self.path = self.home / (self._testMethodName + ".sqlite")
        self.call("setup")
        self.db = sqlite3.connect(self.path, isolation_level=None)
        self.addCleanup(self.db.close)
        self.db.executescript("""
            CREATE TABLE books (id INTEGER PRIMARY KEY, title TEXT UNIQUE, body TEXT, size INTEGER DEFAULT 0,
                                visible INTEGER DEFAULT 1, embedding TEXT);
            INSERT INTO books(title) VALUES('First');
        """)

    def call(self, operation):
        proc = subprocess.run([self.program, self.path, operation], cwd=self.home, env=self.env,
                              text=True, capture_output=True, timeout=30)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        if operation != "setup":
            return json.loads(proc.stdout)

    def pending(self):
        return [r[0] for r in self.db.execute("SELECT doc_id FROM _vx_search_outbox ORDER BY doc_id")]

    def test_insert_snapshots_profile_and_reserves_one_event(self):
        changes, events = self.call("new")
        self.assertEqual((changes, [e["event"] for e in events]), (1, ["created"]))
        self.assertEqual(self.pending(), ["2", "2"])
        self.assertEqual(self.call("related")[0], 1)
        self.assertEqual(self.pending(), ["2", "2", "3", "3"])

    def test_watched_bulk_future_carries_the_lock_policy(self):
        self.db.execute("INSERT INTO books(title,visible) VALUES('Second',1),('Private',0)")
        changes, events = self.call("bulk")
        self.assertEqual(changes, 2)
        self.assertEqual([e["affected"] for e in events], [2])
        self.assertEqual(self.pending(), ["1", "2"])
        self.assertEqual(self.db.execute("SELECT size FROM books ORDER BY id").fetchall(), [(1,), (1,), (0,)])

    def test_changes_only_stage_the_affected_destinations(self):
        self.call("vector")
        self.assertEqual(self.pending(), [])
        self.call("add")
        self.assertEqual(self.pending(), ["1"])
        self.call("body")
        self.assertEqual(self.pending(), ["1", "1"])
        self.assertEqual(self.db.execute("SELECT count(DISTINCT scope_key) FROM _vx_search_outbox").fetchone(), (2,))

    def test_visibility_change_and_delete(self):
        for op in ("scope", "remove"):
            self.db.execute("DELETE FROM _vx_search_outbox")
            self.assertEqual(self.call(op)[0], 1)
            self.assertEqual(self.pending(), ["1", "1"])

    def test_unique_lookup_only_indexes_writes(self):
        self.assertEqual(self.call("lookup")[0]["id"], 1)
        self.assertEqual(self.pending(), [])
        self.assertEqual(self.call("save")[0]["size"], 4)
        self.assertEqual(self.pending(), ["1"])

    def test_batch_commit_and_rollback_include_outbox_and_observers(self):
        self.assertEqual(self.call("conflict"), [None, []])
        self.assertEqual(self.pending(), [])
        self.assertEqual(self.db.execute("SELECT title FROM books").fetchall(), [("First",)])
        changes, events = self.call("batch")
        self.assertEqual(changes, [1, 1])
        self.assertEqual([e["event"] for e in events], ["updated", "created"])
        self.assertEqual(self.pending(), ["1", "2", "2"])

    def test_rejected_outbox_and_cancelled_lock_wait_never_publish_events(self):
        self.db.execute("BEGIN IMMEDIATE")
        try:
            self.assertEqual(self.call("cancel"), [None, []])
        finally:
            self.db.rollback()
        self.db.execute("""CREATE TRIGGER reject BEFORE INSERT ON _vx_search_outbox
                         BEGIN SELECT RAISE(ABORT,'no room'); END""")
        self.assertEqual(self.call("reject"), [None, []])
        self.assertEqual(self.pending(), [])
        self.assertEqual(self.db.execute("SELECT title FROM books").fetchall(), [("First",)])

    def test_insert_many_and_upsert_use_stored_keys_in_the_worker(self):
        changes, events = self.call("many")
        self.assertEqual((changes, [e["event"] for e in events]), (2, ["created"]))
        self.assertEqual(self.pending(), ["2", "2", "3", "3"])
        changes, events = self.call("merge")
        self.assertEqual((changes, [e["event"] for e in events]), (2, ["upserted"]))
        self.assertEqual(self.pending(), ["1", "1", "13", "13", "2", "2", "3", "3"])
        self.assertEqual(self.db.execute("SELECT size FROM books WHERE id=1").fetchone(), (7,))

    def test_batch_conflict_rolls_back_upsert_and_all_staged_ids(self):
        self.assertEqual(self.call("undo"), [None, []])
        self.assertEqual(self.pending(), [])
        self.assertEqual(self.db.execute("SELECT id, title, size FROM books").fetchall(), [(1, "First", 0)])
