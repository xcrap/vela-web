"""Joined search capture must follow target membership and mapped columns."""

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
import json
import orm
import ormAsync
import ormsearch
import ormSearchProfile
import ormSemantic

fn run(database: string, action: string) -> Result {
    if action == "setup" { return ormsearch.install(database) }
    books = orm.table(database, "books")
    selected = orm.where(books, "tenant", "red")
    edits = orm.where(orm.table(database, "edits"), "state", "ready")
    match = orm.andOn(orm.on("tenant", "=", "tenant"), orm.on("sku", "=", "sku"))
    words = ormSearchProfile.Profile("books", "id, title, size", "title", "", "")
    vectors = ormSemantic.Index("books_v1", "body", "embedding", 2)
    visible = books
    if action == "hide" || action == "vector" { visible = orm.where(books, "visible", "1") }
    ormSearchProfile.watchBoth(visible, words, vectors)?
    if action != "ordinary" { ormSearchProfile.watchBulk(database, "books")? }
    orm.observe(database, "books")?
    if action == "async" {
        ticket = ormAsync.updateFromLatest(selected, edits, match, "caption AS title, caption AS body", 10000)?
        ormSearchProfile.forget(database, "books")?
        return db.await(ticket)
    }
    if action == "sum" { return orm.updateFromSum(selected, edits, match, "size", "+", "amount") }
    if action == "latest" { return orm.updateFromLatest(selected, edits, match, "caption AS body") }
    if action == "unmarked" || action == "hide" {
        return orm.updateFrom(selected, edits, match, "flag AS visible")
    }
    if action == "vector" { return orm.updateFrom(selected, edits, match, "data AS embedding") }
    if action == "rollback" {
        orm.begin(database)?
        orm.updateFromLatest(selected, edits, match, "caption AS title")?
        return orm.rollback(database)
    }
    if action == "same" {
        match = orm.andOn(orm.on("tenant", "=", "tenant"), orm.onNullSafe("sku", "sku"))
    }
    if action == "empty" { selected = orm.where(selected, "sku", "missing") }
    if action == "alias" { selected = orm.where(selected, "id", "01") }
    if action == "identity" { return orm.updateFrom(selected, edits, match, "amount AS id") }
    return orm.updateFrom(selected, edits, match, "caption AS title")
}

fn main() {
    reply = run(arg(1), arg(2))
    if arg(2) == "setup" {
        if !reply.ok { fail(reply.error) }
        return
    }
    if reply.ok { print(reply.value) }
    else { print(json.quote(reply.error)) }
    if db.pending() != 0 { fail("Leaked ticket") }
    print(orm.events(arg(1))?)
}
'''


class JoinedSearch(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        SCRATCH.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(prefix="search-joined-", dir=SCRATCH)
        cls.addClassCleanup(tmp.cleanup)
        cls.base = Path(tmp.name)
        cls.exe = cls.base / "client"
        for name in ("db", "orm", "ormAsync", "ormBatch", "ormVector", "ormsearch", "searchOutbox",
                     "ormSearchProfile", "ormSearchQuery", "ormSemantic", "strings", "support", "embeddings",
                     "ai", "aiProviders", "services", "httpClient"):
            shutil.copyfile(HERE / f"starter/{name}.vel", cls.base / f"{name}.vel")
        (cls.base / "main.vel").write_text(SOURCE)
        compile_app(cls.base, cls.exe)
        cls.env = {"HOME": tmp.name, "TMPDIR": tmp.name, "PATH": os.environ["PATH"], "VELA_ENV": "testing"}

    def setUp(self):
        self.path = self.base / (self._testMethodName + ".sqlite")
        self.call("setup")
        self.db = sqlite3.connect(self.path, isolation_level=None)
        self.addCleanup(self.db.close)
        self.db.executescript("""
            CREATE TABLE books (id INTEGER PRIMARY KEY, tenant TEXT DEFAULT 'red', sku TEXT, title TEXT,
                body TEXT, size INTEGER DEFAULT 0, visible INTEGER DEFAULT 1, embedding TEXT);
            INSERT INTO books(id,tenant,sku) VALUES
                (1,'red','A'),(2,'red','B'),(3,'red','C'),(4,'blue','A'),(5,'red',NULL);
            CREATE TABLE edits (id INTEGER PRIMARY KEY, tenant TEXT, sku TEXT, state TEXT,
                caption TEXT, amount INTEGER, flag INTEGER DEFAULT 0, data TEXT DEFAULT '[0,1]');
            INSERT INTO edits(id,tenant,sku,state,caption,amount) VALUES
                (1,'blue','A','ready','Excluded',300),
                (2,'red','A','ready','First',10),(3,'red','A','ready','Last',2),
                (4,'red','A','pending','Hidden',400),(5,'red','B','ready','One',NULL),
                (6,'red','C','pending','Closed',800),(7,'red',NULL,'ready','Null',1);
        """)

    def call(self, operation):
        proc = subprocess.run([self.exe, self.path, operation], cwd=self.base, env=self.env,
                              capture_output=True, text=True, timeout=30)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        if operation != "setup":
            result, events = map(json.loads, proc.stdout.splitlines())
            return result, [(e["operation"], e["affected"]) for e in events]

    def ids(self):
        return [r[0] for r in self.db.execute("SELECT doc_id FROM _vx_search_outbox ORDER BY doc_id")]

    def test_scopes_and_duplicate_source_rows(self):
        self.assertEqual(self.call("first"), (2, [("updateFrom", 2)]))
        self.assertEqual(self.ids(), ["1", "2"])
        self.assertEqual(self.call("latest"), (2, [("updateFromLatest", 2)]))
        self.assertEqual(self.ids(), ["1", "1", "2", "2"])
        self.assertEqual(self.db.execute("SELECT title, body FROM books ORDER BY id").fetchall(),
                         [("First", "Last"), ("One", "One"), (None, None), (None, None), (None, None)])

    def test_sum_skips_null_only_sources(self):
        self.assertEqual(self.call("sum"), (1, [("updateFromSum", 1)]))
        self.assertEqual(self.ids(), ["1"])
        self.assertEqual(self.db.execute("SELECT id, size FROM books WHERE size != 0").fetchall(), [(1, 12)])

    def test_mapped_columns_and_scoped_refresh(self):
        self.assertEqual(self.call("unmarked")[0], 2)
        self.db.execute("UPDATE books SET visible=1")
        self.assertEqual(self.call("vector")[0], 2)
        self.assertEqual(self.ids(), [])
        self.assertEqual(self.call("hide")[0], 2)
        self.assertEqual(self.ids(), ["1", "1", "2", "2"])
        self.assertEqual(self.db.execute("SELECT id FROM books WHERE visible=0 ORDER BY id").fetchall(), [(1,), (2,)])

    def test_empty_and_null_safe_matches(self):
        self.assertEqual(self.call("empty"), (0, []))
        self.assertEqual(self.ids(), [])
        self.assertEqual(self.call("same")[0], 3)
        self.assertEqual(self.ids(), ["1", "2", "5"])

    def test_unwatched_join_keeps_existing_behavior(self):
        self.assertEqual(self.call("ordinary")[0], 2)
        self.assertEqual(self.ids(), [])

    def test_failure_and_outer_rollback_restore_rows_and_events(self):
        self.assertEqual(self.call("rollback"), (0, []))
        self.db.execute("""CREATE TRIGGER reject BEFORE INSERT ON _vx_search_outbox WHEN NEW.doc_id='2'
                         BEGIN SELECT RAISE(ABORT,'no room'); END""")
        reason, events = self.call("first")
        self.assertIsInstance(reason, str)
        self.assertEqual(events, [])
        self.assertEqual(self.ids(), [])
        self.assertEqual(self.db.execute("SELECT count(title), count(body) FROM books").fetchone(), (0, 0))

    def test_identity_change_and_noncanonical_match_abort(self):
        self.db.execute("""CREATE TRIGGER rename AFTER UPDATE ON books WHEN OLD.id=2
                         BEGIN UPDATE books SET id=9 WHERE id=2; END""")
        for operation, message in (("identity", "identity"), ("alias", "canonical"), ("first", "identity set")):
            reason, events = self.call(operation)
            self.assertIn(message, reason)
            self.assertEqual(events, [])
        self.assertEqual(self.ids(), [])
        self.assertEqual(self.db.execute("SELECT max(id), count(title) FROM books").fetchone(), (5, 0))

    def test_bound_counts_targets_with_matches_only(self):
        self.db.executemany("INSERT INTO books(sku) VALUES('A')", [()] * 99)
        reason, events = self.call("first")
        self.assertIn("100", reason)
        self.assertEqual(events, [])
        self.assertEqual(self.ids(), [])
        self.db.execute("DELETE FROM books WHERE id = 104")
        self.assertEqual(self.call("first"), (100, [("updateFrom", 100)]))
        self.assertEqual(set(self.ids()), {str(i) for i in range(1, 104) if i not in (3, 4, 5)})

    def test_async_latest_snapshots_target_profile(self):
        self.assertEqual(self.call("async"), (2, [("updateFromLatest", 2)]))
        self.assertEqual(self.ids(), ["1", "1", "2", "2"])
        self.assertEqual(self.db.execute("SELECT title, body FROM books WHERE id=1").fetchone(), ("Last", "Last"))
