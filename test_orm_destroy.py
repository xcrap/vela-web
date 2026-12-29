"""Scoped single-model hooks, savepoint rollback and durable search capture."""

import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile
import unittest

from build import HERE, SCRATCH, compile_app


APP = r'''import json
import orm
import ormHooks
import ormsearch

fn title(draft: string) -> Result {
    name = json.getString(draft, "title")?
    return success("{\"id\":7,\"tenant\":\"red\",\"title\":" + json.quote("New " + name) + "}")
}

fn guard(path: string, row: string) -> Result {
    id = json.raw(row, "id")?
    orm.insert(path, "audit", "{\"book\":" + id + "}")?
    if json.get(row, "locked")? == "1" { return failure("Locked book") }
    return success("")
}

fn checked(scope: orm.Query, ids: string) -> Result {
    path = scope.database
    return ormHooks.destroyWith(scope, ids, fn[path](row) { return guard(path, row) })
}

fn invalid(scope: orm.Query, many: string) -> Result {
    lists = stringVector()
    push(mut lists, many)
    push(mut lists, "[1,\"1\"]")
    push(mut lists, "[1,null]")
    push(mut lists, "[1,2.0]")
    push(mut lists, "[1,true]")
    push(mut lists, "[1,{}]")
    push(mut lists, "[1,\"\"]")
    push(mut lists, "[1,")
    push(mut lists, "[]")
    push(mut lists, "{\"id\":1}")
    push(mut lists, "[\"01\"]")
    for ids in lists {
        rejected = ormHooks.destroy(scope, ids)
        if rejected.ok { return failure("Accepted invalid IDs") }
    }
    part = ormHooks.destroy(orm.page(scope, 1, 2), "[1]")
    sorted = ormHooks.destroy(orm.orderBy(scope, "id", true), "[1]")
    if part.ok || sorted.ok { return failure("Accepted an ordered or paged scope") }
    ordered = orm.orderBy(scope, "id", false)
    all = orm.orderBy(orm.table(scope.database, "books"), "id", false)
    zero = ormHooks.deleteFirst(ordered, 0, fn[](row) { return success("") })
    large = ormHooks.deleteFirst(ordered, 101, fn[](row) { return success("") })
    unsafe = ormHooks.deleteFirst(all, 1, fn[](row) { return success("") })
    unranked = ormHooks.updateFirst(scope, 1, "{}", fn[](row, fields) { return success(fields) })
    if zero.ok || large.ok || unsafe.ok || unranked.ok { return failure("Accepted an unsafe limit") }
    return success("valid")
}

fn ignored(path: string) -> Result {
    scope = orm.where(orm.table(path, "books"), "tenant", "red")
    attempt = ormHooks.delete(scope, "1", fn[path](row) {
        guard(path, row)?
        conflict = orm.insert(path, "books", "{\"id\":1,\"title\":\"Conflict\"}")
        if conflict.ok { return failure("Expected a duplicate key") }
        return success("")
    })
    if attempt.ok { return failure("Ignored a failed statement") }
    return orm.update(orm.where(scope, "id", "4"), "{\"title\":\"Recovered\"}")
}

fn change(path: string, op: string, ids: string) -> Result {
    scope = orm.where(orm.table(path, "books"), "tenant", "red")
    if op == "invalid" { return invalid(scope, ids) }
    if op == "ignored-nested" { return ignored(path) }
    if op == "ordered-delete" || op == "ordered-veto" {
        column = "locked"
        if op == "ordered-veto" { column = "id" }
        return ormHooks.deleteFirst(orm.orderBy(scope, column, false), 2, fn[path](row) { return guard(path, row) })
    }
    if op == "ordered-update" {
        return ormHooks.updateFirst(orm.orderBy(scope, "title", false), 2, "{\"title\":\"A\"}",
            fn[path](row, fields) {
                guard(path, row)?
                return success(fields)
            })
    }
    if op == "plain" { return ormHooks.destroy(scope, ids) }
    if op == "checked" { return checked(scope, ids) }
    if op == "recover" {
        veto = checked(scope, "[1,2]")
        if veto.ok || veto.error != "Locked book" { return failure("Lost veto") }
        return ormHooks.delete(scope, "4", fn[path](row) { return guard(path, row) })
    }
    if op == "create" {
        ormHooks.create(path, "books", "{\"title\":\"Edition\"}", title)?
        return ormHooks.update(scope, "7", "{\"suffix\":\" II\"}", fn[](row, changes) {
            value = json.getString(row, "title")? + json.getString(changes, "suffix")?
            return success("{\"title\":" + json.quote(value) + "}")
        })
    }
    if op == "outside" {
        return ormHooks.update(scope, "3", "{\"title\":\"Bad\"}", fn[](row, fields) {
            return failure("Out-of-scope update reached hook")
        })
    }
    if op == "veto-create" {
        return ormHooks.create(path, "books", "{}", fn[path](fields) {
            orm.insert(path, "audit", "{\"book\":7}")?
            return failure("Rejected draft")
        })
    }
    if op == "moved" {
        return ormHooks.delete(scope, "1", fn[path](row) {
            one = orm.where(orm.table(path, "books"), "id", "1")
            return orm.update(one, "{\"tenant\":\"blue\"}")
        })
    }
    return ormHooks.update(scope, "1", "{\"title\":\"Proposed\"}", fn[path, op](row, changes) {
        guard(path, row)?
        if op == "veto-update" { return failure("Rejected update") }
        if op == "rename" { return success("{\"_RoWiD_\":8}") }
        return success("[]")
    })
}

fn main() {
    path = arg(1)
    op = arg(2)
    ids = arg(3)
    ormsearch.install(path)?
    orm.observe(path, "books")?
    if op == "ignored-root" {
        print(json.quote(ignored(path)?))
        print(orm.events(path)?)
        return
    }
    visible = orm.where(orm.table(path, "books"), "tenant", "red")
    result = ormsearch.durable(visible, "books", "id, title", fn[op, ids](db) {
        return change(db, op, ids)
    })
    if result.ok { print(json.quote(result.value)) }
    else { print(json.quote(result.error)) }
    print(orm.events(path)?)
}
'''


class ModelHooks(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        SCRATCH.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(prefix="orm-hooks-", dir=SCRATCH)
        cls.addClassCleanup(tmp.cleanup)
        cls.base = Path(tmp.name)
        cls.exe = cls.base / "client"
        for module in ("orm", "ormHooks", "ormsearch", "searchOutbox", "strings", "support"):
            name = module + ".vel"
            shutil.copyfile(HERE / "starter" / name, cls.base / name)
        (cls.base / "main.vel").write_text(APP)
        compile_app(cls.base, cls.exe)
        cls.env = {"HOME": tmp.name, "TMPDIR": tmp.name, "PATH": os.environ["PATH"], "VELA_ENV": "testing"}

    def setUp(self):
        self.path = self.base / (self._testMethodName + ".sqlite")
        self.db = sqlite3.connect(self.path, isolation_level=None)
        self.addCleanup(self.db.close)
        self.db.executescript("""
            CREATE TABLE books (id INTEGER PRIMARY KEY, title TEXT NOT NULL, tenant TEXT, locked INTEGER DEFAULT 0);
            INSERT INTO books VALUES (1,'One','red',0),(2,'Two','red',1),(3,'Other','blue',0),(4,'Four','red',0);
            CREATE TABLE audit (book INTEGER);
        """)

    def invoke(self, op, ids=()):
        run = subprocess.run([self.exe, self.path, op, json.dumps(ids)], cwd=self.base, timeout=15,
                             env=self.env, capture_output=True, text=True)
        self.assertEqual(run.returncode, 0, run.stderr)
        value, events = map(json.loads, run.stdout.splitlines())
        return value, [(e["event"], str(e["id"])) for e in events]

    def state(self):
        books = self.db.execute("SELECT id FROM books ORDER BY id")
        audit = self.db.execute("SELECT book FROM audit ORDER BY rowid")
        queued = self.db.execute("SELECT doc_id FROM _vx_search_outbox ORDER BY doc_id")
        return [[item for item, in cursor] for cursor in (books, audit, queued)]

    def test_scoped_destroy_loads_matches_in_id_order(self):
        self.assertEqual(self.invoke("checked", [4, 3, 5, "1"]), ("2", [("deleted", "1"), ("deleted", "4")]))
        self.assertEqual(self.state(), [[2, 3], [1, 4], ["1", "4"]])

    def test_missing_and_hidden_models_skip_hooks(self):
        self.assertEqual(self.invoke("outside"), ("0", []))
        self.assertEqual(self.invoke("plain", [3, 9]), ("0", []))
        self.assertEqual(self.invoke("plain", [1]), ("1", [("deleted", "1")]))
        self.assertEqual(self.state(), [[2, 3, 4], [], ["1"]])

    def test_veto_and_database_failure_roll_back_the_list(self):
        self.assertEqual(self.invoke("checked", [1, 2]), ("Locked book", []))
        self.assertEqual(self.state(), [[1, 2, 3, 4], [], []])
        self.db.execute("CREATE TRIGGER reject BEFORE DELETE ON books "
                        "WHEN OLD.id=4 BEGIN SELECT RAISE(ABORT, 'no'); END")
        message, events = self.invoke("checked", [1, 4])
        self.assertNotEqual(message, "2")
        self.assertEqual(events, [])
        self.assertEqual(self.state(), [[1, 2, 3, 4], [], []])

    def test_savepoint_discards_only_vetoed_events_and_keys(self):
        self.assertEqual(self.invoke("recover"), ("1", [("deleted", "4")]))
        self.assertEqual(self.state(), [[1, 2, 3], [4], ["4"]])

    def test_create_and_update_transform_then_coalesce(self):
        self.assertEqual(self.invoke("create"), ("1", [("created", "7"), ("updated", "7")]))
        self.assertEqual(self.db.execute("SELECT title FROM books WHERE id=7").fetchone(), ("New Edition II",))
        self.assertEqual(self.state(), [[1, 2, 3, 4, 7], [], ["7"]])

    def test_failed_hooks_and_a_changed_scope_cannot_write(self):
        for op, error in (("veto-create", "Rejected draft"), ("veto-update", "Rejected update"),
                          ("rename", "cannot change"), ("moved", "Expected to delete"), ("malformed", "object")):
            with self.subTest(op=op):
                message, events = self.invoke(op)
                self.assertIn(error, message)
                self.assertEqual(events, [])
                self.assertEqual(self.state(), [[1, 2, 3, 4], [], []])
                self.assertEqual(self.db.execute("SELECT tenant,title FROM books WHERE id=1").fetchone(),
                                 ("red", "One"))

    def test_ignored_sql_failure_leaves_no_open_transaction(self):
        self.assertEqual(self.invoke("ignored-root"), ("1", [("updated", "4")]))
        self.assertEqual(self.state(), [[1, 2, 3, 4], [], []])
        self.assertEqual(self.invoke("ignored-nested"), ("1", [("updated", "4")]))
        self.assertEqual(self.state(), [[1, 2, 3, 4], [], ["4"]])

    def test_ordered_update_holds_a_fixed_set_when_sort_values_change(self):
        self.assertEqual(self.invoke("ordered-update"), ("2", [("updated", "4"), ("updated", "1")]))
        self.assertEqual(self.state(), [[1, 2, 3, 4], [4, 1], ["1", "4"]])
        self.assertEqual(self.db.execute("SELECT id FROM books WHERE title='A' ORDER BY id").fetchall(),
                         [(1,), (4,)])

    def test_ordered_deletion_has_a_stable_tiebreaker_and_honors_veto(self):
        self.assertEqual(self.invoke("ordered-veto"), ("Locked book", []))
        self.assertEqual(self.state(), [[1, 2, 3, 4], [], []])
        self.assertEqual(self.invoke("ordered-delete"), ("2", [("deleted", "1"), ("deleted", "4")]))
        self.assertEqual(self.state(), [[2, 3], [1, 4], ["1", "4"]])

    def test_text_identifiers_remain_distinct(self):
        self.db.executescript("""
            DROP TABLE books;
            CREATE TABLE books (id TEXT PRIMARY KEY, title TEXT, tenant TEXT);
            INSERT INTO books VALUES ('01','Leading','red'), ('1','Short','red'), ('a-B','Letters','red');
        """)
        self.assertEqual(self.invoke("plain", ["a-B", "01"]), ("2", [("deleted", "01"), ("deleted", "a-B")]))
        self.assertEqual(self.state(), [["1"], [], ["01", "a-B"]])

    def test_invalid_key_lists_and_partial_scopes(self):
        self.assertEqual(self.invoke("invalid", list(range(1, 102))), ("valid", []))
        self.assertEqual(self.state(), [[1, 2, 3, 4], [], []])


if __name__ == "__main__":
    unittest.main()
