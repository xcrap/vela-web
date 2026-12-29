"""Embedding workers use only local, deterministic document and query callbacks."""

import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile
import unittest

from build import HERE, SCRATCH, compile_app


SOURCE = r'''import db
import json
import orm
import ormAsync
import ormsearch
import ormSemantic
import ormVector

fn run(path: string, op: string) -> Result {
    scope = orm.where(orm.table(path, "notes"), "tenant", "red")
    index = ormSemantic.Index("notes_v1", "title, body", "embedding", 2)
    if op == "install" {
        ormsearch.install(path)?
        return success("true")
    }
    if op == "other" { index.name = "notes_v2" }
    if op == "parked" { return ormSemantic.parked(scope, index, 10) }
    if op == "private" { index.fields = "title,embedding" }
    if op == "id" { index.column = "id" }
    if op == "bad-name" { index.column = "other,embedding" }
    if op == "batch" { return ormSemantic.enqueueAll(scope, index, 2) }
    if op == "repair" { return ormSemantic.enqueueMany(scope, index, "[1,2,3,4,99]") }
    if op == "both" || op == "veto" || op == "expose" {
        fields = "id, title"
        if op == "expose" { fields = "id, EMBEDDING" }
        return ormSemantic.withKeywords(scope, index, "public_notes", fields, fn[op](db) {
            if op == "expose" { fail("Unexpected model callback") }
            orm.insert(db, "notes", "{\"title\":\"First\",\"body\":\"Draft\",\"tenant\":\"red\"}")?
            orm.begin(db)?
            orm.insert(db, "notes", "{\"title\":\"Discard\",\"tenant\":\"red\"}")?
            orm.rollback(db)?
            orm.update(orm.where(orm.table(db, "notes"), "id", "1"), "{\"body\":\"Final\"}")?
            if op == "veto" { return failure("Declined") }
            return success("true")
        })
    }
    if op == "keywords" {
        return ormsearch.enqueueMany(scope, "public_notes", "id, title", "[1]")
    }
    if op == "pending" {
        task = ormAsync.count(scope, 10000)?
        attempt = ormSemantic.drain(scope, index, 10, fn[](s) {
            fail("Unexpected embedder call")
            return failure("Unreachable")
        })
        if attempt.ok || !db.live(task) { return failure("Expected the caller to retain its future") }
        db.cancel(task)?
        return success(json.quote(attempt.error))
    }
    if op == "unbalanced" {
        attempt = ormSemantic.drain(scope, index, 10, fn[path](s) {
            orm.begin(path)?
            return success("[0,1]")
        })
        if attempt.ok { return failure("Acknowledged in the encoder's transaction") }
        orm.rollback(path)?
        return success(json.quote(attempt.error))
    }
    if op == "create" || op == "undo" {
        return ormSemantic.durable(scope, index, fn[op](db) {
            orm.insert(db, "notes", "{\"title\":\"  First \",\"body\":\"Draft\",\"tenant\":\"red\"}")?
            orm.begin(db)?
            orm.insert(db, "notes", "{\"tenant\":\"red\",\"body\":\"Discard\"}")?
            orm.rollback(db)?
            one = orm.where(orm.table(db, "notes"), "id", "1")
            orm.update(one, "{\"body\":\"Final\"}")?
            if op == "undo" { return failure("Declined") }
            return success("true")
        })
    }
    if op == "invalid-options" {
        return ormSemantic.nearest(scope, index, "query", "id", ormVector.Options(0, 6, 0.4), fn[](s) {
            return failure("Unexpected embedder call")
        })
    }
    if op == "query" || op == "blank" {
        words = " query "
        if op == "blank" { words = " " }
        return ormSemantic.nearest(scope, index, words, "id, title", ormVector.Options(5, 6, 0.4), fn[](s) {
            if s != "query" { fail("Unexpected query input") }
            return success("[0,1]")
        })
    }
    report = ormSemantic.drain(scope, index, 10, fn[op, path](s) {
        if op == "missing" { fail("Unexpected embedder call") }
        if s != "First\n\nFinal" && s != "Revised\n\nFinal" { fail("Unexpected document input") }
        if op == "failure" { return failure("Private embedding failure") }
        if op == "wrong" { return success("[1,2,3]") }
        if op == "zero" { return success("[0,0]") }
        if op == "expired" || op == "invalid-deadline" {
            entry = orm.where(orm.table(path, "_vx_search_outbox"), "doc_id", "1")
            deadline = "0"
            if op == "invalid-deadline" { deadline = "\"tomorrow\"" }
            orm.update(entry, "{\"lease_until\":" + deadline + "}")?
        }
        if op == "race" || op == "supersede" {
            notes = orm.table(path, "notes")
            one = orm.where(notes, "id", "1")
            orm.update(one, "{\"title\":\"Revised\"}")?
            if op == "supersede" {
                newer = ormSemantic.Index("notes_v1", "title, body", "embedding", 2)
                ormSemantic.enqueueMany(orm.where(notes, "tenant", "red"), newer, "[1]")?
            }
        }
        return success("[0,1]")
    })?
    return success("[" + text(report.succeeded) + "," + text(report.pending) + "," + text(report.failed) + "]")
}

fn main() {
    print(run(arg(1), arg(2))?)
}
'''


class Semantic(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        SCRATCH.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(prefix="search-semantic-", dir=SCRATCH)
        cls.addClassCleanup(tmp.cleanup)
        cls.base = Path(tmp.name)
        cls.exe = cls.base / "client"
        for module in ("db", "ormAsync", "ormBatch", "orm", "ormVector", "ormsearch", "searchOutbox",
                       "ormSemantic", "strings", "support",
                       "embeddings", "ai", "aiProviders", "services", "httpClient"):
            shutil.copyfile(HERE / f"starter/{module}.vel", cls.base / f"{module}.vel")
        (cls.base / "main.vel").write_text(SOURCE)
        compile_app(cls.base, cls.exe)

    def setUp(self):
        self.path = self.base / (self._testMethodName + ".sqlite")
        self.db = sqlite3.connect(self.path, isolation_level=None)
        self.addCleanup(self.db.close)
        self.db.execute("CREATE TABLE notes (id INTEGER PRIMARY KEY, title TEXT, body TEXT, tenant TEXT, "
                        "private TEXT DEFAULT 'never-index', embedding TEXT)")
        self.client("install")

    def client(self, op, ok=True):
        env = {"HOME": str(self.base), "TMPDIR": str(self.base), "PATH": os.environ["PATH"], "VELA_ENV": "testing"}
        run = subprocess.run([self.exe, self.path, op], cwd=self.base, env=env, text=True,
                             capture_output=True, timeout=12)
        self.assertEqual(run.returncode, 0 if ok else 1, run.stdout + run.stderr)
        return json.loads(run.stdout) if ok else run.stderr

    def queued(self):
        return self.db.execute("SELECT doc_id, failures FROM _vx_search_outbox ORDER BY doc_id").fetchall()

    def test_commit_rollback_coalescing_model_scope_and_query(self):
        self.client("undo", ok=False)
        self.assertEqual(self.queued(), [])
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM notes").fetchone(), (0,))
        self.client("create")
        self.assertEqual(self.queued(), [("1", 0)])
        stored = str(self.db.execute("SELECT * FROM _vx_search_outbox").fetchall())
        for text in ("First", "Final", "never-index", "red"):
            self.assertNotIn(text, stored)
        self.assertEqual(self.client("other"), [0, 0, 0])
        self.assertEqual(self.client("drain"), [1, 0, 0])
        self.assertEqual(self.queued(), [])
        self.assertEqual(self.client("query"), [{"score": 1, "row": {"id": 1, "title": "  First "}}])
        self.client("blank", ok=False)

    def test_both_queues_share_one_commit_and_have_independent_delivery(self):
        self.client("veto", ok=False)
        self.client("expose", ok=False)
        self.assertEqual(self.queued(), [])
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM notes").fetchone(), (0,))
        self.assertTrue(self.client("both"))
        self.assertEqual(self.queued(), [("1", 0), ("1", 0)])
        self.assertEqual(self.client("drain"), [1, 0, 0])
        self.assertEqual(self.queued(), [("1", 0)])
        self.assertEqual(self.db.execute("SELECT embedding FROM notes").fetchall(), [("[0,1]",)])
        self.assertEqual(self.client("keywords"), 1)
        self.assertEqual(self.queued(), [("1", 0)])

    def test_skipped_first_or_second_queue_rolls_back_model_and_both_deliveries(self):
        for before in (0, 1):
            self.db.execute(f"""CREATE TRIGGER skip BEFORE INSERT ON _vx_search_outbox
                WHEN (SELECT count(*) FROM _vx_search_outbox) = {before}
                BEGIN SELECT RAISE(IGNORE); END""")
            self.client("both", ok=False)
            self.assertEqual(self.queued(), [])
            self.assertEqual(self.db.execute("SELECT COUNT(*) FROM notes").fetchone(), (0,))
            self.db.execute("DROP TRIGGER skip")

    def test_only_visible_nonblank_text_reaches_embedder(self):
        self.db.executescript("""
            INSERT INTO notes(id,title,body,tenant,embedding) VALUES
              (1,'First','Final','red',NULL),(2,' ',NULL,'red','[1,0]'),
              (3,'Hidden','private','blue',NULL),(4,NULL,NULL,'red',NULL);
        """)
        self.assertEqual(self.client("batch"), 2)
        self.assertEqual(self.queued(), [("1", 0), ("2", 0), ("4", 0)])
        self.assertEqual(self.client("repair"), 5)
        self.assertEqual(self.client("drain"), [5, 0, 0])
        self.assertEqual(self.db.execute("SELECT embedding FROM notes ORDER BY id").fetchall(),
                         [("[0,1]",), (None,), (None,), (None,)])

    def test_failures_retry_and_do_not_replace_valid_vectors(self):
        self.client("create")
        self.db.execute("UPDATE notes SET embedding='[1,0]'")
        for count, op in enumerate(("wrong", "failure", "zero", "race"), 1):
            self.db.execute("UPDATE _vx_search_outbox SET available_at=0")
            self.assertEqual(self.client(op), [0, 0, 1])
            self.assertEqual(self.queued(), [("1", count)])
            self.assertEqual(self.db.execute("SELECT embedding FROM notes").fetchone(), ("[1,0]",))
        self.db.execute("UPDATE _vx_search_outbox SET available_at=0")
        self.assertEqual(self.client("drain"), [1, 0, 0])
        self.assertEqual(self.db.execute("SELECT embedding FROM notes").fetchone(), ("[0,1]",))

    def test_superseded_worker_cannot_write_or_clear_successor(self):
        self.client("create")
        self.assertEqual(self.client("supersede"), [0, 1, 0])
        self.assertEqual(self.queued(), [("1", 0)])
        self.assertEqual(self.db.execute("SELECT title,embedding FROM notes").fetchone(), ("Revised", None))
        self.assertEqual(self.client("drain"), [1, 0, 0])
        self.assertEqual(self.queued(), [])

    def test_expired_or_invalid_lease_does_not_publish(self):
        self.client("create")
        for count, op in enumerate(("expired", "invalid-deadline"), 1):
            self.db.execute("UPDATE _vx_search_outbox SET available_at=0")
            self.assertEqual(self.client(op), [0, 0, 1])
            self.assertEqual(self.queued(), [("1", count)])
            self.assertEqual(self.db.execute("SELECT embedding FROM notes").fetchone(), (None,))

    def test_backfill_and_projected_lock_skip_unrelated_blobs(self):
        self.db.execute("ALTER TABLE notes ADD COLUMN attachment BLOB")
        self.db.execute("INSERT INTO notes(id,title,body,tenant,attachment) VALUES(1,'First','Final','red',X'00FF')")
        self.assertEqual(self.client("batch"), 1)
        self.assertEqual(self.queued(), [("1", 0)])
        self.assertEqual(self.client("drain"), [1, 0, 0])
        self.assertEqual(self.db.execute("SELECT embedding,hex(attachment) FROM notes").fetchone(), ("[0,1]", "00FF"))
        self.assertEqual(self.queued(), [])

    def test_pending_future_keeps_the_delivery_unclaimed(self):
        self.client("create")
        self.assertIn("pending database tasks", self.client("pending"))
        self.assertEqual(self.db.execute("SELECT lease,lease_until,failures FROM _vx_search_outbox").fetchone(),
                         ("", 0, 0))
        self.assertEqual(self.client("drain"), [1, 0, 0])

    def test_unbalanced_encoder_cannot_acknowledge_inside_its_transaction(self):
        self.client("create")
        self.assertIn("outermost transaction", self.client("unbalanced"))
        self.assertEqual(self.queued(), [("1", 0)])
        self.assertEqual(self.db.execute("SELECT embedding FROM notes").fetchone(), (None,))
        self.db.execute("UPDATE _vx_search_outbox SET lease_until=0")
        self.assertEqual(self.client("drain"), [1, 0, 0])

    def test_invalid_profiles_are_rejected(self):
        self.assertIn("Invalid vector search options", self.client("invalid-options", ok=False))
        for op in ("private", "id", "bad-name"):
            self.client(op, ok=False)

    def test_missing_storage_skips_callback_and_parked_keys_can_be_repaired(self):
        self.client("create")
        self.db.execute("ALTER TABLE notes RENAME COLUMN embedding TO old_vector")
        self.db.execute("UPDATE _vx_search_outbox SET failures=9")
        self.assertEqual(self.client("missing"), [0, 0, 1])
        self.assertEqual(self.client("parked"), ["1"])
        self.db.execute("ALTER TABLE notes RENAME COLUMN old_vector TO embedding")
        self.assertEqual(self.client("batch"), 1)
        self.assertEqual(self.client("parked"), [])
        self.assertEqual(self.client("drain"), [1, 0, 0])


if __name__ == "__main__":
    unittest.main()
