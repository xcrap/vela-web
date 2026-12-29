"""Profile-based search on local model rows and trigger-maintained FTS5 indexes."""

import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile
import unittest

from build import HERE, SCRATCH, compile_app
from dbschema import Blueprint


SOURCE = r'''import orm
import ormLocalSearch
import ormSearchProfile
import testing

fn run(path: string, op: string, words: string) -> Result {
    public = ormSearchProfile.Profile("books", "id, title, summary", "title, summary", "", "title")
    scope = orm.where(orm.table(path, "books"), "tenant", "red")
    engine = "database"
    page = 1
    size = 100
    if op == "discard" || op == "unknown" { engine = op }
    if op == "one" || op == "two" || op == "past" { size = 1 }
    if op == "two" { page = 2 }
    if op == "past" { page = 4 }
    if op == "order" { scope = orm.orderBy(scope, "title", true) }
    if op == "private-order" { scope = orm.orderBy(scope, "private", true) }
    if op == "private" { public.searchable = "title, private" }
    if op == "no-id" { public.columns = "title, summary" }
    if op == "wildcard" { public.columns = "id, *" }
    if op == "missing" { public.searchable = "missing" }
    if op == "bad-scope" { scope = orm.where(scope, "deleted", "0") }
    if op == "paged" { scope = orm.page(scope, 2, 1) }
    if op == "zero" { page = 0 }
    if op == "none" { size = 0 }
    if op == "large" { size = 101 }
    if op == "far" { page = 10002 }
    if op == "plan" {
        query = ormLocalSearch.databaseQuery(scope, public, words, 1, 2)?
        return orm.pluck(query, "id")
    }
    if op == "prefix" || op == "prefix-order" {
        if op == "prefix-order" { scope = orm.orderBy(scope, "title", true) }
        return ormLocalSearch.prefix(scope, public, words, page, size)
    }
    if op == "prefix-plan" {
        query = ormLocalSearch.prefixQuery(scope, public, words, 2, 1)?
        return orm.pluck(query, "id")
    }
    if op == "rank" || op == "rank-one" || op == "rank-two" || op == "rank-order" ||
        op == "rank-private" || op == "rank-wrong" || op == "rank-large" || op == "rank-far" {
        field = "title"
        if op == "rank-one" || op == "rank-two" { size = 1 }
        if op == "rank-two" { page = 2 }
        if op == "rank-large" { size = 101 }
        if op == "rank-far" { page = 10002 }
        if op == "rank-order" { scope = orm.orderBy(scope, "title", false) }
        if op == "rank-private" { public.searchable = "summary" }
        if op == "rank-wrong" { field = "title DESC" }
        return ormLocalSearch.fullText(scope, public, field, words, page, size)
    }
    return ormLocalSearch.models(engine, scope, public, words, page, size)
}

fn main() {
    testing.preventStrayRequests()?
    rows = run(arg(1), arg(2), arg(3))?
    testing.assertCount("http", "POST", 0)?
    testing.assertCount("ai", "POST", 0)?
    print(rows)
}
'''


class LocalSearch(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        SCRATCH.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(prefix="search-local-", dir=SCRATCH)
        cls.addClassCleanup(tmp.cleanup)
        cls.home = Path(tmp.name)
        cls.program = cls.home / "client"
        for name in ("db", "orm", "ormVector", "ormsearch", "searchOutbox", "ormSearchProfile", "ormSearchQuery",
                     "ormLocalSearch", "ormSemantic", "strings", "support", "testing", "embeddings", "ai",
                     "aiProviders", "services", "httpClient"):
            shutil.copyfile(HERE / f"starter/{name}.vel", cls.home / f"{name}.vel")
        (cls.home / "main.vel").write_text(SOURCE)
        compile_app(cls.home, cls.program)
        cls.env = {"VELA_ENV": "testing", "VELA_SEARCH_PROVIDER": "unconfigured",
                   "HOME": tmp.name, "TMPDIR": tmp.name, "PATH": os.environ["PATH"]}

    def setUp(self):
        self.path = self.home / (self._testMethodName + ".sqlite")
        self.db = sqlite3.connect(self.path, isolation_level=None)
        self.addCleanup(self.db.close)
        self.db.executescript("""
            CREATE TABLE books (id INTEGER PRIMARY KEY, title TEXT, summary TEXT, tenant TEXT, private TEXT);
            INSERT INTO books VALUES
              (1, 'Red Island', NULL, 'red', 'hidden'),
              (2, 'Secret', 'Red Island', 'blue', 'hidden'),
              (3, 'Travel', 'The RED ISLAND!', 'red', 'hidden'),
              (4, 'Red', 'Island', 'red', 'Red Island'),
              (5, '100%_!', 'Apostrophe''s', 'red', 'hidden'),
              (6, '100xy!', 'Red Island', 'red', 'hidden');
        """)

    def call(self, operation="database", words="red island", *, ok=True):
        proc = subprocess.run([self.program, self.path, operation, words], cwd=self.home, env=self.env,
                              text=True, capture_output=True, timeout=30)
        if ok:
            self.assertEqual(proc.returncode, 0, proc.stderr)
            return json.loads(proc.stdout)
        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertEqual(proc.stdout, "")
        self.assertTrue(proc.stderr)

    def test_phrase_matches_either_public_column_within_tenant(self):
        self.assertEqual(self.call(), [
            {"id": 1, "title": "Red Island", "summary": None},
            {"id": 3, "title": "Travel", "summary": "The RED ISLAND!"},
            {"id": 6, "title": "100xy!", "summary": "Red Island"},
        ])
        self.assertEqual(self.call(words="hidden"), [])
        self.assertEqual(self.call("plan"), [1, 3])

    def test_search_terms_are_literal_bound_values(self):
        for words in ("%_!", "Apostrophe's"):
            with self.subTest(words=words):
                self.assertEqual([r["id"] for r in self.call(words=words)], [5])
        self.assertEqual(self.call(words="' OR 1 = 1 --"), [])

    def test_page_and_public_sort_follow_scoping(self):
        self.assertEqual([r["id"] for r in self.call("order")], [3, 1, 6])
        self.assertEqual(self.call("one") + self.call("two"), self.call()[:2])
        self.assertEqual(self.call("past"), [])

    def test_literal_prefix_keeps_tenant_across_all_fields(self):
        self.assertEqual([r["id"] for r in self.call("prefix", "RED is")], [1, 6])
        self.assertEqual([r["id"] for r in self.call("prefix-order", "red")], [1, 4, 6])
        self.assertEqual(self.call("prefix-plan", "Red"), [4])
        self.assertEqual([r["id"] for r in self.call("prefix", "100%_!")], [5])
        self.assertEqual(self.call("prefix", "island!"), [])

    def index_titles(self):
        self.db.executescript("""
            INSERT INTO books VALUES
              (7, 'Island island island', NULL, 'red', 'hidden'),
              (8, 'Island island island island island', NULL, 'blue', 'hidden'),
              (9, 'Red Island', NULL, 'red', 'hidden');
        """)
        plan = Blueprint("sqlite").build([{"alter": "books", "fulltext": ["title"]}])
        for statement in plan["up"]:
            self.db.execute(statement)

    def test_rank_before_paging_and_break_ties_by_id(self):
        self.index_titles()
        rows = self.call("rank", "Island")
        self.assertEqual([r["id"] for r in rows], [7, 1, 9])
        self.assertEqual(rows[0], {"id": 7, "title": "Island island island", "summary": None})
        self.assertEqual(self.call("rank-one", "Island") + self.call("rank-two", "Island"), rows[:2])
        self.assertEqual([r["id"] for r in self.call("rank", "island red")], [1, 9])
        self.db.execute("UPDATE books SET title='Forest' WHERE id=7")
        self.db.execute("DELETE FROM books WHERE id=1")
        self.assertEqual(self.call("rank", "Island"), [rows[2]])

    def test_rank_does_not_accept_fts_operators(self):
        self.index_titles()
        for words in ("red OR island", "isla*", 'red" OR "secret'):
            with self.subTest(words=words):
                self.assertEqual(self.call("rank", words), [])

    def test_rank_rejects_missing_index_field_order_and_bounds(self):
        self.call("rank", ok=False)
        self.index_titles()
        for op in ("rank-private", "rank-wrong", "rank-order", "rank-large", "rank-far"):
            with self.subTest(operation=op):
                self.call(op, ok=False)
        for words in (" ", "x" * 513):
            with self.subTest(size=len(words)):
                self.call("rank", words, ok=False)

    def test_reads_current_records_without_outbox_or_registration(self):
        self.db.execute("UPDATE books SET summary = 'Now visible' WHERE id = 4")
        self.assertEqual([r["id"] for r in self.call(words="Now visible")], [4])
        self.db.execute("DELETE FROM books WHERE id = 4")
        self.assertEqual(self.call(words="Now visible"), [])
        self.assertEqual(self.db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall(),
                         [("books",)])

    def test_discard_never_opens_database_and_unknown_engine_fails(self):
        self.path = self.home / "unused.sqlite"
        self.assertEqual(self.call("discard"), [])
        self.call("unknown", ok=False)
        self.assertFalse(self.path.exists())

    def test_rejects_bad_projection_scope_and_page(self):
        for op in ("private-order", "private", "no-id", "wildcard", "missing", "bad-scope",
                   "paged", "zero", "none", "large", "far"):
            with self.subTest(operation=op):
                self.call(op, ok=False)
        for words in ("", " \t ", "x" * 4097):
            with self.subTest(size=len(words)):
                self.call(words=words, ok=False)
