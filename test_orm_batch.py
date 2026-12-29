"""Transactional model futures, lookup writes and pivot changes on each real driver."""

import json
import os
from pathlib import Path
import shutil
import sqlite3
import time
import subprocess
import tempfile
import unittest

from build import HERE, SCRATCH, compile_app
import test_orm


APP = r'''import db
import net
import orm
import ormAsync
import ormBatch

fn batches(path: string) -> Result {
    orm.schema(path, "CREATE TABLE writers (id INTEGER PRIMARY KEY, label VARCHAR(100) UNIQUE, score INTEGER)")?
    orm.insert(path, "writers", "{\"id\":1,\"label\":\"initial\",\"score\":3}")?
    orm.observe(path, "writers")?
    writers = orm.table(path, "writers")
    one = orm.where(writers, "id", "1")
    steps = ormBatch.start(path)
    steps = ormBatch.increment(steps, one, "score", 2)?
    steps = ormBatch.update(steps, one, "{\"label\":\"Pico ' ☀\"}")?
    steps = ormBatch.insert(steps, "writers", "{\"id\":2,\"label\":\"Faial\",\"score\":4}")?
    steps = ormBatch.first(steps, one)?
    other = orm.where(orm.table("other.sqlite3", "writers"), "id", "1")
    read = ormBatch.first(steps, other)
    write = ormBatch.update(steps, other, "{\"score\":20}")
    if read.ok || write.ok { return failure("Mixed databases in a single batch") }
    print(db.await(ormAsync.transaction(steps, 5000)?)?)
    print(orm.events(path)?)

    broken = ormBatch.start(path)
    broken = ormBatch.increment(broken, one, "score", 10)?
    broken = ormBatch.insert(broken, "writers", "{\"id\":3,\"label\":\"Flores\",\"score\":7}")?
    broken = ormBatch.insert(broken, "writers", "{\"id\":3,\"label\":\"Corvo\",\"score\":8}")?
    conflict = db.await(ormAsync.transaction(broken, 5000)?)
    if conflict.ok { return failure("A conflicting insert committed") }
    print(orm.events(path)?)
    print(orm.all(orm.orderBy(writers, "id", false))?)
    return success("")
}

fn lookups(path: string) -> Result {
    key = "D'Água"
    print(db.await(ormAsync.firstOrCreate(path, "writers", "label", key, "{\"id\":3,\"score\":6}", 5000)?)?)
    print(db.await(ormAsync.firstOrCreate(path, "writers", "label", key, "{\"id\":4,\"score\":9}", 5000)?)?)
    print(db.await(ormAsync.updateOrCreate(path, "writers", "label", key, "{\"score\":8}", 5000)?)?)
    print(db.await(ormAsync.updateOrCreate(path, "writers", "label", "Terra", "{\"id\":4,\"score\":2}", 5000)?)?)
    print(orm.events(path)?)
    return success("")
}

fn links(path: string) -> Result {
    orm.schema(path, "CREATE TABLE topics (id INTEGER PRIMARY KEY)")?
    orm.schema(path, "CREATE TABLE writer_topic (writer_id INTEGER, topic_id INTEGER, PRIMARY KEY(writer_id,topic_id))")?
    orm.insertMany(path, "topics", "[{\"id\":1},{\"id\":2},{\"id\":3}]")?
    orm.observe(path, "writer_topic")?
    rel = orm.manyToMany("topics", "writer_topic", "writer_id", "topic_id")
    target = orm.link(path, "writers", "1", rel)
    print(db.await(ormAsync.attach(target, "[1,2]", 5000)?)?)
    print(db.await(ormAsync.related(target, 5000)?)?)
    missing = db.await(ormAsync.sync(target, "[3,99]", 5000)?)
    if missing.ok { return failure("Accepted a missing related row") }
    print(db.await(ormAsync.related(target, 5000)?)?)
    print(db.await(ormAsync.toggle(target, "[2,3]", 5000)?)?)
    print(db.await(ormAsync.sync(target, "[2,3]", 5000)?)?)
    print(db.await(ormAsync.detach(target, "[3]", 5000)?)?)
    print(db.await(ormAsync.related(target, 5000)?)?)
    print(orm.events(path)?)
    return success("")
}

fn tick(mut q: Reactor, mut s: Socket, mut data: u8[], mut state: u64[], key: u64, event: u64) -> u64 {
    return net.done()
}

fn expired(path: string, marker: string) -> Result {
    one = orm.where(orm.table(path, "scores"), "id", "1")
    batch = ormBatch.increment(ormBatch.start(path), one, "score", 10)?
    ticket = ormAsync.transaction(batch, 150)?
    writeFile(marker, "sent")?
    // The parent is busy elsewhere while the worker waits on a lock.
    q = net.reactor()
    net.at(mut q, 1, net.now() + 700, tick)?
    net.step(mut q, net.now() + 1500)?
    late = db.await(ticket)
    if late.ok || db.pending() != 0 { return failure("Expected expiration") }
    return success(orm.value(one, "score")?)
}

fn capacity(path: string) -> Result {
    orm.schema(path, "CREATE TABLE scores (id INTEGER PRIMARY KEY, score INTEGER)")?
    orm.insert(path, "scores", "{\"id\":1,\"score\":0}")?
    one = orm.where(orm.table(path, "scores"), "id", "1")
    orm.observe(path, "scores")?
    orm.begin(path)?
    for i in 0..1024 { orm.increment(one, "score", 1)? }
    orm.commit(path)?
    read = ormBatch.first(ormBatch.start(path), one)?
    rows = db.await(ormAsync.transaction(read, 5000)?)?
    blocked = ormAsync.increment(one, "score", 1, 5000)
    if blocked.ok || db.pending() != 0 { return failure("Observer capacity exceeded") }
    return success(rows)
}

fn main() {
    if arg(2) == "capacity" {
        print(capacity(arg(1))?)
        return
    }
    if arg(2) != "" {
        print(expired(arg(1), arg(2))?)
        return
    }
    batches(arg(1))?
    lookups(arg(1))?
    links(arg(1))?
    print(db.pending())
}
'''


class BatchModels(unittest.TestCase):
    server = test_orm.Models.server
    test_postgres = test_orm.Models.test_postgres
    test_oracle_mysql = test_orm.Models.test_oracle_mysql
    test_mariadb = test_orm.Models.test_mariadb

    @classmethod
    def setUpClass(cls):
        SCRATCH.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(prefix="batch-", dir=SCRATCH)
        cls.addClassCleanup(tmp.cleanup)
        cls.base = Path(tmp.name)
        cls.env = {"PATH": os.environ["PATH"], "TMPDIR": tmp.name, "HOME": tmp.name,
                   "LC_ALL": "C.UTF-8" if test_orm.LINUX else "C"}
        for name in ("db.vel", "orm.vel", "ormAsync.vel", "ormBatch.vel"):
            shutil.copyfile(HERE / "starter" / name, cls.base / name)
        (cls.base / "main.vel").write_text(APP)
        cls.exe = cls.base / "models"
        compile_app(cls.base, cls.exe)

    def test_waiting_worker_checks_deadline_before_committing(self):
        path = self.base / "locked.db"
        marker = self.base / "started"
        conn = sqlite3.connect(path)
        self.addCleanup(conn.close)
        conn.execute("CREATE TABLE scores (id INTEGER PRIMARY KEY, score INTEGER)")
        conn.execute("INSERT INTO scores VALUES (1, 3)")
        conn.commit()
        conn.execute("BEGIN IMMEDIATE")
        with subprocess.Popen([self.exe, path, marker], cwd=self.base, env=self.env, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, text=True) as worker:
            until = time.monotonic() + 5
            while not marker.exists() and worker.poll() is None and time.monotonic() < until:
                time.sleep(0.01)
            time.sleep(0.3)
            conn.commit()
            out, err = worker.communicate(timeout=10)
        self.assertTrue(marker.exists(), err)
        self.assertEqual(worker.returncode, 0, err)
        self.assertEqual(out.strip(), "3")

    def test_full_observer_queue_allows_reads(self):
        run = subprocess.run([self.exe, self.base / "capacity.db", "capacity"], cwd=self.base, timeout=30,
                             env=self.env, capture_output=True, text=True)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(json.loads(run.stdout), [{"id": 1, "score": 1024}])

    def test_sqlite(self):
        self.verify_database(self.base / "writers.sqlite3")

    def verify_database(self, database):
        run = subprocess.run([self.exe, database], cwd=self.base, timeout=30, env=self.env,
                             capture_output=True, encoding="utf-8")
        self.assertEqual(run.returncode, 0, run.stderr[-500:] + run.stdout[-1200:])
        rows = iter(json.loads(line) for line in run.stdout.splitlines())
        first = {"id": 1, "label": "Pico ' ☀", "score": 5}
        self.assertEqual(next(rows), [1, 1, 1, first])
        event = {"model": "writers", "event": "updated", "operation": "increment", "affected": 1, "id": "1"}
        self.assertEqual(next(rows), [event, dict(event, operation="update"),
                                      dict(event, event="created", operation="insert", id=2)])
        self.assertEqual(next(rows), [], "Rolled-back mutations emitted events")
        self.assertEqual(next(rows), [first, {"id": 2, "label": "Faial", "score": 4}])

        created = {"id": 3, "label": "D'Água", "score": 6}
        self.assertEqual(next(rows), created)
        self.assertEqual(next(rows), created, "firstOrCreate overwrote an existing match")
        self.assertEqual(next(rows), dict(created, score=8))
        self.assertEqual(next(rows), {"id": 4, "label": "Terra", "score": 2})
        self.assertEqual([(e["model"], e["event"], e["affected"]) for e in next(rows)],
                         [("writers", "created", 1), ("writers", "updated", 1), ("writers", "created", 1)])

        self.assertEqual(next(rows), {"attached": [1, 2], "detached": []})
        original = [{"id": 1}, {"id": 2}]
        self.assertEqual(next(rows), original)
        self.assertEqual(next(rows), original, "Failed sync changed the pivot")
        self.assertEqual(next(rows), {"attached": [3], "detached": [2]})
        self.assertEqual(next(rows), {"attached": [2], "detached": [1]})
        self.assertEqual(next(rows), {"attached": [], "detached": [3]})
        self.assertEqual(next(rows), [{"id": 2}])
        self.assertEqual([(e["model"], e["operation"], e["affected"]) for e in next(rows)],
                         [("writer_topic", operation, count) for operation, count in
                          [("insertMany", 2), ("delete", 1), ("insertMany", 1),
                           ("delete", 1), ("insertMany", 1), ("delete", 1)]])
        self.assertEqual(list(rows), [0], "Unconsumed database future")


if __name__ == "__main__":
    unittest.main()
