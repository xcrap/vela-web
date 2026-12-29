"""Model policy, timestamp overrides, unchanged rows and safe replication."""

import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile
import unittest

from build import HERE, SCRATCH, compile_app


POLICY = r'''import json
import orm

fn timestamps(model: string) -> bool {
    return model != "audit"
}

fn audit(database: string, operation: string) -> Result {
    return orm.insert(database, "audit", "{\"operation\":" + json.quote(operation) + "}")
}

fn creating(database: string, model: string, fields: string) -> Result {
    if model == "books" { audit(database, "creating")? }
    return success(fields)
}

fn updating(database: string, model: string, row: string, changes: string) -> Result {
    audit(database, "updating")?
    if json.get(row, "locked")? == "1" { return failure("Locked book") }
    title = json.getString(changes, "title")
    if title.ok && title.value == "rename" {
        return success("{\"title\":\"Revised\"}")
    }
    if title.ok && title.value == "illegal" { return success("{\"id\":12}") }
    return success(changes)
}

fn deleting(database: string, model: string, row: string) -> Result {
    audit(database, "deleting")?
    if json.get(row, "locked")? == "1" { return failure("Locked book") }
    return success("")
}
'''

APP = r'''import dates
import json
import orm
import ormModel

fn run(database: string, op: string, fields: string) -> Result {
    books = orm.where(orm.table(database, "books"), "tenant", "red")
    if op == "create" { return ormModel.create(database, "books", fields) }
    if op == "plain" { return ormModel.create(database, "audit", fields) }
    if op == "typed" {
        draft = ormModel.withText("{}", "title", fields)?
        draft = ormModel.withInteger(draft, "price", i64(7))?
        draft = ormModel.withBoolean(draft, "locked", true)?
        return ormModel.create(database, "books", ormModel.withNull(draft, "detail")?)
    }
    if op == "copy" {
        row = orm.first(orm.where(books, "id", "1"))?
        draft = ormModel.replicate(row, fields)?
        return ormModel.create(database, "books", draft)
    }
    if op == "delete" { return ormModel.delete(books, arg(4)) }
    if op == "rollback" {
        return orm.transaction(database, fn[fields](db) {
            ormModel.create(db, "books", fields)?
            return failure("Rolled back")
        })
    }
    if op == "write" {
        ormModel.create(database, "books", fields)?
        dates.advance(120)?
        return ormModel.update(books, "4", "{\"title\":\"Second\"}")
    }
    return ormModel.update(books, arg(4), fields)
}

fn main() {
    dates.freezeAt(1700000000)?
    path = arg(1)
    orm.observe(path, "books")?
    result = run(path, arg(2), arg(3))
    if result.ok { print(json.quote(result.value)) }
    else { print(json.quote(result.error)) }
    print(orm.events(path)?)
}
'''


NOW = "2023-11-14 22:13:20"
OLD = "2001-02-03 04:05:06"


class ModelLifecycle(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        SCRATCH.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(prefix="model-lifecycle-", dir=SCRATCH)
        cls.addClassCleanup(tmp.cleanup)
        cls.base = Path(tmp.name)
        cls.exe = cls.base / "client"
        for name in ("orm", "ormModel", "ormHooks", "dates", "strings", "support"):
            shutil.copyfile(HERE / f"starter/{name}.vel", cls.base / f"{name}.vel")
        (cls.base / "modelHooks.vel").write_text(POLICY)
        (cls.base / "main.vel").write_text(APP)
        compile_app(cls.base, cls.exe)
        cls.env = {"HOME": tmp.name, "TMPDIR": tmp.name, "PATH": os.environ["PATH"], "VELA_ENV": "testing"}

    def setUp(self):
        self.path = self.base / (self._testMethodName + ".sqlite")
        self.db = sqlite3.connect(self.path, isolation_level=None)
        self.addCleanup(self.db.close)
        self.db.executescript("""
            CREATE TABLE books (id INTEGER PRIMARY KEY, title TEXT NOT NULL, tenant TEXT DEFAULT 'red',
                locked INTEGER DEFAULT 0, price INTEGER, detail TEXT DEFAULT 'default',
                created_at TEXT NOT NULL, updated_at TEXT);
            CREATE TABLE audit (operation TEXT);
        """)
        self.db.executemany("INSERT INTO books VALUES (?, ?, ?, ?, 9, NULL, ?, ?)",
                            [(1, "Café", "red", 0, OLD, OLD), (2, "Two", "red", 1, OLD, OLD),
                             (3, "Private", "blue", 0, OLD, OLD)])

    def invoke(self, op, fields, key="1"):
        data = fields if isinstance(fields, str) else json.dumps(fields)
        result = subprocess.run([self.exe, self.path, op, data, key], text=True, capture_output=True,
                                cwd=self.base, env=self.env, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        value, events = map(json.loads, result.stdout.splitlines())
        return value, [item["event"] for item in events]

    def hooks(self):
        return [row[0] for row in self.db.execute("SELECT operation FROM audit ORDER BY rowid")]

    def book(self, key):
        return self.db.execute("SELECT title, created_at, updated_at FROM books WHERE id=?", (key,)).fetchone()

    def test_create_and_update_sample_the_application_clock(self):
        self.assertEqual(self.invoke("write", {"title": "First"}), ("1", ["created", "updated"]))
        self.assertEqual(self.book(4), ("Second", NOW, "2023-11-14 22:15:20"))
        self.assertEqual(self.hooks(), ["creating", "updating"])

    def test_explicit_timestamps_and_per_model_opt_out(self):
        self.assertEqual(self.invoke("create", {"title": "Import", "created_at": OLD, "updated_at": None}),
                         ("1", ["created"]))
        self.assertEqual(self.book(4), ("Import", OLD, None))
        self.assertEqual(self.invoke("update", {"title": "Edited", "updated_at": OLD}), ("1", ["updated"]))
        self.assertEqual(self.book(1), ("Edited", OLD, OLD))
        self.assertEqual(self.invoke("plain", {"operation": "custom"}), ("1", []))
        self.assertEqual(self.hooks(), ["creating", "updating", "custom"])

    def test_replica_regenerates_identity_and_times_and_preserves_nulls(self):
        self.assertEqual(self.invoke("copy", {"title": "Copy"}), ("1", ["created"]))
        self.assertEqual(self.book(4), ("Copy", NOW, NOW))
        self.assertEqual(self.book(1), ("Café", OLD, OLD))
        self.assertEqual(self.db.execute("SELECT detail,price FROM books WHERE id=4").fetchone(), (None, 9))
        self.assertEqual(self.hooks(), ["creating"])

    def test_no_hook_or_event_when_unchanged_missing_or_hidden(self):
        for key, fields in (("1", {"title": "Café", "detail": None, "price": 9}),
                            ("2", {"title": "Two"}), ("3", {"title": "X"}), ("6", {"title": "Y"}), ("1", {})):
            self.assertEqual(self.invoke("update", fields, key), ("0", []))
        self.assertEqual(self.hooks(), [])
        self.assertEqual(self.book(1), ("Café", OLD, OLD))

    def test_hook_replacement_and_deletion_use_locked_scope(self):
        self.assertEqual(self.invoke("update", {"title": "rename"}), ("1", ["updated"]))
        self.assertEqual(self.book(1), ("Revised", OLD, NOW))
        self.assertEqual(self.invoke("delete", {}, "3"), ("0", []))
        self.assertEqual(self.invoke("delete", {}), ("1", ["deleted"]))
        self.assertIsNone(self.book(1))
        self.assertEqual(self.hooks(), ["updating", "deleting"])

    def test_veto_and_outer_rollback_undo_policy_writes_and_events(self):
        for op in ("update", "delete"):
            self.assertEqual(self.invoke(op, {"title": "Blocked"}, "2"), ("Locked book", []))
        self.assertEqual(self.invoke("rollback", {"title": "Transient"}), ("Rolled back", []))
        self.assertIsNone(self.book(4))
        self.assertEqual(self.book(2), ("Two", OLD, OLD))
        self.assertEqual(self.hooks(), [])

    def test_typed_fields_preserve_values(self):
        title = 'A "book"\nCafé'
        self.assertEqual(self.invoke("typed", title), ("1", ["created"]))
        self.assertEqual(self.book(4), (title, NOW, NOW))
        self.assertEqual(self.db.execute("SELECT locked,price,detail FROM books WHERE id=4").fetchone(), (1, 7, None))

    def test_invalid_or_ambiguous_drafts_fail_before_commit(self):
        for op, fields in (("copy", {"rowid": 5}), ("copy", {"id": 8}), ("copy", {"id": None}),
                           ("update", {"title": "illegal"}), ("update", {"id": 2}),
                           ("update", {"Updated_at": NOW}), ("create", {"title": []}),
                           ("create", r'{"title":"one","t\u0069tle":"two"}'),
                           ("create", {"title": "Too many", **{f"n{i}": i for i in range(63)}})):
            with self.subTest(op=op, fields=fields):
                error, events = self.invoke(op, fields)
                self.assertNotIn(error, ("", "0", "1"))
                self.assertEqual(events, [])
                self.assertEqual(self.hooks(), [])
        self.assertEqual(self.book(1), ("Café", OLD, OLD))
        self.assertIsNone(self.book(4))


if __name__ == "__main__":
    unittest.main()
