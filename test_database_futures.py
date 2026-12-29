"""One real set of driver fixtures shared with the synchronous ORM suite."""
import json
import os
from http.cookies import SimpleCookie
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from build import compile_app, supports_db_reactor
from checks import request
from cli import scaffold
from migrations import migrate
from transport import local_server
import test_orm

HERE = Path(__file__).resolve().parent
SCRATCH = HERE.parents[1] / ".build"

APP = r'''import db
import json
import orm

fn run(database: string, marker: string, slow: string) -> Result {
    empty = db.next()
    bad = db.query(database, "SELECT 1", "[1]", 1000)
    none = db.query(database, "SELECT 1", "[]", 0)
    if empty.ok || bad.ok || none.ok { return failure("Expected invalid submissions") }
    db.await(db.execute(database, "CREATE TABLE tickets(id INTEGER PRIMARY KEY, label TEXT)", "[]", 5000)?)?
    insert = "INSERT INTO tickets(id,label) VALUES (1," + marker + ")"
    print(db.await(db.execute(database, insert, "[" + json.quote(arg(4)) + "]", 5000)?)?)
    accidental = db.query(database, "UPDATE tickets SET label='wrong' WHERE id=1", "[]", 5000)?
    refused = db.await(accidental)
    if refused.ok { return failure("Write through a read connection") }
    seq = "WITH RECURSIVE seq(i) AS (SELECT 1 UNION ALL SELECT i+1 FROM seq WHERE i<192) "
    rows = db.query(database, seq + "SELECT i AS n FROM seq ORDER BY i", "[]", 5000)?
    print(db.await(rows)?)
    excess = db.query(database, seq + "SELECT a.i AS n FROM seq a CROSS JOIN seq b", "[]", 5000)?
    rejected = db.await(excess)
    if rejected.ok { return failure("Expected the row limit") }
    stored = db.query(database, "SELECT id,label FROM tickets", "[]", 5000)?
    missing = db.query(database, "SELECT label FROM tickets WHERE id=2", "[]", 5000)?
    pair = db.both(stored, missing)?
    print(pair.left)
    print(pair.right)
    sets = stringVector()
    replies = stringVector()
    push(mut sets, "[\"2\"]")
    push(mut sets, "[\"1\"]")
    push(mut sets, "[\"3\"]")
    selectId = "SELECT id AS n FROM tickets WHERE id=" + marker
    push(mut replies, "untouched")
    count = db.map(database, selectId, sets, mut replies, 2, 5000)?
    if count != 3 || replies.len != 4 || replies[0] != "untouched" { return failure("Missing batch results") }
    print(replies[1])
    print(replies[2])
    print(replies[3])
    push(mut sets, "[0]")
    failedBatch = db.map(database, selectId, sets, mut replies, 2, 5000)
    if failedBatch.ok || db.pending() != 0 || replies.len != 4 { return failure("Partial database batch") }
    sets[3] = "[]"
    badBatch = db.map(database, selectId, sets, mut replies, 2, 5000)
    if badBatch.ok || db.pending() != 0 || replies.len != 4 { return failure("Binding count mismatch") }
    taken = db.await(stored)
    dropped = db.cancel(missing)
    if taken.ok || dropped.ok { return failure("Replayed database result") }
    a = db.query(database, slow, "[]", 5000)?
    b = db.query(database, "SELECT 2 AS n", "[]", 5000)?
    stale = db.both(stored, b)
    if stale.ok || !db.live(a) || !db.live(b) { return failure("Stale ticket consumed unrelated work") }
    busy = db.map(database, selectId, sets, mut replies, 1, 2000)
    if busy.ok || !db.live(a) || !db.live(b) { return failure("Batch interrupted a pending task") }
    conflict = orm.begin(database)
    if conflict.ok { return failure("Unexpected transaction while tasks are pending") }
    db.step(0)?
    next = db.next()?
    if next.id != b.id { return failure("Slow statement blocked the second connection") }
    print(db.await(b)?)
    db.cancel(a)?
    expiry = db.query(database, slow, "[]", 20)?
    late = db.await(expiry)
    if late.ok { return failure("Expired operation succeeded") }
    failed = db.query(database, "SELECT * FROM missing_table", "[]", 5000)?
    badSql = db.await(failed)
    if badSql.ok { return failure("Expected SQL error") }
    ready = db.query(database, "SELECT 42 AS n", "[]", 5000)?
    print(db.await(ready)?)
    nulls = db.query(database, "SELECT id AS n FROM tickets WHERE label IS NULL OR CAST(" + marker + " AS CHAR) IS NULL", "[null]", 5000)?
    print(db.await(nulls)?)
    if db.pending() != 0 { return failure("Leaked a future") }
    orm.begin(database)?
    blocked = db.query(database, "SELECT 1", "[]", 100)
    if blocked.ok { return failure("Transaction leaked") }
    return orm.rollback(database)
}

fn main() {
    run(arg(1), arg(2), arg(3))?
    print(db.pending())
}
'''


REACTOR = r"""import dbReactor
import net

fn tick(mut q: Reactor, mut s: Socket, mut data: u8[], mut state: u64[], key: u64, event: u64) -> u64 {
    return net.done()
}

fn readiness(database: string, slow: string) -> Result {
    q = net.reactor()
    a = db.query(database, slow, "[]", 5000)?
    dbReactor.watch(mut q, a)?
    other = net.reactor()
    net.at(mut other, a.id, net.now(), tick)?
    wrong = dbReactor.cancel(mut other, a)
    if net.pending(other) != 1 { return failure("Cancelled another reactor's timer") }
    net.step(mut other, net.now() + 1000)?
    duplicate = dbReactor.await(a)
    if wrong.ok || duplicate.ok || !db.watching(a) { return failure("Lost the original watch") }
    conflict = db.cancel(a)
    if conflict.ok { return failure("Cancelled through wrong API") }
    net.at(mut q, 9000, net.now() + 10, tick)?
    while net.step(mut q, net.now() + 5000)? != 9000 {
        if dbReactor.ready(a) { return failure("The slow query blocked a reactor timer") }
        dbReactor.watch(mut q, a)?
    }
    dbReactor.cancel(mut q, a)?
    if net.pending(q) != 0 || db.pending() != 0 { return failure("Leaked a cancelled registration") }
    net.at(mut q, a.id, net.now(), tick)?
    invalid = dbReactor.cancel(mut q, a)
    if invalid.ok || net.pending(q) != 1 { return failure("Cancelled unrelated timer") }
    net.step(mut q, net.now() + 1000)?
    b = db.query(database, "SELECT 12 AS n", "[]", 5000)?
    rows = dbReactor.await(b)?
    return success(rows)
}

"""


class DatabaseFutures(unittest.TestCase):
    server = test_orm.Models.server
    test_postgres = test_orm.Models.test_postgres
    test_oracle_mysql = test_orm.Models.test_oracle_mysql
    test_mariadb = test_orm.Models.test_mariadb

    @classmethod
    def setUpClass(cls):
        SCRATCH.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(prefix="dbf-", dir=SCRATCH)
        cls.addClassCleanup(tmp.cleanup)
        cls.base = Path(tmp.name)
        cls.env = {"PATH": os.environ["PATH"], "TMPDIR": tmp.name, "HOME": tmp.name,
                   "LC_ALL": "C.UTF-8" if test_orm.LINUX else "C"}
        for name in ("db.vel", "orm.vel"):
            shutil.copyfile(HERE / "starter" / name, cls.base / name)
        compiler = os.environ.get("VELA_WEB_COMPILER") or HERE.parents[1] / "vela"
        cls.watch = supports_db_reactor(compiler)
        source = APP
        if cls.watch:
            shutil.copyfile(HERE / "reactor/dbReactor.vel", cls.base / "dbReactor.vel")
            source = REACTOR + APP.replace("fn main() {", "fn main() {\n    print(readiness(arg(1), arg(3))?)")
            source = source.replace("import db\nimport json\nimport orm", "")
            source = "import db\nimport json\nimport orm\n" + source
        (cls.base / "main.vel").write_text(source)
        cls.exe = cls.base / "futures"
        compile_app(cls.base, cls.exe)

    def test_sqlite(self):
        self.verify_database(self.base / "async.db")

    def verify_database(self, database):
        slow = ("WITH RECURSIVE seq(i) AS (SELECT 1 UNION ALL SELECT i+1 FROM seq WHERE i<50000000)"
                " SELECT sum(i) FROM seq")
        marker = "?"
        if str(database).startswith("postgres"):
            slow = "SELECT pg_sleep(4)"
            marker = "$1"
        elif str(database).startswith("mysql"):
            slow = "SELECT SLEEP(4)"
        if self.watch and isinstance(database, Path):
            database.touch()
        label = "Pico ' ☀ " * 120
        proc = subprocess.run([self.exe, database, marker, slow, label], cwd=self.base, timeout=30,
                              env=self.env, capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stdout[-200:] + proc.stderr[-500:])
        rows = [json.loads(s) for s in proc.stdout.splitlines()]
        if self.watch:
            self.assertEqual(rows.pop(0), [{"n": 12}])
        self.assertEqual(rows,
                         [1, [{"n": i} for i in range(1, 193)],
                          [{"id": 1, "label": label}], [], [], [{"n": 1}], [],
                          [{"n": 2}], [{"n": 42}], [{"n": 1}], 0])


HANDLER = r'''import db
import web

fn main() {
    r = web.request()
    if r.path == "/abandon" {
        for i in 0..8 {
            db.query(r.database, "SELECT 1 AS n", "[]", 5000)?
        }
        over = db.query(r.database, "SELECT 1", "[]", 5000)
        if over.ok { fail("Ninth operation accepted") }
        web.send(web.data(200, text(db.pending())))
        return
    }
    if db.pending() != 0 { fail("The previous request left database work behind") }
    a = db.query(r.database, "SELECT label FROM labels WHERE id=?", "[\"1\"]", 5000)?
    b = db.query(r.database, "SELECT count(*) AS n FROM labels", "[]", 5000)?
    pair = db.both(a, b)?
    web.send(web.data(200, "[" + pair.left + "," + pair.right + "]"))
}
'''


class DatabaseHandler(unittest.TestCase):
    def test_reused_workers_drop_unclaimed_tickets(self):
        import sqlite3
        from unittest.mock import patch
        SCRATCH.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=SCRATCH) as tmp:
            app = Path(tmp) / "notes"
            scaffold(app, quiet=True)
            (app / "main.vel").write_text(HANDLER)
            file = app / "storage/app.sqlite3"
            migrate(app, file)
            with sqlite3.connect(file) as con:
                con.execute("CREATE TABLE labels (id INTEGER, label TEXT)")
                con.execute("INSERT INTO labels VALUES(1,'ready')")
            con.close()
            compile_app(app, app / "server")
            env = {k: v for k, v in os.environ.items() if not k.startswith("VELA_")}
            env.update(VELA_WORKERS="1", VELA_ENV="testing")
            with patch.dict(os.environ, env, clear=True), local_server(app, app / "server", file) as host:
                for path, want in (("/abandon", 8), ("/read", [[{"label": "ready"}], [{"n": 1}]])):
                    reply, body = request(host, SimpleCookie(), "GET", path)
                    self.assertEqual(reply.status, 200)
                    self.assertEqual(json.loads(body), want)
