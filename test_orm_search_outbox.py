"""Durable search writes and independent delivery processes against local SQLite."""

from concurrent.futures import ThreadPoolExecutor
from http.server import ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile
from threading import Event, Thread
import unittest

from build import HERE, SCRATCH, compile_app
import test_orm_search as search


SOURCE = r'''import dates
import json
import orm
import ormsearch

fn change(path: string, operation: string) -> Result {
    one = orm.where(orm.table(path, "books"), "id", "1")
    if operation == "hide" { return orm.update(one, "{\"visible\":0}") }
    if operation == "rename" { return orm.update(one, "{\"title\":\"Revised\"}") }
    orm.insert(path, "books", "{\"title\":\"Draft\",\"private\":\"only-in-sql\"}")?
    orm.begin(path)?
    orm.insert(path, "books", "{\"id\":9,\"title\":\"Discarded\"}")?
    orm.rollback(path)?
    orm.update(one, "{\"title\":\"Saved\"}")?
    if operation == "undo" { return failure("Declined change") }
    if operation == "ignored" {
        duplicate = orm.insert(path, "books", "{\"id\":1,\"title\":\"Conflict\"}")
        return success("ignored")
    }
    if operation == "unbalanced" { orm.begin(path)? }
    if operation == "two" { orm.insert(path, "books", "{\"id\":2,\"title\":\"Second\"}")? }
    return success("committed")
}

fn run(op: string, index: string, path: string) -> Result {
    if op == "install" {
        ormsearch.install(path)?
        return success("true")
    }
    table = orm.table(path, "books")
    if op == "model" { table = orm.table(path, "other") }
    audience = orm.where(table, "audience", "internal-tag")
    scope = orm.where(audience, "visible", "1")
    columns = "id, title"
    if op == "parked" { return ormsearch.parked(scope, index, columns, 10) }
    if op == "debounce" {
        dates.freezeAt(1700000000)?
        ormsearch.debounced(scope, index, columns, fn[](db) { return change(db, "seed") })?
        dates.advance(4)?
        ormsearch.debounced(scope, index, columns, fn[](db) { return change(db, "rename") })?
        dates.advance(1)?
        early = ormsearch.drain(scope, index, columns, 1)?
        if early.pending + early.failed + early.succeeded != 0 { return failure("Premature delivery") }
        dates.advance(53)?
        ormsearch.debounced(scope, index, columns, fn[](db) { return change(db, "hide") })?
        dates.advance(2)?
        due = ormsearch.drain(scope, index, columns, 1)?
        if due.pending != 1 { return failure("Missed maximum debounce deadline") }
        ormsearch.debounced(scope, index, columns, fn[](db) { return change(db, "rename") })?
        return success("true")
    }
    if op == "manual" {
        orm.begin(path)?
        ormsearch.enqueue(scope, index, columns, "9")?
        orm.rollback(path)?
        orm.begin(path)?
        orm.delete(orm.where(table, "id", "1"))?
        ormsearch.enqueue(scope, index, columns, "1")?
        ormsearch.enqueue(scope, index, columns, "2")?
        orm.commit(path)?
        return success("true")
    }
    if op == "bounds" {
        zero = ormsearch.drain(scope, index, columns, 0)
        wide = ormsearch.drain(scope, index, columns, 101)
        if zero.ok || wide.ok { return failure("Invalid drain limit accepted") }
        return success("true")
    }
    if op == "drain" || op == "one" || op == "filter" || op == "columns" || op == "model" {
        limit = 100
        if op == "one" { limit = 1 }
        if op == "filter" { scope = orm.where(audience, "visible", "0") }
        if op == "columns" { columns = "id, private" }
        report = ormsearch.drain(scope, index, columns, limit)?
        return success("[" + text(report.succeeded) + "," + text(report.pending) + "," + text(report.failed) + "]")
    }
    value = ormsearch.durable(scope, index, columns, fn[op](db) {
        return change(db, op)
    })?
    return success(json.quote(value))
}

fn main() {
    print(run(arg(1), arg(2), arg(3))?)
}
'''


class Provider(search.Fixture):
    def handle_api(self):
        size = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(size)) if size else None
        server = self.server
        server.calls.append((self.command, self.path, body))
        if self.headers.get("Authorization") != "Bearer " + search.ADMIN:
            return self.send(401, {})
        if server.disconnect:
            server.disconnect = False
            self.close_connection = True
            return
        if self.command == "GET":
            return self.send(200, {"uid": int(self.path.split("/")[-1]), "indexUid": "books",
                                   "status": server.status, "details": {"secret": search.ADMIN}})
        gate, server.gate = server.gate, None
        uid = len(server.calls)
        if gate:
            started, release = gate
            started.set()
            release.wait(6)
        self.send(202, {"taskUid": uid, "status": "enqueued", "indexUid": "books"})

    do_POST = do_DELETE = do_GET = do_PUT = handle_api


class SearchOutbox(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        SCRATCH.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(prefix="search-outbox-", dir=SCRATCH)
        cls.addClassCleanup(tmp.cleanup)
        cls.base = Path(tmp.name)
        cls.exe = cls.base / "client"
        for module in ("orm.vel", "ormsearch.vel", "strings.vel", "support.vel", "searchOutbox.vel", "dates.vel"):
            shutil.copyfile(HERE / "starter" / module, cls.base / module)
        (cls.base / "main.vel").write_text(SOURCE)
        compile_app(cls.base, cls.exe)
        server = cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Provider)
        cls.addClassCleanup(server.server_close)
        Thread(target=server.serve_forever, daemon=True).start()
        cls.addClassCleanup(server.shutdown)
        cls.env = {"HOME": tmp.name, "TMPDIR": tmp.name, "PATH": os.environ["PATH"],
                   "VELA_ENV": "testing", "VELA_MEILI_ENDPOINT": f"http://127.0.0.1:{server.server_port}",
                   "VELA_MEILI_API_KEY": search.ADMIN}

    def setUp(self):
        self.server.calls = []
        self.server.status = "succeeded"
        self.server.gate = None
        self.server.disconnect = False
        self.path = self.base / (self._testMethodName + ".sqlite")
        self.db = sqlite3.connect(self.path, isolation_level=None)
        self.addCleanup(self.db.close)
        self.db.execute("CREATE TABLE books (id INTEGER PRIMARY KEY, title TEXT NOT NULL, "
                        "private TEXT, visible INTEGER DEFAULT 1, audience TEXT DEFAULT 'internal-tag')")

    def client(self, op, **options):
        # Every command opens the same file from a fresh process.
        return search.Search.invoke(self, op, self.path, **options)

    def rows(self):
        return self.db.execute("SELECT doc_id, revision, task_uid, failures "
                               "FROM _vx_search_outbox ORDER BY doc_id").fetchall()

    def seed(self):
        self.client("install")
        self.assertEqual(self.client("seed", VELA_MEILI_API_KEY=""), "committed")
        self.assertEqual(self.server.calls, [])
        self.assertEqual([str(row[0]) for row in self.rows()], ["1"])

    def retry(self):
        self.db.execute("UPDATE _vx_search_outbox SET available_at=0")
        return self.client("drain")

    def test_outbox_and_model_rollback_together(self):
        self.client("seed", ok=False)
        self.assertEqual(self.db.execute("SELECT * FROM books").fetchall(), [])
        self.client("install")
        self.assertIn("Declined change", self.client("undo", ok=False))
        for operation in ("ignored", "unbalanced"):
            self.client(operation, ok=False)
            self.assertEqual(self.rows(), [])
            self.assertEqual(self.db.execute("SELECT * FROM books").fetchall(), [])
        self.db.execute("CREATE TRIGGER reject_second BEFORE INSERT ON _vx_search_outbox "
                        "WHEN NEW.doc_id='2' BEGIN SELECT RAISE(ABORT, 'no room'); END")
        self.client("two", ok=False)
        self.assertEqual(self.rows(), [])
        self.assertEqual(self.db.execute("SELECT * FROM books").fetchall(), [])
        self.assertEqual(self.server.calls, [])

    def test_coalesce_scope_and_restart_through_task_ack(self):
        self.seed()
        revision = self.rows()[0][1]
        self.client("rename")
        self.client("install")
        self.assertEqual(len(self.rows()), 1)
        self.assertNotEqual(self.rows()[0][1], revision)
        queued = repr(self.db.execute("SELECT * FROM _vx_search_outbox").fetchall())
        for secret in ("only-in-sql", "internal-tag", "Draft", "Saved", "Revised", search.ADMIN, str(self.path)):
            self.assertNotIn(secret, queued)
        self.client("bounds")
        for op in ("model", "filter", "columns"):
            self.assertEqual(self.client(op), [0, 0, 0])
        self.assertEqual(self.client("drain", index="other"), [0, 0, 0])
        self.assertEqual(self.client("drain", VELA_SEARCH_PROVIDER="typesense"), [0, 0, 0])
        self.assertEqual(self.server.calls, [])
        self.assertEqual(self.client("drain"), [0, 1, 0])
        self.assertEqual(str(self.rows()[0][2]), "1")
        self.server.disconnect = True
        self.assertEqual(self.retry(), [0, 0, 1])
        self.assertEqual(str(self.rows()[0][2]), "1")
        self.server.status = "processing"
        self.assertEqual(self.retry(), [0, 1, 0])
        self.server.status = "succeeded"
        self.assertEqual(self.retry(), [1, 0, 0])
        self.assertEqual(self.rows(), [])
        self.assertEqual(self.server.calls, [
            ("POST", "/indexes/books/documents?primaryKey=id", [{"id": 1, "title": "Revised"}]),
            ("GET", "/tasks/1", None), ("GET", "/tasks/1", None), ("GET", "/tasks/1", None)])

    def test_interrupted_transfer_and_terminal_failure_retry(self):
        self.seed()
        self.server.disconnect = True
        self.assertEqual(self.client("drain"), [0, 0, 1])
        self.assertEqual(self.rows()[0][3], 1)
        for state in ("failed", "canceled"):
            self.assertEqual(self.retry(), [0, 1, 0])
            self.server.status = state
            self.assertEqual(self.retry(), [0, 0, 1])
            self.assertEqual(self.rows()[0][2], "")
        self.assertEqual(self.retry(), [0, 1, 0])
        self.server.status = "succeeded"
        self.assertEqual(self.retry(), [1, 0, 0])
        self.assertEqual(self.rows(), [])
        self.assertEqual([method for method, _, _ in self.server.calls],
                         ["POST", "POST", "GET", "POST", "GET", "POST", "GET"])

    def test_tenth_failure_parks_delivery_until_a_new_edit(self):
        self.seed()
        self.db.execute("UPDATE _vx_search_outbox SET failures=9")
        self.assertEqual(self.client("drain"), [0, 1, 0])
        self.assertEqual(self.rows()[0][3], 9)
        self.server.status = "processing"
        self.assertEqual(self.retry(), [0, 1, 0])
        self.assertEqual(self.rows()[0][3], 9)
        self.server.status = "failed"
        self.assertEqual(self.retry(), [0, 0, 1])
        self.assertEqual(self.rows()[0][3], 10)
        self.assertEqual(self.client("parked"), ["1"])
        self.assertEqual(self.retry(), [0, 0, 0])
        self.assertEqual(len(self.server.calls), 3)
        self.client("rename")
        self.assertEqual(self.rows()[0][3], 0)
        self.assertEqual(self.client("parked"), [])
        self.assertEqual(self.client("drain"), [0, 1, 0])
        self.assertEqual(self.server.calls[-1][2], [{"id": 1, "title": "Revised"}])
        self.server.status = "succeeded"
        self.assertEqual(self.retry(), [1, 0, 0])
        self.assertEqual(self.rows(), [])

    def test_debounce_moves_deadline_but_does_not_starve_a_busy_key(self):
        self.client("install")
        self.assertTrue(self.client("debounce"))
        self.assertEqual(self.server.calls, [("DELETE", "/indexes/books/documents/1", None)])
        self.assertEqual(self.db.execute("SELECT available_at, defer_until, task_uid FROM _vx_search_outbox")
                         .fetchall(), [(1700000065, 1700000120, "")])

    def test_database_read_error_never_sends_a_delete(self):
        self.seed()
        self.db.execute("ALTER TABLE books RENAME TO unavailable")
        self.assertEqual(self.client("drain"), [0, 0, 1])
        self.assertEqual(self.rows()[0][3], 1)
        self.assertEqual(self.server.calls, [])
        self.db.execute("ALTER TABLE unavailable RENAME TO books")
        self.assertEqual(self.retry(), [0, 1, 0])
        self.assertEqual(self.server.calls, [
            ("POST", "/indexes/books/documents?primaryKey=id", [{"id": 1, "title": "Saved"}])])

    def test_manual_enqueue_respects_transactions_and_drain_limit(self):
        self.client("install")
        self.db.execute("INSERT INTO books(id,title) VALUES(1,'Removed')")
        self.client("manual")
        self.assertEqual([str(row[0]) for row in self.rows()], ["1", "2"])
        self.assertEqual(self.client("one"), [0, 1, 0])
        self.assertEqual(len(self.server.calls), 1)
        self.assertIn(self.server.calls[0], [("DELETE", f"/indexes/books/documents/{i}", None) for i in (1, 2)])

    def test_worker_death_leaves_a_recoverable_lease(self):
        self.seed()
        started, release = self.server.gate = Event(), Event()
        with subprocess.Popen([self.exe, "drain", "books", self.path], cwd=self.base, env=self.env) as worker:
            try:
                self.assertTrue(started.wait(8))
                worker.kill()
                worker.wait(timeout=5)
            finally:
                release.set()
        self.assertEqual(self.client("drain"), [0, 0, 0])
        self.assertEqual(len(self.server.calls), 1)
        self.db.execute("UPDATE _vx_search_outbox SET lease_until=0")
        self.assertEqual(self.retry(), [0, 1, 0])
        self.assertEqual(self.server.calls[1], self.server.calls[0])
        self.assertEqual(self.retry(), [1, 0, 0])
        self.assertEqual(self.rows(), [])

    def test_new_visibility_supersedes_in_flight_receipt(self):
        self.seed()
        started, release = self.server.gate = Event(), Event()
        with ThreadPoolExecutor(1) as pool:
            old = pool.submit(self.client, "drain")
            try:
                self.assertTrue(started.wait(8))
                self.client("hide")
            finally:
                release.set()
            self.assertEqual(old.result(timeout=8), [0, 1, 0])
        self.assertEqual(self.rows()[0][2], "")
        self.assertEqual(self.retry(), [0, 1, 0])
        self.assertEqual(self.retry(), [1, 0, 0])
        self.assertEqual(self.rows(), [])
        self.assertEqual(self.server.calls, [
            ("POST", "/indexes/books/documents?primaryKey=id", [{"id": 1, "title": "Saved"}]),
            ("DELETE", "/indexes/books/documents/1", None), ("GET", "/tasks/2", None)])

    def test_expired_worker_cannot_overwrite_its_successors_task(self):
        self.seed()
        started, release = self.server.gate = Event(), Event()
        with ThreadPoolExecutor(1) as pool:
            old = pool.submit(self.client, "drain")
            try:
                self.assertTrue(started.wait(8))
                self.db.execute("UPDATE _vx_search_outbox SET lease_until=0")
                self.assertEqual(self.client("drain"), [0, 1, 0])
            finally:
                release.set()
            self.assertEqual(old.result(timeout=8), [0, 1, 0])
        self.assertEqual(self.rows()[0][2], "2")
        self.assertEqual(self.retry(), [1, 0, 0])
        self.assertEqual(self.server.calls[-1], ("GET", "/tasks/2", None))
