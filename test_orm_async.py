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

fn numbered(authors: orm.Query, relation: orm.Relation) -> Result {
    before = orm.queryCount()
    full = ormAsync.eagerPaginate(authors, relation, 1, 1, 5000)?
    simple = ormAsync.eagerSimplePaginate(authors, relation, 1, 1, 5000)?
    pages = db.both(full, simple)?
    if orm.queryCount() != before + 5 { return failure("Unexpected eager page query count") }
    print(pages.left)
    print(pages.right)
    empty = ormAsync.eagerPaginate(authors, relation, 3, 1, 5000)?
    print(db.await(empty)?)
    wide = ormAsync.eagerPaginate(authors, relation, 1, 129, 5000)
    zero = ormAsync.eagerSimplePaginate(authors, relation, 0, 1, 5000)
    if wide.ok || zero.ok { return failure("Invalid page accepted") }
    missing = orm.children("missing_books", "author_id")
    failed = db.await(ormAsync.eagerPaginate(authors, missing, 1, 1, 5000)?)
    if failed.ok { return failure("Returned a partial eager page") }
    return db.cancel(ormAsync.eagerSimplePaginate(authors, relation, 1, 1, 5000)?)
}

fn archive(path: string, rows: string) -> Result {
    print(rows)
    first = json.get(json.at(rows, 0)?, "id")?
    if first == "4" {
        orm.insert(path, "books", "{\"id\":12,\"author_id\":1}")?
    }
    id = orm.where(orm.table(path, "books"), "id", first)
    return db.await(ormAsync.dissociate(id, "author_id", 5000)?)
}

fn stop(path: string, rows: string) -> Result {
    return failure("Stop here")
}

fn withBooks(authors: orm.Query, relation: orm.Relation) -> Result {
    large = ormAsync.eagerChunkById(authors, relation, 129, stop, 5000)
    if large.ok { return failure("Too many parents") }
    count = ormAsync.eagerChunkByIdDesc(authors, relation, 1, fn[](path, rows) {
        row = json.at(rows, 0)?
        books = json.raw(row, "books")?
        if json.get(row, "id")? == "1" {
            if json.get(json.at(books, 0)?, "id")? != "7" { return failure("Missing child") }
        } else if books != "[]" { return failure("Wrong parent") }
        print(json.get(row, "id")?)
        return success("")
    }, 5000)?
    if count != "2" { return failure("Expected two eager pages") }
    bad = ormAsync.eagerChunkById(authors, orm.children("missing_books", "author_id"), 1, stop, 5000)
    if bad.ok || bad.error == "Stop here" || db.pending() != 0 { return failure("Partial eager scan") }
    return success("")
}

fn chunks(books: orm.Query) -> Result {
    extra = "[{\"id\":4,\"author_id\":1},{\"id\":6,\"author_id\":2},{\"id\":9,\"author_id\":1}]"
    orm.insertMany(books.database, "books", extra)?
    scope = orm.where(books, "author_id", "1")
    sibling = ormAsync.count(scope, 5000)?
    rejected = ormAsync.chunkById(scope, 1, stop, 5000)
    if rejected.ok || rejected.error != "Stop here" || db.pending() != 1 || db.await(sibling)? != "3" {
        return failure("Visitor failure affected another ticket")
    }
    empty = orm.where(scope, "id", "6")
    if ormAsync.chunkById(empty, 1, stop, 5000)? != "0" { return failure("Empty scan") }
    before = orm.queryCount()
    ordered = ormAsync.chunkById(orm.orderBy(books, "id", true), 1, stop, 5000)
    paged = ormAsync.chunkByIdDesc(orm.page(books, 1, 2), 1, stop, 5000)
    wide = ormAsync.chunkById(books, 1001, stop, 5000)
    expired = ormAsync.chunkById(books, 1, stop, 0)
    if ordered.ok || paged.ok || wide.ok || expired.ok || orm.queryCount() != before {
        return failure("Invalid scan accepted")
    }
    if ormAsync.chunkByIdDesc(scope, 2, fn[](path, rows) {
        print(rows)
        return success("")
    }, 5000)? != "2" { return failure("Descending scan") }
    if ormAsync.chunkById(scope, 1, archive, 5000)? != "3" { return failure("Skipped or appended rows") }
    return orm.pluck(scope, "id")
}

fn rejectRow(path: string, row: string) -> Result<bool> {
    return failure("Cancel row")
}

fn visitBook(path: string, row: string) -> Result<bool> {
    id = json.get(row, "id")?
    print(id)
    if id == "4" { orm.insert(path, "books", "{\"id\":14}")? }
    book = orm.where(orm.table(path, "books"), "id", id)
    orm.update(book, "{\"author_id\":2}")?
    return success(true)
}

fn lazyBooks(books: orm.Query) -> Result {
    scope = orm.whereNull(books, "author_id")
    before = orm.queryCount()
    stopped = ormAsync.lazyById(scope, 2, fn[](path, row) {
        if json.get(row, "id")? != "4" { return failure("Read beyond stop") }
        return success(false)
    }, 5000)?
    if stopped != "1" || orm.queryCount() != before + 2 || db.pending() != 0 {
        return failure("Prefetched a page after stop")
    }
    sibling = ormAsync.count(scope, 5000)?
    cancelled = ormAsync.lazyByIdDesc(scope, 1, rejectRow, 5000)
    if cancelled.ok || cancelled.error != "Cancel row" || db.pending() != 1 || db.await(sibling)? != "3" {
        return failure("Failed to isolate cancelled scan")
    }
    empty = orm.where(scope, "id", "6")
    if ormAsync.lazyById(empty, 1, rejectRow, 5000)? != "0" { return failure("Visited empty page") }
    expired = ormAsync.lazyById(scope, 2, fn[](path, row) {
        // Even if both queries finish in one tick, the visitor exceeds the budget.
        until = db.dbClock() + 2
        while db.dbClock() < until {}
        return success(false)
    }, 1)
    if expired.ok || expired.error != "Database deadline expired" || db.pending() != 0 {
        return failure("Late stop or leaked ticket")
    }
    reverse = ormAsync.lazyByIdDesc(scope, 2, fn[](path, row) {
        print(json.get(row, "id")?)
        return success(true)
    }, 5000)?
    if reverse != "3" { return failure("Missing descending rows") }
    if ormAsync.lazyById(scope, 2, visitBook, 5000)? != "3" { return failure("Scan left original range") }
    return orm.pluck(scope, "id")
}

fn lazyAuthors(authors: orm.Query, relation: orm.Relation) -> Result {
    before = orm.queryCount()
    wide = ormAsync.eagerLazyByIdDesc(authors, relation, 129, rejectRow, 5000)
    if wide.ok || orm.queryCount() != before { return failure("Oversized eager page") }
    expected = "12"
    count = ormAsync.eagerLazyById(authors, relation, 2, fn[expected](path, row) {
        book = json.at(json.raw(row, "books")?, 0)?
        id = json.get(row, "id")?
        if json.get(book, "author_id")? != id { return failure("Wrong owner") }
        if id == "1" && json.get(book, "id")? != expected { return failure("Wrong child") }
        return success(true)
    }, 5000)?
    if count != "2" || orm.queryCount() != before + 3 { return failure("Expected one eager page") }
    missing = orm.children("missing_books", "author_id")
    broken = ormAsync.eagerLazyById(authors, missing, 1, rejectRow, 5000)
    if broken.ok || broken.error == "Cancel row" || db.pending() != 0 { return failure("Partial eager row") }
    return ormAsync.eagerLazyByIdDesc(authors, relation, 1, fn[](path, row) {
        if json.get(row, "id")? != "2" { return failure("Read beyond first eager row") }
        return success(false)
    }, 5000)
}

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
    numbered(ordered, relation)?
    withBooks(authors, relation)?
    print(chunks(books)?)
    print(lazyAuthors(authors, relation)?)
    print(lazyBooks(books)?)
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
        self.assertEqual(rows[13:15], [2, [{"n": 12}]])
        full, simple, empty = rows[15:18]
        self.assertEqual(full["data"], rows[8]["data"])
        self.assertEqual((full["total"], full["last_page"], full["next_page"]), (2, 2, 2))
        self.assertEqual(simple["data"], full["data"])
        self.assertEqual(simple["next_page"], 2)
        self.assertTrue(simple["has_more_pages"])
        self.assertNotIn("total", simple)
        self.assertEqual((empty["data"], empty["total"]), ([], 2))
        self.assertEqual(rows[18:20], [2, 1])
        self.assertEqual([[book["id"] for book in batch] for batch in rows[20:25]],
                         [[9, 7], [4], [4], [7], [9]])
        self.assertEqual(rows[25:27], [[12], 1])
        self.assertEqual(rows[27:33], [9, 7, 4, 4, 7, 9])
        self.assertEqual(rows[33:], [[14], 0])
