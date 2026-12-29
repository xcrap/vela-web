"""DDL validation and application tests shared by all four database fixtures."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from build import compile_app
from dbschema import Blueprint

BOOKS = {"schema": [
    {"create": "books", "columns": {
        "id": "id", "title": "text",
        "rating": {"type": "integer", "min": 0, "max": 10, "default": 1},
        "published": {"type": "boolean", "default": False},
        "state": {"type": "enum", "values": ["draft", "ready"], "default": "draft"},
        "note": {"type": "string", "length": 80, "default": "Owner's copy"},
        "metadata": {"type": "json", "nullable": True},
    }, "timestamps": True},
    {"create": "book_pages", "columns": {
        "book_id": {"type": "bigint", "references": "books.id", "on_delete": "cascade"},
        "page_no": "integer", "body": "text",
    }, "primary": ["book_id", "page_no"]},
    {"rename": "book_pages", "to": "book_leaves"},
]}

ALTER = {"schema": [
    {"alter": "books", "rename": {"note": "description"},
     "add": {"category": {"type": "string", "nullable": True}},
     "indexes": [{"name": "books_state_rating", "columns": ["state", "rating"]}],
     "fulltext": ["title"]},
]}

QUERIES = r'''import orm
import json

fn reject(result: Result) {
    if result.ok { fail("Unexpected successful write") }
}

fn main() {
    db = orm.connection("")
    books = orm.table(db, "books")
    selected = orm.where(books, "id", "41")
    old = orm.first(selected)?
    if json.getString(old, "description")? != "Owner's copy" { fail("String default lost") }
    if json.getString(old, "state")? != "draft" { fail("Enum default lost") }
    if json.raw(old, "category")? != "null" { fail("Missing nullable column") }
    if json.getString(old, "created_at")? == "" { fail("Missing timestamp") }
    reject(orm.update(selected, "{\"rating\":40}"))
    reject(orm.update(selected, "{\"metadata\":\"not json\"}"))
    reject(orm.update(selected, "{\"state\":\"unknown\"}"))
    reject(orm.insert(db, "book_leaves", "{\"book_id\":999,\"page_no\":1,\"body\":\"missing\"}"))
    orm.insert(db, "book_leaves", "{\"book_id\":41,\"page_no\":1,\"body\":\"main\"}")?
    print(orm.count(orm.fullText(books, "title", "islands"))?)
    orm.update(selected, "{\"title\":\"Amber forest\"}")?
    print(orm.count(orm.fullText(books, "title", "islands"))?)
    print(orm.count(orm.fullText(books, "title", "forest"))?)
    orm.insert(db, "books", "{\"title\":\"Emerald forest\"}")?
    print(orm.count(orm.fullText(books, "title", "forest"))?)
    print(orm.count(orm.fullText(selected, "title", "forest"))?)
    orm.delete(selected)?
    print(orm.count(orm.fullText(books, "title", "forest"))?)
    print(orm.count(orm.table(db, "book_leaves"))?)
    print(orm.count(orm.fullText(books, "title", ""))?)
}
'''


def verify_blueprint(test, web, app, env):
    versions = app / "database/migrations"
    web("db:make", "books")
    created = versions / "002_create_books.json"
    test.assertEqual(json.loads(created.read_text())["schema"][0]["columns"]["id"], "id")
    created.write_text('{"schema": [], "schema": []}')
    test.assertIn("Duplicate key", web("db:plan", ok=False))
    created.write_text(json.dumps(BOOKS))
    test.assertIn("up 002", web("db:migrate"))
    seed = app / "database/seeds/books.json"
    seed.write_text(json.dumps({"table": "books", "rows": [{"id": 41, "title": "Ocean islands", "published": True}]}))
    test.assertIn("Inserted 1", web("db:seed"))
    seed.unlink()
    web("db:make", "books", "--add", "category:string")
    altered = versions / "003_alter_books.json"
    test.assertTrue(json.loads(altered.read_text())["schema"][0]["add"]["category"]["nullable"])
    altered.write_text(json.dumps(ALTER))
    for dialect, hint in (("postgres", "USING GIN"), ("mysql", "FULLTEXT INDEX"), ("sqlite", "USING fts5")):
        result = json.loads(web("db:plan", "--dialect", dialect))[-1]
        test.assertTrue(any(hint in statement for statement in result["up"]))
        test.assertIn("RENAME COLUMN", result["down"][-1])
    test.assertIn("up 003", web("db:migrate"))
    (app / "main.vel").write_text(QUERIES)
    exe = app.parent / "books"
    compile_app(app, exe)
    out = subprocess.run([exe], cwd=app, env=env, text=True, capture_output=True, timeout=30)
    test.assertEqual(out.returncode, 0, out.stderr + out.stdout)
    test.assertEqual(out.stdout.splitlines(), list("10121100"))
    test.assertIn("down 002", web("db:rollback", "--steps", "2"))
    # Recreate immediately to catch orphaned index names, triggers and virtual tables.
    test.assertIn("up 003", web("db:migrate"))
    web("db:rollback", "--steps", "2")
    created.unlink()
    altered.unlink()


class BlueprintTests(unittest.TestCase):
    def test_detached_release_schema(self):
        root = Path(__file__).resolve().parents[2]
        scratch = root / ".build"
        scratch.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="orm-release-", dir=scratch) as work:
            base = Path(work)
            app, bundle, storage = base / "source", base / "bundle", base / "data"
            env = {"HOME": work, "TMPDIR": work, "PATH": os.environ["PATH"], "PYTHONDONTWRITEBYTECODE": "1"}
            # Keep the compiler target stable while isolating the application's home.
            for key in ("SDKROOT", "DEVELOPER_DIR", "MACOSX_DEPLOYMENT_TARGET"):
                if key in os.environ:
                    env[key] = os.environ[key]

            def invoke(*args):
                result = subprocess.run(args, cwd=base, text=True, capture_output=True, env=env, timeout=90)
                self.assertEqual(result.returncode, 0, result.stderr)
                return result.stdout

            invoke(root / "vela", "web", "new", app)
            versions = app / "database/migrations"
            (versions / "002_books.json").write_text(json.dumps(BOOKS))
            (versions / "003_alter.json").write_text(json.dumps(ALTER))
            invoke(root / "vela", "web", "release", app, "-o", bundle)
            shutil.rmtree(app)
            web = bundle / "web"
            self.assertIn("pending 003", invoke(web, "db:status", "--storage", storage))
            self.assertFalse(storage.exists())
            self.assertIn("up 003", invoke(web, "db:migrate", "--storage", storage))
            self.assertTrue((storage / "app.sqlite3").is_file())
            self.assertIn("Inserted 2", invoke(web, "db:seed", "--storage", storage))
            self.assertIn("down 001", invoke(web, "db:rollback", "--steps", "3", "--storage", storage))
            self.assertFalse((bundle / "storage").exists())

    def test_invalid_definitions(self):
        for action in [
            {"create": "entries;", "columns": {"id": "id"}},
            {"create": "entries", "columns": {"id": "id", "dup": "id"}},
            {"create": "entries", "columns": {"id": "id"}, "primary": ["id"]},
            {"create": "entries", "columns": {"title": {"type": "string", "length": True}}},
            {"create": "entries", "columns": {"title": {"type": "string", "nullable": "false"}}},
            {"create": "entries", "columns": {"author": {"type": "bigint", "references": "authors.id;",
                                                           "on_delete": "cascade"}}},
            {"create": "entries", "columns": {"id": "id"}, "fulltext": ["title"]},
            {"create": "entries", "columns": {"cost": {"type": "decimal", "precision": 3, "scale": 4}}},
            {"alter": "entries", "indexes": [{"name": "bad", "columns": ["id", "id"]}]},
            {"alter": "entries", "rename": {"title": "name; DROP TABLE entries"}},
            {"alter": "entries", "add": {"value": {"type": "string", "default": "a\\b"}}},
            {"alter": "entries", "add": {"field": {"type": "enum", "values": ["a"], "default": "b"}}},
            {"alter": "entries", "drop": ["name"]},
        ]:
            with self.subTest(action=action), self.assertRaises(ValueError):
                Blueprint("sqlite").build([action])


if __name__ == "__main__":
    unittest.main()
