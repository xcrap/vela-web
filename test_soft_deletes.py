"""Soft deletes, model policy and transactional search updates on SQLite."""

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
import test_orm_search as search


POLICY = r'''import json
import orm

fn timestamps(model: string) -> bool {
    return model != "drafts"
}

fn audit(database: string, operation: string) -> Result {
    return orm.insert(database, "audit", "{\"operation\":" + json.quote(operation) + "}")
}

fn creating(database: string, model: string, fields: string) -> Result {
    return success(fields)
}

fn deleting(database: string, model: string, row: string) -> Result {
    audit(database, "deleting")?
    if json.get(row, "title")? == "Protected" { return failure("Delete veto") }
    return success("")
}

fn updating(database: string, model: string, row: string, changes: string) -> Result {
    audit(database, "updating")?
    title = json.get(row, "title")?
    if title == "Locked" { return failure("Update veto") }
    if title == "Tamper" { return success("{\"deleted_at\":null}") }
    if title == "Rekey" { return success("{\"id\":12," + slice(changes, 1, changes.len)?) }
    if title == "Replace" { return success("{\"title\":\"Revised\"," + slice(changes, 1, changes.len)?) }
    return success(changes)
}
'''

SOURCE = r'''import dates
import json
import orm
import ormsearch
import ormSearchProfile
import ormSoftDeletes

fn apply(scope: orm.Query, op: string, id: string) -> Result {
    if op == "deliver" {
        report = ormsearch.drain(ormSoftDeletes.active(scope), scope.model, "id, title", 10)?
        return success(text(report.pending))
    }
    if op == "active" { return orm.pluck(ormSoftDeletes.active(scope), "id") }
    if op == "trashed" { return orm.pluck(ormSoftDeletes.trashed(scope), "id") }
    if op == "delete" { return ormSoftDeletes.delete(scope, id) }
    if op == "restore" { return ormSoftDeletes.restore(scope, id) }
    if op == "purge" { return ormSoftDeletes.forceDelete(scope, id) }
    if op == "paged" { return ormSoftDeletes.delete(orm.page(scope, 1, 1), id) }
    if op == "rollback" {
        orm.begin(scope.database)?
        ormSoftDeletes.delete(scope, id)?
        return orm.rollback(scope.database)
    }
    return failure("Unknown operation")
}

fn main() {
    dates.freezeAt(1700000000)?
    database = arg(1)
    model = arg(4)
    scope = orm.where(orm.table(database, model), "tenant", "red")
    orm.observe(database, model)?
    ormsearch.install(database)?
    profile = ormSearchProfile.Profile(model, "id, title", "title", "", "")
    ormSearchProfile.watch(ormSoftDeletes.active(scope), profile)?
    result = apply(scope, arg(2), arg(3))
    if result.ok { print(result.value) }
    else { print(json.quote(result.error)) }
    print(orm.events(database)?)
}
'''


NOW = "2023-11-14 22:13:20"


class SoftDeletes(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        SCRATCH.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(prefix="soft-deletes-", dir=SCRATCH)
        cls.addClassCleanup(tmp.cleanup)
        cls.base = Path(tmp.name)
        cls.exe = cls.base / "client"
        for name in ("ormSoftDeletes", "ormModel", "ormHooks", "dates", "db", "orm", "ormVector", "ormsearch",
                     "searchOutbox", "ormSearchProfile", "ormSearchQuery", "ormSemantic", "strings", "support",
                     "embeddings", "ai", "aiProviders", "services", "httpClient"):
            shutil.copyfile(HERE / f"starter/{name}.vel", cls.base / f"{name}.vel")
        (cls.base / "modelHooks.vel").write_text(POLICY)
        (cls.base / "main.vel").write_text(SOURCE)
        compile_app(cls.base, cls.exe)
        cls.env = {"HOME": tmp.name, "TMPDIR": tmp.name, "PATH": os.environ["PATH"], "VELA_ENV": "testing"}

    def setUp(self):
        self.path = self.base / (self._testMethodName + ".sqlite")
        self.db = sqlite3.connect(self.path, isolation_level=None)
        self.addCleanup(self.db.close)
        self.db.executescript("""
            CREATE TABLE books (id INTEGER PRIMARY KEY, title TEXT, tenant TEXT, deleted_at TEXT, updated_at TEXT);
            INSERT INTO books VALUES (1,'One','red',NULL,'old'), (2,'Two','red','old','old'),
                                     (3,'Three','blue',NULL,'old'), (4,'Four','blue','old','old');
            CREATE TABLE drafts (id TEXT PRIMARY KEY, title TEXT, tenant TEXT, deleted_at TEXT);
            INSERT INTO drafts VALUES ('item-01','Draft','red',NULL);
            CREATE TABLE audit (operation TEXT);
        """)

    def invoke(self, op, key="1", table="books"):
        proc = subprocess.run([self.exe, self.path, op, key, table], text=True, capture_output=True,
                              cwd=self.base, env=self.env, timeout=30)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        value, events = map(json.loads, proc.stdout.splitlines())
        return value, [(e["event"], e["id"]) for e in events]

    def hooks(self):
        return [r[0] for r in self.db.execute("SELECT operation FROM audit ORDER BY rowid")]

    def queue(self):
        return self.db.execute("SELECT doc_id FROM _vx_search_outbox ORDER BY doc_id").fetchall()

    def dates(self):
        return self.db.execute("SELECT deleted_at, updated_at FROM books WHERE id=1").fetchone()

    def test_scoped_reads_and_repeated_transitions(self):
        self.assertEqual(self.invoke("active"), ([1], []))
        self.assertEqual(self.invoke("trashed"), ([2], []))
        self.assertEqual(self.invoke("delete"), (1, [("updated", "1")]))
        self.assertEqual(self.invoke("delete"), (0, []))
        self.assertEqual(self.dates(), (NOW, NOW))
        self.assertEqual(self.queue(), [("1",)])
        self.assertEqual(self.invoke("trashed"), ([1, 2], []))
        self.db.execute("DELETE FROM _vx_search_outbox")
        self.assertEqual(self.invoke("restore"), (1, [("updated", "1")]))
        self.assertEqual(self.invoke("restore"), (0, []))
        self.assertEqual(self.dates(), (None, NOW))
        self.assertEqual(self.queue(), [("1",)])
        self.assertEqual(self.hooks(), ["deleting", "updating", "updating"])

    def test_worker_removes_then_republishes_only_the_visible_projection(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), search.Fixture)
        self.addCleanup(server.server_close)
        Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        server.calls = []
        self.env = {**self.env, "VELA_MEILI_ENDPOINT": f"http://127.0.0.1:{server.server_port}",
                    "VELA_MEILI_SEARCH_KEY": search.READ, "VELA_MEILI_API_KEY": search.ADMIN}
        self.assertEqual(self.invoke("delete")[0], 1)
        self.assertEqual(server.calls, [])
        self.assertEqual(self.invoke("deliver"), (1, []))
        self.assertEqual(self.invoke("restore")[0], 1)
        self.assertEqual(self.invoke("deliver"), (1, []))
        self.assertEqual(server.calls, [
            ("DELETE", "/indexes/books/documents/1", None),
            ("POST", "/indexes/books/documents?primaryKey=id", [{"id": 1, "title": "One"}]),
        ])

    def test_permanent_delete_requires_trash_and_authorized_scope(self):
        for op, key in (("purge", "1"), ("delete", "3"), ("restore", "4"), ("purge", "4"), ("delete", "88")):
            self.assertEqual(self.invoke(op, key), (0, []))
        self.assertEqual(self.hooks(), [])
        self.assertEqual(self.queue(), [])
        self.assertEqual(self.invoke("purge", "2"), (1, [("deleted", "2")]))
        self.assertEqual(self.hooks(), ["deleting"])
        self.assertEqual(self.queue(), [("2",)])
        self.assertEqual(self.db.execute("SELECT id FROM books ORDER BY id").fetchall(), [(1,), (3,), (4,)])

    def test_both_policies_can_veto_and_hook_cannot_change_identity_or_state(self):
        for title in ("Protected", "Locked", "Rekey", "Tamper"):
            self.db.execute("UPDATE books SET title=? WHERE id=1", (title,))
            value, events = self.invoke("delete")
            self.assertIsInstance(value, str, title)
            self.assertEqual(events, [])
            self.assertEqual(self.dates(), (None, "old"))
        self.db.execute("UPDATE books SET title='Locked' WHERE id=2")
        self.assertEqual(self.invoke("restore", "2"), ("Update veto", []))
        self.db.execute("UPDATE books SET title='Protected' WHERE id=2")
        self.assertEqual(self.invoke("purge", "2"), ("Delete veto", []))
        self.assertEqual(self.queue(), [])
        self.assertEqual(self.hooks(), [])

    def test_outer_rollback_and_outbox_failure_cover_the_policy_and_event(self):
        self.assertEqual(self.invoke("rollback"), (0, []))
        self.assertEqual(self.dates(), (None, "old"))
        self.assertEqual(self.hooks(), [])
        self.assertEqual(self.queue(), [])
        self.db.execute("""CREATE TRIGGER reject BEFORE INSERT ON _vx_search_outbox
                         BEGIN SELECT RAISE(ABORT, 'out of room'); END""")
        reason, events = self.invoke("delete")
        self.assertIsInstance(reason, str)
        self.assertEqual(events, [])
        self.assertEqual(self.dates(), (None, "old"))
        self.assertEqual(self.hooks(), [])
        self.assertEqual(self.queue(), [])

    def test_query_and_canonical_identity_checks_precede_hooks(self):
        for op, key in (("paged", "1"), ("delete", ""), ("delete", "01"), ("restore", "02"), ("purge", "02")):
            value, events = self.invoke(op, key)
            self.assertIsInstance(value, str)
            self.assertEqual(events, [])
        self.assertEqual(self.hooks(), [])
        self.assertEqual(self.queue(), [])

    def test_policy_can_add_scalar_changes_and_opt_out_of_updated_at(self):
        self.db.execute("UPDATE books SET title='Replace' WHERE id=1")
        self.assertEqual(self.invoke("delete"), (1, [("updated", "1")]))
        self.assertEqual(self.db.execute("SELECT title FROM books WHERE id=1").fetchone(), ("Revised",))
        self.assertEqual(self.invoke("delete", "item-01", "drafts"), (1, [("updated", "item-01")]))
        self.assertEqual(self.db.execute("SELECT deleted_at FROM drafts").fetchone(), (NOW,))
        self.assertEqual(self.invoke("restore", "item-01", "drafts"), (1, [("updated", "item-01")]))
        self.assertEqual(self.db.execute("SELECT deleted_at FROM drafts").fetchone(), (None,))
