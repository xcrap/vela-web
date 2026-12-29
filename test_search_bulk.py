"""Transactional search capture for bounded, scoped bulk mutations."""

import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile
import unittest

from build import HERE, SCRATCH, compile_app


SOURCE = r'''import json
import orm
import ormsearch
import ormSearchProfile
import ormSemantic

fn run(database: string, op: string) -> Result {
    books = orm.table(database, "books")
    selected = orm.where(books, "tenant", "red")
    keywords = ormSearchProfile.Profile("books", "id, title, size", "title", "", "")
    semantic = ormSemantic.Index("books_v1", "title, body", "embedding", 2)
    if op == "unregistered" { return orm.delete(selected) }
    if op == "missing" { return ormSearchProfile.watchBulk(database, "books") }
    visible = books
    if op == "unpublish" { visible = orm.where(books, "visible", "1") }
    ormSearchProfile.watchBoth(visible, keywords, semantic)?
    if op == "late" {
        orm.begin(database)?
        attempt = ormSearchProfile.watchBulk(database, "books")
        orm.rollback(database)?
        return attempt
    }
    ormSearchProfile.watchBulk(database, "books")?
    ormSearchProfile.watchBulk(database, "books")?
    ormSearchProfile.watchBoth(visible, keywords, semantic)?
    if op == "insertMany" { return orm.insertMany(database, "books", arg(3)) }
    if op == "related" {
        return orm.createRelated(database, "books", "size", "{\"id\":12}", arg(3))
    }
    if op == "merge" { return orm.upsert(database, "books", arg(3), "tenant,title", "size") }
    if op == "rekey" { return orm.upsert(database, "books", arg(3), "tenant,title", "id") }
    if op == "upsert" { return orm.upsert(database, "books", arg(3), "id", "title") }
    if op == "discard" {
        orm.begin(database)?
        orm.insertMany(database, "books", arg(3))?
        orm.upsert(database, "books", arg(3), "id", "title")?
        return orm.rollback(database)
    }
    if op == "forget" {
        ormSearchProfile.forget(database, "books")?
        ormSearchProfile.watchBoth(visible, keywords, semantic)?
        return orm.delete(selected)
    }
    if op == "unpublish" { return orm.update(orm.where(selected, "visible", "1"), "{\"visible\":0}") }
    if op == "delete" { return orm.delete(selected) }
    if op == "increment" { return orm.increment(selected, "size", i64(3)) }
    if op == "body" { return orm.update(selected, "{\"body\":\"Revised\"}") }
    if op == "unmarked" { return orm.update(selected, "{\"visible\":0}") }
    if op == "rename" { return orm.update(selected, "{\"id\":12}") }
    if op == "alias" { return orm.delete(orm.where(selected, "id", "01")) }
    if op == "wide" { return orm.delete(orm.whereIn(selected, "id", arg(3))) }
    if op == "empty" { return orm.delete(orm.where(selected, "tenant", "blue")) }
    if op == "all" { return orm.delete(books) }
    if op == "ordered" { return orm.delete(orm.orderBy(selected, "id", false)) }
    if op == "paged" { return orm.delete(orm.page(selected, 1, 1)) }
    if op == "rollback" || op == "nested" {
        orm.begin(database)?
        orm.increment(selected, "size", i64(3))?
        orm.begin(database)?
        orm.delete(selected)?
        if op == "rollback" {
            orm.commit(database)?
            return orm.rollback(database)
        }
        orm.rollback(database)?
        return orm.commit(database)
    }
    if op == "recover" {
        orm.begin(database)?
        attempt = orm.update(selected, "{\"title\":\"Entire set\"}")
        if attempt.ok { return failure("Expected the nested write to fail") }
        orm.increment(orm.where(selected, "id", "1"), "size", i64(2))?
        return orm.commit(database)
    }
    return orm.update(selected, "{\"title\":\"Revised\"}")
}

fn main() {
    database = arg(1)
    ormsearch.install(database)?
    orm.observe(database, "books")?
    result = run(database, arg(2))
    if result.ok { print(result.value) }
    else { print(json.quote(result.error)) }
    print(orm.events(database)?)
}
'''


class BulkSearch(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        SCRATCH.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(prefix="search-bulk-", dir=SCRATCH)
        cls.addClassCleanup(tmp.cleanup)
        cls.base = Path(tmp.name)
        cls.exe = cls.base / "client"
        for module in ("db", "orm", "ormVector", "ormsearch", "searchOutbox", "ormSearchProfile", "ormSearchQuery",
                       "ormSemantic", "strings", "support", "embeddings", "ai", "aiProviders", "services", "httpClient"):
            shutil.copyfile(HERE / f"starter/{module}.vel", cls.base / f"{module}.vel")
        (cls.base / "main.vel").write_text(SOURCE)
        compile_app(cls.base, cls.exe)
        cls.env = {"HOME": tmp.name, "TMPDIR": tmp.name, "PATH": os.environ["PATH"], "VELA_ENV": "testing"}

    def setUp(self):
        self.path = self.base / (self._testMethodName + ".sqlite")
        self.db = sqlite3.connect(self.path, isolation_level=None)
        self.addCleanup(self.db.close)
        self.db.executescript("""
            CREATE TABLE books (id INTEGER PRIMARY KEY, title TEXT, tenant TEXT DEFAULT 'red',
                visible INTEGER DEFAULT 1, size INTEGER DEFAULT 0, body TEXT, embedding TEXT, private BLOB);
            INSERT INTO books (id, title, private) VALUES (1, 'One', x'FF'), (2, 'Two', x'80');
            INSERT INTO books (id, title, tenant) VALUES (3, 'Other', 'blue');
        """)

    def invoke(self, op, args=None):
        result = subprocess.run([self.exe, self.path, op, json.dumps(args)], env=self.env, cwd=self.base,
                                timeout=30, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        value, events = map(json.loads, result.stdout.splitlines())
        return value, [(e["operation"], e["affected"], e["id"]) for e in events]

    def error(self, op, args=None):
        reason, events = self.invoke(op, args)
        self.assertIsInstance(reason, str, op)
        self.assertTrue(reason)
        self.assertEqual(events, [])
        return reason

    def queued(self):
        return self.db.execute("SELECT doc_id, count(*) FROM _vx_search_outbox GROUP BY doc_id ORDER BY doc_id").fetchall()

    def books(self):
        return self.db.execute("SELECT id, title, size FROM books ORDER BY id").fetchall()

    def test_scoped_updates_coalesce_and_preserve_bulk_events(self):
        for _ in range(2):
            self.assertEqual(self.invoke("update"), (2, [("update", 2, None)]))
            self.assertEqual(self.queued(), [("1", 2), ("2", 2)])
        self.assertEqual(self.books(), [(1, "Revised", 0), (2, "Revised", 0), (3, "Other", 0)])

    def test_deletes_capture_ids_before_removing_rows(self):
        self.assertEqual(self.invoke("delete"), (2, [("delete", 2, None)]))
        self.assertEqual(self.books(), [(3, "Other", 0)])
        self.assertEqual(self.invoke("delete"), (0, []))
        self.assertEqual(self.queued(), [("1", 2), ("2", 2)])

    def test_field_selection_applies_to_each_destination(self):
        self.assertEqual(self.invoke("unmarked")[0], 2)
        self.assertEqual(self.queued(), [])
        self.assertEqual(self.invoke("increment"), (2, [("increment", 2, None)]))
        self.assertEqual(self.queued(), [("1", 1), ("2", 1)])
        self.assertEqual(self.books(), [(1, "One", 3), (2, "Two", 3), (3, "Other", 0)])
        self.assertEqual(self.invoke("body")[0], 2)
        self.assertEqual(self.queued(), [("1", 2), ("2", 2)])

    def test_visibility_filter_may_change_during_update(self):
        self.assertEqual(self.invoke("unpublish")[0], 2)
        self.assertEqual(self.queued(), [("1", 2), ("2", 2)])
        self.assertEqual(self.db.execute("SELECT id FROM books WHERE visible = 1").fetchall(), [(3,)])

    def test_nested_commit_and_rollback_restore_events_and_keys(self):
        before = self.books()
        self.assertEqual(self.invoke("rollback"), (0, []))
        self.assertEqual(self.books(), before)
        self.assertEqual(self.queued(), [])
        self.assertEqual(self.invoke("nested"), (0, [("increment", 2, None)]))
        self.assertEqual(self.queued(), [("1", 1), ("2", 1)])
        self.assertEqual(self.books(), [(1, "One", 3), (2, "Two", 3), (3, "Other", 0)])

    def test_oversized_set_and_binding_budget_fail_without_truncating(self):
        self.db.executemany("INSERT INTO books(title) VALUES (?)", [(str(i),) for i in range(99)])
        before = self.books()
        for op in ("update", "delete", "increment"):
            self.assertIn("100", self.error(op))
        self.error("wide", list(range(1, 90)))
        self.assertEqual(self.books(), before)
        self.assertEqual(self.queued(), [])
        self.db.execute("DELETE FROM books WHERE id = 102")
        self.assertEqual(self.invoke("update"), (100, [("update", 100, None)]))
        self.assertEqual(dict(self.queued()), {str(i): 2 for i in range(1, 102) if i != 3})

    def test_invalid_queries_and_registration_order(self):
        before = self.books()
        for op in ("missing", "late", "all", "ordered", "paged", "rename", "alias"):
            self.error(op)
        self.assertEqual(self.invoke("empty"), (0, []))
        self.assertEqual(self.books(), before)
        self.assertEqual(self.queued(), [])
        self.assertEqual(self.invoke("forget")[0], 2)
        self.assertEqual(self.queued(), [])

    def test_unregistered_writes_keep_their_previous_behavior(self):
        self.db.executemany("INSERT INTO books(title) VALUES (?)", [(str(i),) for i in range(99)])
        self.assertEqual(self.invoke("unregistered"), (101, [("delete", 101, None)]))
        self.assertEqual(self.queued(), [])

    def test_partial_outbox_failure_rolls_back_the_savepoint_only(self):
        self.assertEqual(self.invoke("empty"), (0, []))
        self.db.execute("""CREATE TRIGGER skip BEFORE INSERT ON _vx_search_outbox
                         WHEN NEW.doc_id='2' AND (SELECT count(*) FROM _vx_search_outbox) = 3
                         BEGIN SELECT RAISE(IGNORE); END""")
        self.assertEqual(self.invoke("recover"), (0, [("increment", 1, "1")]))
        self.assertEqual(self.books(), [(1, "One", 2), (2, "Two", 0), (3, "Other", 0)])
        self.assertEqual(self.queued(), [("1", 1)])

    def test_trigger_skips_and_renames_roll_back_entire_set(self):
        before = self.books()
        self.db.executescript("""
            CREATE TRIGGER skip BEFORE DELETE ON books WHEN OLD.id=2 BEGIN SELECT RAISE(IGNORE); END;
            CREATE TRIGGER rename AFTER UPDATE ON books WHEN OLD.id=2 BEGIN UPDATE books SET id=9 WHERE id=2; END;
        """)
        self.assertIn("every locked row", self.error("delete"))
        self.assertIn("identity set", self.error("update"))
        self.assertEqual(self.books(), before)
        self.assertEqual(self.queued(), [])

    def test_integer_ids_outside_the_document_format_abort_before_mutation(self):
        for key in (-1, 10000000000000000):
            self.db.execute("INSERT INTO books(id,title) VALUES(?, 'Out of range')", (key,))
            before = self.books()
            self.assertIn("16 digits", self.error("update"))
            self.assertEqual(self.books(), before)
            self.assertEqual(self.queued(), [])
            self.db.execute("DELETE FROM books WHERE id=?", (key,))

    def test_text_identifiers_remain_distinct_and_invalid_keys_abort(self):
        self.db.executescript("""
            DROP TABLE books;
            CREATE TABLE books (id TEXT PRIMARY KEY, title TEXT, tenant TEXT);
            INSERT INTO books VALUES ('01','One','red'), ('1','Two','red'), ('bad key','Three','red');
        """)
        self.error("delete")
        self.assertEqual(self.db.execute("SELECT count(*) FROM books").fetchone(), (3,))
        self.assertEqual(self.queued(), [])
        self.db.execute("DELETE FROM books WHERE id='bad key'")
        self.assertEqual(self.invoke("delete")[0], 2)
        self.assertEqual(self.queued(), [("01", 2), ("1", 2)])

    def test_bulk_insert_uses_database_generated_ids_and_one_event(self):
        rows = [{"title": "New"}, {"title": "More"}]
        self.assertEqual(self.invoke("insertMany", rows), (2, [("insertMany", 2, None)]))
        self.assertEqual(self.queued(), [("4", 2), ("5", 2)])
        self.assertEqual(self.invoke("related", rows), (2, [("insertRelated", 2, None)]))
        self.assertEqual(self.books()[-2:], [(6, "New", 12), (7, "More", 12)])
        self.assertEqual(self.queued(), [(str(i), 2) for i in range(4, 8)])

    def test_merged_rows_use_stored_primary_key_and_skip_unrelated_records(self):
        self.db.execute("CREATE UNIQUE INDEX identity_key ON books(tenant,title)")
        rows = [{"id": 41, "tenant": "red", "title": "One", "size": 8},
                {"id": 42, "tenant": "red", "title": "New", "size": 9}]
        self.assertEqual(self.invoke("merge", rows), (2, [("upsert", 2, None)]))
        self.assertEqual(self.queued(), [("1", 2), ("42", 2)])
        self.assertEqual(self.books(), [(1, "One", 8), (2, "Two", 0), (3, "Other", 0), (42, "New", 9)])
        self.error("rekey", rows)
        self.assertEqual(self.books()[0], (1, "One", 8))

    def test_upsert_and_insert_events_follow_outer_transaction(self):
        before = self.books()
        rows = [{"id": 8, "title": "Next"}, {"id": 9, "title": "Last"}]
        self.assertEqual(self.invoke("discard", rows), (0, []))
        self.assertEqual(self.queued(), [])
        self.assertEqual(self.books(), before)
        self.assertEqual(self.invoke("upsert", rows), (2, [("upsert", 2, None)]))
        self.assertEqual(self.invoke("upsert", rows), (2, [("upsert", 2, None)]))
        self.assertEqual(self.queued(), [("8", 2), ("9", 2)])

    def test_skipped_renamed_and_invalid_inserted_keys_roll_back_every_row(self):
        before = self.books()
        self.db.executescript("""
            CREATE TRIGGER skip BEFORE INSERT ON books WHEN NEW.id=8 BEGIN SELECT RAISE(IGNORE); END;
            CREATE TRIGGER rename AFTER INSERT ON books WHEN NEW.id=9 BEGIN UPDATE books SET id=11 WHERE id=9; END;
        """)
        for op in ("insertMany", "upsert"):
            for key in (8, 9, -1):
                self.error(op, [{"id": 7, "title": "Next"}, {"id": key, "title": "Bad"}])
                self.assertEqual(self.books(), before)
                self.assertEqual(self.queued(), [])

    def test_duplicate_stored_key_and_failed_outbox_abort_upserts(self):
        before = self.books()
        self.db.execute("CREATE UNIQUE INDEX identity_key ON books(tenant,title)")
        self.error("merge", [{"tenant": "red", "title": "One", "size": x} for x in (4, 5)])
        self.db.execute("""CREATE TRIGGER reject BEFORE INSERT ON _vx_search_outbox
                         WHEN NEW.doc_id='8' BEGIN SELECT RAISE(ABORT,'no room'); END""")
        self.error("upsert", [{"id": 1, "title": "Changed"}, {"id": 8, "title": "Last"}])
        self.assertEqual(self.books(), before)
        self.assertEqual(self.queued(), [])

    def test_one_hundred_generated_keys_reach_both_destinations(self):
        rows = [{"title": str(i)} for i in range(100)]
        self.assertEqual(self.invoke("insertMany", rows), (100, [("insertMany", 100, None)]))
        self.assertCountEqual(self.queued(), [(str(i), 2) for i in range(4, 104)])

    def test_insert_limit_and_distinct_text_keys(self):
        self.error("insertMany", [{"title": str(i)} for i in range(101)])
        self.assertEqual(len(self.books()), 3)
        self.db.executescript("DROP TABLE books; CREATE TABLE books (id TEXT PRIMARY KEY, title TEXT)")
        self.assertEqual(self.invoke("insertMany", [{"id": "01"}, {"id": "1"}])[0], 2)
        self.assertEqual(self.queued(), [("01", 2), ("1", 2)])
        self.error("insertMany", [{"id": "keep"}, {"id": "bad key"}])
        self.assertEqual(self.db.execute("SELECT id FROM books ORDER BY id").fetchall(), [("01",), ("1",)])
