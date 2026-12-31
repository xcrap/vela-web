"""Generate checked write drafts from disposable SQLite catalogs."""

import argparse
from contextlib import nullcontext
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from build import compiler_environment, HERE, ROOT, SCRATCH, compile_app
import dbtools


SCHEMA = """
CREATE TABLE books (id INTEGER PRIMARY KEY, title TEXT NOT NULL, published BOOLEAN NOT NULL,
                    price INTEGER, created_at TIMESTAMP NOT NULL, updated_at TIMESTAMP NOT NULL);
CREATE TABLE labels (id TEXT PRIMARY KEY, label TEXT NOT NULL);
"""


class Catalog:
    dialect = "sqlite"

    def __init__(self, database):
        self.database = database
        database.row_factory = sqlite3.Row

    def rows(self, sql, *args):
        return [dict(row) for row in self.database.execute(sql, args)]


class TypedWrites(unittest.TestCase):
    def setUp(self):
        SCRATCH.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(prefix="typed-writes-", dir=SCRATCH)
        self.addCleanup(tmp.cleanup)
        self.app = Path(tmp.name)
        self.path = self.app / "books.sqlite"
        self.connection = sqlite3.connect(self.path, isolation_level=None)
        self.addCleanup(self.connection.close)
        self.connection.executescript(SCHEMA)
        self.db = Catalog(self.connection)
        self.record = self.app / "books_record.vel"
        for name in ("orm", "ormModel", "modelHooks", "ormHooks", "strings", "support", "dates"):
            shutil.copyfile(HERE / f"starter/{name}.vel", self.app / f"{name}.vel")

    def command(self, command, *args):
        parser = argparse.ArgumentParser()
        dbtools.add_commands(parser.add_subparsers(dest="command"))
        parsed = parser.parse_args([command, str(self.app), *args])
        with patch.object(dbtools, "session", return_value=nullcontext(self.db)):
            dbtools.run(parsed, self.app, self.path)

    def test_generate_refresh_and_check_mixed_records(self):
        self.command("db:model", "books")
        before = self.record.read_text()
        self.assertNotIn("import ormModel", before)
        self.command("db:model", "books", "--refresh")
        self.assertEqual(self.record.read_text(), before)
        self.command("db:model", "books", "--writes", "--refresh")
        source = self.record.read_text()
        for name in ("title", "price", "published"):
            self.assertIn(f"fn set_{name}(", source)
        for name in ("set_id", "set_created_at", "set_updated_at", "clear_title", "clear_published"):
            self.assertNotIn(f"fn {name}(", source)
        self.assertIn("fn clear_price(", source)
        guide = (HERE / "docs" / "model-lifecycle.md").read_text()
        example = self.app / "example.vel"
        example.write_text(guide.split("```vela\n")[-1].split("```")[0])
        compiler = os.environ.get("VELA_WEB_COMPILER") or ROOT / "vela"
        subprocess.run([compiler, "check", example], env=compiler_environment(), timeout=30,
                       check=True, stdout=subprocess.DEVNULL)
        self.command("db:model", "labels")
        self.command("db:check")
        self.connection.execute("ALTER TABLE books RENAME COLUMN title TO caption")
        with self.assertRaisesRegex(ValueError, "Schema or generated code changed"):
            self.command("db:check")
        self.command("db:model", "books", "--refresh")
        self.assertIn("fn set_caption(", self.record.read_text())
        self.command("db:check")
        edited = self.record.read_text() + "// hand edited\n"
        self.record.write_text(edited)
        with self.assertRaisesRegex(ValueError, "edited model"):
            self.command("db:model", "books", "--refresh")
        self.assertEqual(self.record.read_text(), edited)

    def test_reject_unsafe_names_and_missing_or_composite_identity(self):
        self.connection.executescript("""
            CREATE TABLE no_key (id INTEGER, name TEXT NOT NULL);
            CREATE TABLE composite (id INTEGER, tenant TEXT, PRIMARY KEY (id, tenant));
            CREATE TABLE flags (id BOOLEAN PRIMARY KEY, label TEXT NOT NULL);
            CREATE TABLE unsafe (id INTEGER PRIMARY KEY, "unsafe field" TEXT);
        """)
        for table in ("../outside", "books;drop", "", "no_key", "composite", "flags", "unsafe"):
            with self.subTest(table=table), self.assertRaises(ValueError):
                self.command("db:model", table, "--writes")
        self.assertEqual(list(self.app.glob("*_record.vel")), [])

    def test_compiler_rejects_mismatched_values_keys_and_drafts(self):
        self.command("db:model", "books", "--writes")
        self.command("db:model", "labels", "--writes")
        compiler = os.environ.get("VELA_WEB_COMPILER") or ROOT / "vela"
        main = self.app / "main.vel"
        for call in ('set_price(books_record.draft(), "9")', 'set_title(books_record.draft(), false)',
                     'set_published(books_record.draft(), i64(1))',
                     'delete(books_record.query("db"), "2")', 'create("db", labels_record.draft())'):
            with self.subTest(call=call):
                main.write_text("import books_record\nimport labels_record\nfn main() {\n"
                                f"    books_record.{call}?\n}}\n")
                result = subprocess.run([compiler, "check", main, "--json"], cwd=self.app, text=True,
                                        env=compiler_environment(), capture_output=True, timeout=30)
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertEqual(json.loads(result.stdout)["code"], "type_mismatch", result.stdout)

    def test_lifecycle_and_draft_guards(self):
        self.command("db:model", "books", "--writes")
        self.command("db:model", "labels", "--writes")
        (self.app / "main.vel").write_text(APP)
        program = self.app / "books"
        compile_app(self.app, program)
        result = subprocess.run([program, self.path], cwd=self.app, text=True, capture_output=True, timeout=30,
                                env={"PATH": os.environ["PATH"], "HOME": str(self.app), "TMPDIR": str(self.app),
                                     "VELA_ENV": "testing"})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.db.rows("SELECT * FROM books"), [{
            "id": 2, "title": "Second", "published": 1, "price": None,
            "created_at": "2023-11-14 22:14:20", "updated_at": "2023-11-14 22:15:20",
        }])
        self.assertEqual(self.db.rows("SELECT * FROM labels"), [])


APP = r'''import books_record
import dates
import labels_record
import orm

fn reject(result: Result) {
    if result.ok { fail("unexpected write") }
}

fn main() {
    dates.freezeAt(1700000000)?
    db = arg(1)
    books = books_record.query(db)
    labels = labels_record.query(db)
    empty = books_record.draft()
    first = books_record.set_title(empty, "First")?
    first = books_record.set_price(first, i64(7))?
    first = books_record.set_published(first, true)?
    books_record.create(db, first)?
    visible = books_record.where_title(books, "First")
    hidden = books_record.where_title(books, "Other")
    second = books_record.set_title(empty, "Second")?
    dates.advance(60)?
    copy = books_record.replicate(visible, i64(1), second)?
    books_record.create(db, copy)?
    row = books_record.decode(orm.first(books_record.where_id(books, i64(2)))?)
    if !row.valid || row.price != i64(7) || !row.published { fail("missing copied values") }
    dates.advance(60)?
    cleared = books_record.clear_price(empty)?
    books_record.update(books, i64(2), cleared)?
    if books_record.update(hidden, i64(1), second)? != "0" { fail("hidden update") }
    if books_record.delete(hidden, i64(1))? != "0" { fail("hidden delete") }
    missing = books_record.replicate(hidden, i64(1), second)
    wrong = books_record.replicate(labels, i64(1), second)
    if missing.ok || wrong.ok { fail("wrong copy scope") }
    reject(books_record.update(labels, i64(1), second))
    reject(books_record.delete(labels, i64(1)))
    reject(books_record.update(books, i64(2), books_record.Draft("{\"title\":null}")))
    reject(books_record.update(books, i64(2), books_record.Draft("{\"price\":\"7\"}")))
    reject(books_record.create(db, books_record.Draft("{\"id\":42}")))
    reject(books_record.update(books, i64(2), books_record.Draft("{\"created_at\":\"bad\"}")))
    reject(books_record.update(books, i64(2), books_record.Draft("{\"extra\":true}")))
    plain = labels_record.set_label(labels_record.draft(), "Label")?
    unconfigured = labels_record.create(db, plain)
    if unconfigured.ok || !contains(unconfigured.error, "Disable timestamps") { fail("timestamp policy") }
    books_record.delete(visible, i64(1))?
}
'''


if __name__ == "__main__":
    unittest.main()
