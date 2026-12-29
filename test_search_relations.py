"""Recheck both search owners when a scoped child changes parents."""

import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile
import unittest

from build import HERE, SCRATCH, compile_app


SOURCE = r'''import json
import orm
import ormSearchProfile
import ormSearchRelations
import ormSemantic
import ormsearch

fn run(path: string, action: string, id: string, fields: string) -> Result {
    parents = orm.whereHas(orm.table(path, "books"), orm.children("notes", "book_id"))
    words = ormSearchProfile.Profile("books", "id, title", "title", "", "")
    vector = ormSemantic.Index("books_v1", "title", "embedding", 2)
    owner = ormSearchRelations.both(parents, "book_id", words, vector)?
    if action == "words" { owner = ormSearchRelations.keywords(parents, "book_id", words)? }
    if action == "vectors" { owner = ormSearchRelations.embeddings(parents, "book_id", vector)? }
    if action == "invalid" { owner = ormSearchRelations.keywords(parents, "book_id,id", words)? }
    mine = orm.where(orm.table(path, "notes"), "tenant", "red")
    if action == "create" { return ormSearchRelations.create(owner, "notes", fields) }
    if action == "delete" { return ormSearchRelations.delete(owner, mine, id) }
    if action == "move" { mine = orm.where(mine, "book_id", "1") }
    if action == "rollback" {
        orm.begin(path)?
        ormSearchRelations.update(owner, mine, id, fields)?
        return orm.rollback(path)
    }
    return ormSearchRelations.update(owner, mine, id, fields)
}

fn main() {
    path = arg(1)
    ormsearch.install(path)?
    orm.observe(path, "notes")?
    result = run(path, arg(2), arg(3), arg(4))
    if result.ok { print(result.value) }
    else { print(json.quote(result.error)) }
    print(orm.events(path)?)
}
'''


class SearchRelations(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        SCRATCH.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(prefix="search-parents-", dir=SCRATCH)
        cls.addClassCleanup(tmp.cleanup)
        cls.base = Path(tmp.name)
        cls.exe = cls.base / "client"
        for module in ("db", "orm", "ormVector", "ormsearch", "searchOutbox", "ormSearchProfile", "ormSearchQuery",
                       "ormSemantic", "strings", "support", "embeddings", "ai", "aiProviders", "services", "httpClient",
                       "ormModel", "modelHooks", "ormHooks", "ormSearchRelations"):
            shutil.copyfile(HERE / f"starter/{module}.vel", cls.base / f"{module}.vel")
        (cls.base / "main.vel").write_text(SOURCE)
        compile_app(cls.base, cls.exe)
        cls.env = {"HOME": tmp.name, "TMPDIR": tmp.name, "PATH": os.environ["PATH"], "VELA_ENV": "testing"}

    def setUp(self):
        self.path = self.base / (self._testMethodName + ".sqlite")
        self.db = sqlite3.connect(self.path, isolation_level=None)
        self.addCleanup(self.db.close)
        self.db.executescript("""
            CREATE TABLE books (id INTEGER PRIMARY KEY, title TEXT, embedding TEXT);
            INSERT INTO books (title) VALUES ('One'), ('Two');
            CREATE TABLE notes (id INTEGER PRIMARY KEY, book_id INTEGER REFERENCES books(id), tenant TEXT DEFAULT 'red',
                body TEXT, created_at TEXT, updated_at TEXT);
            INSERT INTO notes(book_id,tenant,body) VALUES(1,'red','First'),(2,'blue','Secret');
        """)

    def invoke(self, op, fields=None, key="1"):
        result = subprocess.run([self.exe, self.path, op, key, json.dumps(fields or {})], env=self.env, cwd=self.base,
                                timeout=30, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        count, events = map(json.loads, result.stdout.splitlines())
        return count, [event["event"] for event in events]

    def pending(self):
        return self.db.execute("SELECT doc_id, count(DISTINCT scope_key) FROM _vx_search_outbox "
                               "GROUP BY doc_id ORDER BY doc_id").fetchall()

    def test_move_reindexes_both_owners_even_when_original_scope_changes(self):
        self.assertEqual(self.invoke("move", {"book_id": 2}), (1, ["updated"]))
        self.assertEqual(self.pending(), [("1", 2), ("2", 2)])

    def test_create_and_delete_track_parent_not_child(self):
        self.assertEqual(self.invoke("create", {"book_id": 2, "body": "Hello"}), (1, ["created"]))
        self.assertEqual(self.pending(), [("2", 2)])
        self.assertEqual(self.invoke("delete"), (1, ["deleted"]))
        self.assertEqual(self.pending(), [("1", 2), ("2", 2)])

    def test_hidden_and_unchanged_children_do_not_enqueue(self):
        self.assertEqual(self.invoke("update", {"body": "First"}), (0, []))
        self.assertEqual(self.invoke("delete", key="2"), (0, []))
        self.assertEqual(self.invoke("update", {"book_id": 1}, "2"), (0, []))
        self.assertEqual(self.pending(), [])

    def test_nullable_relation_and_independent_destinations(self):
        self.assertEqual(self.invoke("words", {"book_id": None}), (1, ["updated"]))
        self.assertEqual(self.pending(), [("1", 1)])
        self.assertEqual(self.invoke("vectors", {"book_id": 1}), (1, ["updated"]))
        self.assertEqual(self.pending(), [("1", 2)])

    def test_rejected_outbox_and_outer_rollback_restore_child_and_event(self):
        self.assertEqual(self.invoke("rollback", {"book_id": 2}), (0, []))
        self.db.execute("""CREATE TRIGGER reject BEFORE INSERT ON _vx_search_outbox WHEN NEW.doc_id='2'
                         BEGIN SELECT RAISE(ABORT,'no room'); END""")
        reason, events = self.invoke("move", {"book_id": 2})
        self.assertIsInstance(reason, str)
        self.assertEqual(events, [])
        self.assertEqual(self.pending(), [])
        self.assertEqual(self.db.execute("SELECT book_id FROM notes WHERE id=1").fetchone(), (1,))

    def test_invalid_key_or_missing_parent_never_changes_child(self):
        for op, data, key in (("create", {"book_id": 42}, "1"), ("create", {"book_id": "01"}, "1"),
                              ("create", {"body": "unspecified"}, "1"), ("invalid", {"body": "Bad"}, "1"),
                              ("update", {"body": "Alias"}, "01")):
            reason, events = self.invoke(op, data, key)
            self.assertIsInstance(reason, str)
            self.assertEqual(events, [])
        self.assertEqual(self.pending(), [])
        self.assertEqual(self.db.execute("SELECT body FROM notes ORDER BY id").fetchall(), [("First",), ("Secret",)])

    def test_owner_keys_must_match_their_stored_spelling(self):
        self.db.executescript("""
            DROP TABLE notes;
            CREATE TABLE notes (id INTEGER PRIMARY KEY, book_id TEXT REFERENCES books(id), tenant TEXT,
                                created_at TEXT, updated_at TEXT);
            INSERT INTO notes VALUES(1,'1','red',NULL,NULL);
        """)
        reason, events = self.invoke("move", {"book_id": "02"})
        self.assertIsInstance(reason, str)
        self.assertEqual(events, [])
        self.assertEqual(self.db.execute("SELECT book_id FROM notes").fetchall(), [("1",)])
        self.assertEqual(self.pending(), [])

    def test_insert_rechecks_the_foreign_key_after_triggers(self):
        self.db.execute("""CREATE TRIGGER move AFTER INSERT ON notes
                           BEGIN UPDATE notes SET book_id = 1 WHERE id = NEW.id; END""")
        reason, events = self.invoke("create", {"book_id": 2})
        self.assertIsInstance(reason, str)
        self.assertEqual(events, [])
        self.assertEqual(self.db.execute("SELECT count(*) FROM notes").fetchone(), (2,))
        self.assertEqual(self.pending(), [])
