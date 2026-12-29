"""Exercise the same model futures with four independent database fixtures."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from build import HERE, ROOT, SCRATCH, compile_app, supports_db_reactor
import test_orm


APP = r'''import db
import json
import orm
import ormAsync

fn main() {
    path = arg(1)
    orm.schema(path, "CREATE TABLE authors (id INTEGER PRIMARY KEY, label VARCHAR(100), score INTEGER)")?
    orm.schema(path, "CREATE TABLE books (id INTEGER PRIMARY KEY, author_id INTEGER)")?
    orm.observe(path, "authors")?
    authors = orm.table(path, "authors")
    ordered = orm.orderBy(authors, "id", false)
    books = orm.table(path, "books")
    byId = orm.where(authors, "id", "1")
    relation = orm.children("books", "author_id")
    print(db.await(ormAsync.insertMany(path, "authors", arg(2), 5000)?)?)
    who = db.await(ormAsync.findOrFail(path, "authors", "1", 5000)?)?
    db.await(ormAsync.createRelated(path, "books", "author_id", who, "{\"id\":7}", 5000)?)?
    before = orm.queryCount()
    one = ormAsync.eager(ordered, relation, 5000)?
    two = ormAsync.paginate(ordered, 2, 1, 5000)?
    together = db.both(one, two)?
    if orm.queryCount() != before + 4 { fail("Unexpected number of queries") }
    print(together.left)
    print(together.right)
    print(db.await(ormAsync.increment(byId, "score", 2, 5000)?)?)
    print(db.await(ormAsync.sum(authors, "score", 5000)?)?)
    print(db.await(ormAsync.pluck(ordered, "label", 5000)?)?)
    print(db.await(ormAsync.join(authors, books, "id", "author_id", "label", "id", 5000)?)?)
    print(db.await(ormAsync.groupCount(books, orm.groupBy("author_id"), 5000)?)?)
    print(db.await(ormAsync.eagerCursor(ordered, relation, "", 1, 5000)?)?)
    print(db.await(ormAsync.load(path, "[]", relation, 5000)?)?)
    print(db.await(ormAsync.eagerOne(orm.where(authors, "id", "3"), relation, 5000)?)?)
    print(db.await(ormAsync.belongsTo(path, "authors", "author_id", "{\"author_id\":null}", 5000)?)?)
    missing = db.await(ormAsync.findOrFail(path, "authors", "3", 5000)?)
    if missing.ok || missing.error != "Model not found" { fail("Missing row") }
    duplicate = db.await(ormAsync.insert(path, "authors", who, 5000)?)
    if duplicate.ok { fail("Expected unique ID") }
    print(orm.events(path)?)
    invalid = ormAsync.delete(authors, 5000)
    timeout = ormAsync.count(authors, 0)
    wrong = ormAsync.join(authors, orm.table("other", "books"), "id", "author_id", "id", "id", 5000)
    if invalid.ok || timeout.ok || wrong.ok { fail("Accepted invalid request") }
    orm.begin(path)?
    pinned = ormAsync.all(authors, 5000)
    if pinned.ok { fail("Leaked a transaction") }
    orm.rollback(path)?
    a = ormAsync.count(authors, 5000)?
    b = db.query(path, "SELECT 12 AS n", "[]", 5000)?
    results = db.both(a, b)?
    print(results.left)
    print(results.right)
    db.cancel(ormAsync.eager(ordered, relation, 5000)?)?
    print(db.pending())
}
'''


class AsyncModels(unittest.TestCase):
    server = test_orm.Models.server
    test_postgres = test_orm.Models.test_postgres
    test_oracle_mysql = test_orm.Models.test_oracle_mysql
    test_mariadb = test_orm.Models.test_mariadb

    @classmethod
    def setUpClass(cls):
        SCRATCH.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(prefix="models-", dir=SCRATCH)
        cls.addClassCleanup(tmp.cleanup)
        cls.base = Path(tmp.name)
        cls.env = {"PATH": os.environ["PATH"], "TMPDIR": tmp.name, "HOME": tmp.name,
                   "LC_ALL": "C.UTF-8" if test_orm.LINUX else "C"}
        for name in ("db.vel", "orm.vel", "ormBatch.vel", "ormAsync.vel"):
            shutil.copyfile(HERE / "starter" / name, cls.base / name)
        program = APP
        if supports_db_reactor(os.environ.get("VELA_WEB_COMPILER") or ROOT / "vela"):
            shutil.copyfile(HERE / "reactor/dbReactor.vel", cls.base / "dbReactor.vel")
            program = "import dbReactor\n" + program.replace("db.await(ormAsync.eagerCursor",
                                                             "dbReactor.await(ormAsync.eagerCursor")
            program = program.replace("db.both(", "dbReactor.both(")
            program = program.replace("    print(db.pending())", """
    missingAgain = ormAsync.findOrFail(path, "authors", "3", 5000)?
    slow = ormAsync.eager(ordered, relation, 5000)?
    badPair = dbReactor.both(missingAgain, slow)
    if badPair.ok || db.pending() != 0 { fail("Leaked a sibling on reactor failure") }
    print(db.pending())""")
        (cls.base / "main.vel").write_text(program)
        cls.exe = cls.base / "models"
        compile_app(cls.base, cls.exe)

    def test_sqlite(self):
        self.verify_database(self.base / "authors.db")

    def verify_database(self, database):
        authors = [{"id": 1, "label": "Pico ' ☀", "score": 3},
                   {"id": 2, "label": None, "score": 5}]
        run = subprocess.run([self.exe, database, json.dumps(authors)], cwd=self.base, timeout=30,
                             env=self.env, capture_output=True, text=True)
        self.assertEqual(run.returncode, 0, run.stderr[-500:] + run.stdout[-1200:])
        rows = [json.loads(row) for row in run.stdout.splitlines()]
        self.assertEqual(rows[0], 2)
        self.assertEqual(rows[1], [dict(authors[0], books=[{"id": 7, "author_id": 1}]),
                                   dict(authors[1], books=[])])
        self.assertEqual(rows[2]["data"], authors[1:])
        self.assertEqual(rows[2]["total"], 2)
        self.assertEqual(rows[3:6], [1, "10" if str(database).startswith("mysql") else 10,
                                     [authors[0]["label"], None]])
        self.assertEqual(rows[6], [{"label": authors[0]["label"], "id": 7}])
        self.assertEqual(rows[7], [{"author_id": 1, "aggregate": 1}])
        self.assertEqual(rows[8]["data"], [dict(rows[1][0], score=5)])
        self.assertEqual(rows[9:12], [[], None, None])
        self.assertEqual([event["operation"] for event in rows[12]], ["insertMany", "increment"])
        self.assertEqual(rows[13:], [2, [{"n": 12}], 0])
