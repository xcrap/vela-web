"""Use distinguishable writer and replica files. No server or network required."""

import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile
import unittest

from build import HERE, SCRATCH, compile_app

APP = r'''import orm
import ormConnections
import json

fn show(path: string) -> Result {
    print(json.getString(orm.find(path, "items", "1")?, "name")?)
    return success("")
}

fn reject(result: Result) {
    if result.ok { fail("unexpected success") }
}

fn main() {
    writer = arg(1)
    reader = arg(2)
    op = arg(3)
    if op == "late" {
        orm.update(orm.where(orm.table(writer, "items"), "id", "1"), "{\"name\":\"new\"}")?
        reject(ormConnections.replica(writer, reader))
        show(writer)?
        return
    }
    if op == "bad" {
        reject(ormConnections.pool(0))
        reject(ormConnections.pool(17))
        reject(ormConnections.replicas(writer, "[]", true))
        reject(ormConnections.replicas(writer, "[null]", true))
        reject(ormConnections.replica(writer, writer))
        reject(ormConnections.replica(writer, "postgres://localhost/example"))
        reject(ormConnections.useWriter(writer))
        ormConnections.pool(1)?
        reject(ormConnections.replica(writer, reader))
        show(writer)?
        return
    }
    if op == "pool" {
        ormConnections.pool(2)?
        orm.schema(writer, "CREATE TABLE temp.saved (id INTEGER PRIMARY KEY)")?
        show(reader)?
        print(orm.count(orm.table(writer, "saved"))?)
        ormConnections.pool(1)?
        show(reader)?
        reject(orm.count(orm.table(writer, "saved")))
        return
    }
    if op == "stale" {
        ormConnections.replicas(writer, "[" + json.quote(reader) + "]", false)?
    } else {
        ormConnections.replica(writer, reader)?
    }
    reject(ormConnections.replica(writer, reader))
    reject(ormConnections.pool(1))
    show(writer)?
    orm.begin(writer)?
    reject(ormConnections.pool(3))
    reject(orm.find(reader, "items", "1"))
    show(writer)?
    orm.rollback(writer)?
    show(writer)?
    orm.update(orm.where(orm.table(writer, "items"), "id", "1"), "{\"name\":\"saved\"}")?
    show(writer)?
    ormConnections.useWriter(writer)?
    show(writer)?
}
'''


class Connections(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        SCRATCH.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(dir=SCRATCH)
        cls.addClassCleanup(tmp.cleanup)
        cls.app = Path(tmp.name)
        cls.exe = cls.app / "client"
        for name in ("orm.vel", "ormConnections.vel"):
            shutil.copyfile(HERE / "starter" / name, cls.app / name)
        (cls.app / "main.vel").write_text(APP)
        compile_app(cls.app, cls.exe)

    def invoke(self, op):
        paths = []
        for source in ("writer", "reader"):
            path = self.app / (op + source + ".db")
            paths.append(path)
            db = sqlite3.connect(path, isolation_level=None)
            self.addCleanup(db.close)
            db.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, name TEXT)")
            db.execute("INSERT INTO items VALUES (1, ?)", (source,))
        result = subprocess.run([self.exe, *paths, op], cwd=self.app, capture_output=True,
                                text=True, timeout=15, env={"PATH": os.environ["PATH"], "VELA_ENV": "testing"})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(db.execute("SELECT name FROM items").fetchone(), ("reader",))
        return result.stdout.splitlines()

    def test_reads_use_replica_until_write_and_transaction_uses_writer(self):
        self.assertEqual(self.invoke("sticky"), ["reader", "writer", "reader", "saved", "saved"])

    def test_opt_out_and_force_writer(self):
        self.assertEqual(self.invoke("stale"), ["reader", "writer", "reader", "reader", "saved"])

    def test_invalid_configuration_leaves_writer_available(self):
        self.assertEqual(self.invoke("bad"), ["writer"])

    def test_late_registration_cannot_hide_a_write(self):
        self.assertEqual(self.invoke("late"), ["new"])

    def test_pool_reuses_then_evicts_the_idle_session(self):
        self.assertEqual(self.invoke("pool"), ["reader", "0", "reader"])
