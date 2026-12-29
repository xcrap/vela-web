"""Atomic asynchronous model writes with known search IDs and a local search worker."""

from http.server import ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile
from threading import Thread
import unittest

from build import HERE, SCRATCH, compile_app
from test_orm_search import ADMIN
from test_orm_search_outbox import Provider


APP = r'''import db
import orm
import ormAsync
import ormBatch
import ormSearchBatch
import ormsearch

fn invalid(scope: orm.Query, wide: string) -> Result {
    batch = ormBatch.start(scope.database)
    other = ormBatch.start("other.sqlite")
    mixed = ormSearchBatch.enqueue(other, scope, "books", "id", "[1]")
    missing = ormSearchBatch.enqueue(batch, scope, "books", "title", "[1]")
    paged = ormSearchBatch.enqueue(batch, orm.page(scope, 1, 1), "books", "id", "[1]")
    if mixed.ok || missing.ok || paged.ok { return failure("Accepted a bad search scope") }
    inputs = stringVector()
    push(mut inputs, "[]")
    push(mut inputs, "[1,\"1\"]")
    push(mut inputs, "[1,2,1]")
    push(mut inputs, "[\"bad/id\"]")
    push(mut inputs, "[true]")
    push(mut inputs, "[1,")
    push(mut inputs, wide)
    for ids in inputs {
        attempt = ormSearchBatch.enqueue(batch, scope, "books", "id", ids)
        if attempt.ok { return failure("Accepted invalid search IDs") }
    }
    for i in 0..63 { batch = ormBatch.count(batch, scope)? }
    overflow = ormSearchBatch.enqueue(batch, scope, "books", "id", "[1,2,3,4,5,6,7,8,9,10,11,12,13,14,15,16,17]")
    if overflow.ok || db.pending() != 0 { return failure("Exceeded the transaction budget") }
    return success("true")
}

fn run(path: string, op: string, ids: string) -> Result {
    books = orm.table(path, "books")
    scope = orm.where(books, "visible", "1")
    columns = "id, title"
    if op == "install" {
        ormsearch.install(path)?
        return success("true")
    }
    if op == "invalid" { return invalid(scope, ids) }
    if op == "drain" {
        report = ormsearch.drain(scope, "books", columns, 10)?
        return success("[" + text(report.succeeded) + "," + text(report.pending) + "," + text(report.failed) + "]")
    }
    orm.observe(path, "books")?
    one = orm.where(books, "id", "1")
    edits = ormBatch.update(ormBatch.start(path), one, "{\"title\":\"Revised\"}")?
    batch = ormSearchBatch.enqueue(edits, scope, "books", columns, ids)?
    if op == "conflict" {
        batch = ormBatch.insert(batch, "books", "{\"id\":1,\"title\":\"Conflict\"}")?
    }
    ticket = ormAsync.transaction(batch, 10000)?
    result = "null"
    if op == "cancel" {
        db.cancel(ticket)?
    } else {
        reply = db.await(ticket)
        if op == "save" {
            if !reply.ok { return failure(reply.error) }
            result = reply.value
        } else if reply.ok {
            return failure("Committed a failed transaction")
        }
    }
    again = db.await(ticket)
    if again.ok || db.pending() != 0 { return failure("Transaction ticket was not consumed once") }
    return success("[" + result + "," + orm.events(path)? + "]")
}

fn main() {
    print(run(arg(1), arg(2), arg(3))?)
}
'''


class SearchBatch(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        SCRATCH.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(prefix="search-batch-", dir=SCRATCH)
        cls.addClassCleanup(tmp.cleanup)
        cls.base = Path(tmp.name)
        cls.exe = cls.base / "client"
        for module in ("db", "orm", "ormAsync", "ormBatch", "ormSearchBatch", "ormsearch",
                       "searchOutbox", "strings", "support"):
            name = module + ".vel"
            shutil.copyfile(HERE / "starter" / name, cls.base / name)
        (cls.base / "main.vel").write_text(APP)
        compile_app(cls.base, cls.exe)
        cls.env = {"HOME": tmp.name, "TMPDIR": tmp.name, "PATH": os.environ["PATH"], "VELA_ENV": "testing"}
        cls.template = cls.base / "template.sqlite"
        subprocess.run([cls.exe, cls.template, "install", ""], cwd=cls.base, env=cls.env,
                       capture_output=True, timeout=15, check=True)

    def setUp(self):
        self.path = self.base / (self._testMethodName + ".sqlite")
        shutil.copyfile(self.template, self.path)
        self.db = sqlite3.connect(self.path, isolation_level=None)
        self.addCleanup(self.db.close)
        self.db.execute("CREATE TABLE books (id INTEGER PRIMARY KEY, title TEXT, visible INTEGER)")
        self.db.execute("INSERT INTO books VALUES(1, 'Draft', 1)")

    def client(self, op, ids=(1,), **env):
        run = subprocess.run([self.exe, self.path, op, json.dumps(ids)], cwd=self.base, timeout=20,
                             env=dict(self.env, **env), capture_output=True, text=True)
        self.assertEqual(run.returncode, 0, run.stderr)
        return json.loads(run.stdout)

    def unchanged(self):
        self.assertEqual(self.db.execute("SELECT title FROM books").fetchall(), [("Draft",)])
        self.assertEqual(self.db.execute("SELECT * FROM _vx_search_outbox").fetchall(), [])

    def test_validate_before_dispatch(self):
        self.assertTrue(self.client("invalid", list(range(1, 102))))
        self.unchanged()

    def test_commit_and_drain_from_another_process(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), Provider)
        self.addCleanup(server.server_close)
        server.calls, server.status, server.gate, server.disconnect = [], "succeeded", None, False
        Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        worker = {"VELA_MEILI_ENDPOINT": f"http://127.0.0.1:{server.server_port}", "VELA_MEILI_API_KEY": ADMIN}
        results, events = self.client("save", [1, "removed-key"], **worker)
        self.assertEqual(results, [1, 2])
        self.assertEqual(events, [{"model": "books", "event": "updated", "operation": "update",
                                   "affected": 1, "id": "1"}])
        self.assertEqual(server.calls, [])
        self.assertEqual(self.client("drain", **worker), [0, 2, 0])
        self.assertCountEqual(server.calls, [
            ("POST", "/indexes/books/documents?primaryKey=id", [{"id": 1, "title": "Revised"}]),
            ("DELETE", "/indexes/books/documents/removed-key", None)])
        self.db.execute("UPDATE _vx_search_outbox SET available_at=0")
        self.assertEqual(self.client("drain", **worker), [2, 0, 0])
        self.assertEqual(self.db.execute("SELECT * FROM _vx_search_outbox").fetchall(), [])

    def test_batch_limit_and_repair_of_leased_key(self):
        results, _ = self.client("save", list(range(1, 101)))
        self.assertEqual(results, [1] + [16] * 6 + [4])
        self.assertEqual(self.db.execute("SELECT count(*) FROM _vx_search_outbox").fetchone(), (100,))
        row = " FROM _vx_search_outbox WHERE doc_id='1'"
        before = self.db.execute("SELECT revision" + row).fetchone()
        self.db.execute("UPDATE _vx_search_outbox SET task_uid='73', failures=10, defer_until=123, "
                        "lease='owner', lease_until=456 WHERE doc_id='1'")
        self.client("save", ["1"])
        self.assertNotEqual(self.db.execute("SELECT revision" + row).fetchone(), before)
        self.assertEqual(self.db.execute("SELECT task_uid,failures,defer_until,lease,lease_until" + row).fetchall(),
                         [("", 0, 0, "owner", 456)])

    def test_second_outbox_step_failure_rolls_back_first_step_and_model(self):
        self.db.execute("CREATE TRIGGER reject BEFORE INSERT ON _vx_search_outbox "
                        "WHEN NEW.doc_id='17' BEGIN SELECT RAISE(ABORT,'no room'); END")
        self.assertEqual(self.client("reject", list(range(1, 18))), [None, []])
        self.unchanged()

    def test_later_model_failure_rolls_back_repairs(self):
        self.assertEqual(self.client("conflict"), [None, []])
        self.unchanged()

    def test_cancel_before_write_lock_is_available(self):
        self.db.execute("BEGIN IMMEDIATE")
        try:
            self.assertEqual(self.client("cancel"), [None, []])
        finally:
            self.db.rollback()
        self.unchanged()


if __name__ == "__main__":
    unittest.main()
