"""Cancellable, pull-based iteration over asynchronous keyset pages."""

import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile
import unittest

from build import HERE, SCRATCH, compile_app

APP = r'''import db
import json
import orm
import ormAsync
import ormConnections
import ormStream

fn main() {
    path = arg(1)
    op = arg(2)
    query = orm.table(path, "items")
    if op == "cancel" {
        first = ormStream.start(query, 2, false, 5000)?
        ormStream.cancel(first)?
        result = ormStream.poll(first)
        if result.ok { fail("Expired ticket was usable") }
        second = ormStream.start(query, 2, false, 5000)?
        page = ormStream.advance(second, true)?
        ormStream.cancel(page)?
        if db.pending() != 0 { fail("Leaked a cancelled stream") }
        return
    }
    if op == "close" {
        ormConnections.replica(path, arg(3))?
        page = ormStream.next(ormStream.start(query, 2, false, 5000)?)?
        print(json.get(page.row, "id")?)
        closed = ormStream.next(ormStream.close(page)?)?
        if !closed.done || closed.row != "" || db.pending() != 0 { fail("Leaked a closed stream") }
        return
    }
    if op == "invalid" {
        result = ormStream.start(query, 0, false, 5000)
        if result.ok { fail("Bad size") }
        result = ormStream.start(orm.orderBy(query, "id", false), 2, false, 5000)
        if result.ok { fail("Order") }
        result = ormStream.start(query, 1, false, 0)
        if result.ok { fail("Bad deadline") }
        broken = ormStream.start(orm.table(path, "missing"), 2, false, 5000)?
        result = ormStream.next(broken)
        if result.ok || db.pending() != 0 { fail("Expected a consumed failure") }
        return
    }
    if op == "replica" {
        ormConnections.replica(path, arg(3))?
        print(db.await(ormAsync.count(query, 5000)?)?)
        print(db.await(db.query(path, "SELECT COUNT(*) AS n FROM items", "[]", 5000)?)?)
        db.await(ormAsync.insert(path, "items", "{\"id\":12}", 5000)?)?
        print(db.await(ormAsync.count(query, 5000)?)?)
        return
    }
    if op == "empty" { query = orm.where(query, "id", "999") }
    back = op == "back"
    sibling = ormAsync.count(query, 5000)?
    stream = ormStream.start(query, 2, back, 10000)?
    inserted = false
    while !stream.done {
        if back { stream = ormStream.next(stream)? }
        else { stream = ormStream.poll(stream)? }
        if stream.row != "" {
            print(json.get(stream.row, "id")?)
            if !inserted {
                orm.insert(path, "items", "{\"id\":10}")?
                orm.insert(path, "items", "{\"id\":-1}")?
                inserted = true
            }
        }
    }
    db.await(sibling)?
    if db.pending() != 0 { fail("Leaked a stream") }
}
'''


class RowStream(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        SCRATCH.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(dir=SCRATCH)
        cls.addClassCleanup(tmp.cleanup)
        cls.base = Path(tmp.name)
        cls.exe = cls.base / "stream"
        for module in ("db", "orm", "ormBatch", "ormAsync", "ormStream", "ormConnections"):
            name = module + ".vel"
            shutil.copyfile(HERE / "starter" / name, cls.base / name)
        (cls.base / "main.vel").write_text(APP)
        compile_app(cls.base, cls.exe)

    def invoke(self, op):
        paths = []
        for source, ids in (("primary", [1, 3, 5, 6, 8]), ("replica", [11])):
            path = self.base / (op + source + ".db")
            paths.append(path)
            db = sqlite3.connect(path, isolation_level=None)
            self.addCleanup(db.close)
            db.execute("CREATE TABLE items (id INTEGER PRIMARY KEY)")
            db.executemany("INSERT INTO items VALUES (?)", [(i,) for i in ids])
        result = subprocess.run([self.exe, paths[0], op, paths[1]], cwd=self.base, timeout=30,
                                env={"PATH": os.environ["PATH"], "HOME": str(self.base), "TMPDIR": str(self.base)},
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.splitlines()

    def test_nonblocking_poll_with_unconsumed_sibling(self):
        self.assertEqual(self.invoke("forward"), ["1", "3", "5", "6", "8"])

    def test_wait_for_one_row_in_reverse_order(self):
        self.assertEqual(self.invoke("back"), ["8", "6", "5", "3", "1"])

    def test_close_buffered_page_and_pin_stream_to_writer(self):
        self.assertEqual(self.invoke("close"), ["1"])

    def test_empty(self):
        self.assertEqual(self.invoke("empty"), [])

    def test_cancel_boundary_and_page(self):
        self.assertEqual(self.invoke("cancel"), [])

    def test_bad_arguments_and_query_error(self):
        self.assertEqual(self.invoke("invalid"), [])

    def test_replica_and_sticky_model_futures(self):
        import json
        counts = self.invoke("replica")
        self.assertEqual([json.loads(s) for s in counts], [1, [{"n": 1}], 6])
