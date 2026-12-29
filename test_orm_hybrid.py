"""Ranked SQL models using deterministic vectors and loopback keyword hits."""

from http.server import ThreadingHTTPServer
import os
from pathlib import Path
import shutil
import sqlite3
import tempfile
from threading import Thread
import unittest

from build import HERE, SCRATCH, compile_app
import test_orm_search as search
from test_orm_search_models import Provider


SOURCE = r'''import orm
import ormHybrid

fn run(op: string, index: string, path: string) -> Result {
    scope = orm.where(orm.table(path, "notes"), "tenant", "red")
    settings = ormHybrid.options(5, 6)
    if op == "empty" { scope = orm.where(scope, "id", "999") }
    if op == "order" { scope = orm.orderBy(scope, "id", false) }
    if op == "paged" { scope = orm.page(scope, 1, 2) }
    if op == "transaction" { orm.begin(path)? }
    if op == "invalid" { settings.textWeight = 0.0 }
    if op == "negative" { settings.semanticWeight = -1.0 }
    if op == "minimum" { settings.minimum = 1.0 }
    if op == "wide" { settings.window = 101 }
    if op == "budget" { settings = ormHybrid.options(2, 2) }
    if op == "meaning" { settings.semanticWeight = 2.0 }
    if op == "words" { settings.textWeight = 3.0 }
    if op == "local" || op == "empty" {
        return ormHybrid.local(scope, "title", "pasta", "embedding", "[1,0]", "id, title", settings, 0, 5)
    }
    query = "pasta"
    if op == "blank" { query = " \t " }
    columns = "id, title"
    if op == "leak" { columns = "id, EMBEDDING" }
    if op == "no-id" { columns = "title" }
    vector = "[1,0]"
    if op == "dimensions" { vector = "[1,0,0]" }
    offset = 0
    limit = 5
    if op == "boundary" {
        settings = ormHybrid.options(100, 100)
        limit = 1
        offset = 199
    }
    if op == "first" { limit = 2 }
    if op == "next" { offset = 2 }
    if op == "past" { offset = 6 }
    if op == "bad-limit" { limit = 101 }
    return ormHybrid.page(scope, index, query, "embedding", vector, columns, settings, offset, limit)
}

fn main() {
    print(run(arg(1), arg(2), arg(3))?)
}
'''


class Hybrid(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        SCRATCH.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(prefix="search-hybrid-", dir=SCRATCH)
        cls.addClassCleanup(tmp.cleanup)
        cls.base = Path(tmp.name)
        cls.exe = cls.base / "client"
        for module in ("orm", "ormVector", "ormsearch", "searchOutbox", "ormHybrid", "strings", "support",
                       "embeddings", "ai", "aiProviders", "services", "httpClient"):
            shutil.copyfile(HERE / f"starter/{module}.vel", cls.base / f"{module}.vel")
        (cls.base / "main.vel").write_text(SOURCE)
        compile_app(cls.base, cls.exe)
        server = cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Provider)
        cls.addClassCleanup(server.server_close)
        Thread(target=server.serve_forever, daemon=True).start()
        cls.addClassCleanup(server.shutdown)
        cls.env = {"HOME": tmp.name, "TMPDIR": tmp.name, "PATH": os.environ["PATH"],
                   "VELA_ENV": "testing", "VELA_MEILI_ENDPOINT": f"http://127.0.0.1:{server.server_port}",
                   "VELA_MEILI_SEARCH_KEY": search.READ}

    def setUp(self):
        self.server.calls = []
        self.server.hits = [{"id": 2}, {"id": 3, "title": "stale"}, {"id": 7}, {"id": "1"}, {"id": 99}]
        self.path = self.base / (self._testMethodName + ".sqlite")
        self.db = sqlite3.connect(self.path, isolation_level=None)
        self.addCleanup(self.db.close)
        self.db.executescript("""
            CREATE TABLE notes (id INTEGER PRIMARY KEY, title TEXT, tenant TEXT, embedding TEXT);
            INSERT INTO notes VALUES
              (1,'Carbonara','red','[1,0]'),(2,'Pasta tools','red','[-1,0]'),
              (3,'Fresh pasta','red','[3,4]'),(4,'Tagliatelle','red','[4,3]'),
              (5,'Unrelated','red',NULL),(7,'Private pasta','blue','broken');
        """)

    def run_search(self, op, **options):
        return search.Search.invoke(self, op, self.path, index="notes", **options)

    def ids(self, op):
        return [r["id"] for r in self.run_search(op)]

    def test_scoped_union_keeps_current_values_and_relative_weights(self):
        records = self.run_search("equal")
        self.assertEqual(records, [{"id": 1, "title": "Carbonara"}, {"id": 3, "title": "Fresh pasta"},
                                   {"id": 2, "title": "Pasta tools"}, {"id": 4, "title": "Tagliatelle"}])
        self.assertEqual(self.server.calls, [
            ("POST", "/indexes/notes/search", {"q": "pasta", "limit": 5, "offset": 0})])
        self.assertEqual(self.ids("meaning"), [1, 3, 4, 2])
        self.assertEqual(self.ids("words"), [3, 1, 2, 4])
        self.assertEqual(self.ids("minimum"), [1, 2, 3])

    def test_page_after_fusion_and_no_fallback_on_provider_failure(self):
        self.assertEqual(self.ids("first") + self.ids("next"), self.ids("equal"))
        self.assertEqual(self.ids("past"), [])
        self.server.hits = []
        self.assertEqual(self.ids("equal"), [1, 4, 3])
        self.server.hits = [{"id": "1"}, {"id": 1}]
        self.run_search("equal", ok=False)
        self.run_search("equal", ok=False, VELA_MEILI_SEARCH_KEY="unknown")

    def test_local_union_ties_empty_and_no_provider(self):
        self.assertEqual(self.ids("local"), [3, 2, 1, 4])
        self.assertEqual(self.ids("empty"), [])
        self.db.execute("UPDATE notes SET embedding=NULL WHERE tenant='red'")
        self.assertEqual(self.ids("local"), [2, 3])
        self.assertEqual(self.server.calls, [])

    def test_bad_options_failed_reads_and_private_projection_never_contact_provider(self):
        for op in ("invalid", "negative", "order", "paged", "transaction", "wide", "budget",
                   "blank", "leak", "no-id", "dimensions", "bad-limit"):
            with self.subTest(op=op):
                self.run_search(op, ok=False)
        self.db.execute("UPDATE notes SET embedding='malformed' WHERE id=2")
        self.run_search("equal", ok=False)
        self.assertEqual(self.server.calls, [])

    def test_two_full_windows_keep_the_last_tied_rank(self):
        self.db.execute("DELETE FROM notes")
        self.db.executemany("INSERT INTO notes VALUES (?, 'word', 'red', ?)",
                            ((n, None if n <= 100 else "[1,0]") for n in range(1, 201)))
        self.server.hits = [{"id": n} for n in range(1, 101)]
        self.assertEqual(self.ids("boundary"), [200])


if __name__ == "__main__":
    unittest.main()
