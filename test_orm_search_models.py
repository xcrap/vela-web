"""Reconcile synthetic ranked hits with current SQL scope and repair in batches."""

from http.server import ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import sqlite3
import tempfile
from threading import Thread
import unittest

from build import HERE, SCRATCH, compile_app
import test_orm_search as search


SOURCE = r'''import json
import orm
import ormsearch

fn run(op: string, index: string, input: string) -> Result {
    path = json.at(input, 0)?
    ids = json.at(input, 1)?
    table = orm.table(path, "books")
    if op == "text" { table = orm.table(path, "codes") }
    scope = orm.where(orm.where(table, "tenant", "red"), "visible", "1")
    columns = "id, title"
    if op == "many" || op == "undo" || op == "all" || op == "bad-size" {
        ormsearch.install(path)?
        if op == "all" { return ormsearch.enqueueAll(scope, index, columns, 2) }
        if op == "bad-size" { return ormsearch.enqueueAll(scope, index, columns, 101) }
        if op == "undo" { orm.begin(path)? }
        count = ormsearch.enqueueMany(scope, index, columns, ids)?
        if op == "undo" { orm.rollback(path)? }
        return success(count)
    }
    if op == "first" { return ormsearch.first(scope, index, columns, "read", 8) }
    if op == "keys" { return ormsearch.keys(scope, index, "read", 0, 8) }
    if op == "nested" { orm.begin(path)? }
    if op == "bad" { columns = "title" }
    if op == "broken" { columns = "id, missing" }
    if op == "paged" { scope = orm.page(scope, 1, 10) }
    before = orm.queryCount()
    rows = ormsearch.models(scope, index, columns, "read", 3, 8)?
    return success("[" + rows + "," + text(orm.queryCount() - before) + "]")
}

fn main() {
    print(run(arg(1), arg(2), arg(3))?)
}
'''


class Provider(search.Fixture):
    def handle_api(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.calls.append((self.command, self.path, body))
        if self.headers.get("Authorization") != "Bearer " + search.READ:
            return self.send(401, {})
        self.send(200, {"hits": self.server.hits, "estimatedTotalHits": 1000, "debug": search.ADMIN})

    do_POST = handle_api


class SearchModels(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        SCRATCH.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(prefix="search-models-", dir=SCRATCH)
        cls.addClassCleanup(tmp.cleanup)
        cls.base = Path(tmp.name)
        cls.exe = cls.base / "client"
        for module in ("orm.vel", "ormsearch.vel", "strings.vel", "support.vel", "searchOutbox.vel"):
            shutil.copyfile(HERE / "starter" / module, cls.base / module)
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
        self.server.hits = [{"id": 2, "visible": 1}, {"id": 9}, {"id": "4", "title": "Stale"},
                            {"id": 3, "tenant": "red"}, {"id": 1}]
        self.path = self.base / (self._testMethodName + ".sqlite")
        self.db = sqlite3.connect(self.path, isolation_level=None)
        self.addCleanup(self.db.close)
        self.db.executescript("""
            CREATE TABLE books (id INTEGER PRIMARY KEY, title TEXT, visible INTEGER, tenant TEXT, private TEXT);
            INSERT INTO books VALUES (1,'One',1,'red','secret'),(2,'Hidden',0,'red','secret'),
                (3,'Other',1,'blue','secret'),(4,'Current',1,'red','secret'),(5,'Five',1,'red','secret');
            CREATE TABLE codes (id TEXT PRIMARY KEY, title TEXT, visible INTEGER, tenant TEXT);
            INSERT INTO codes VALUES ('01','Leading',1,'red'),('a-B','Letters',1,'red');
        """)

    def client(self, op, ids=None, **options):
        return search.Search.invoke(self, op, json.dumps([str(self.path), ids or ""]), **options)

    def queued(self):
        return [r[0] for r in self.db.execute("SELECT doc_id FROM _vx_search_outbox ORDER BY doc_id")]

    def test_scoped_projection_keeps_rank_in_one_query(self):
        self.assertEqual(self.client("models"), [[{"id": 4, "title": "Current"}, {"id": 1, "title": "One"}], 1])
        self.assertEqual(self.server.calls, [
            ("POST", "/indexes/books/search", {"q": "read", "limit": 8, "offset": 3})])
        self.assertEqual(self.client("keys"), [4, 1])
        self.assertEqual(self.client("first"), {"id": 4, "title": "Current"})
        self.db.execute("UPDATE books SET visible=0")
        self.assertEqual(self.client("models"), [[], 1])
        self.assertIsNone(self.client("first"))
        self.server.hits = []
        self.assertEqual(self.client("models"), [[], 0])

    def test_text_keys_and_noncanonical_sql_matches(self):
        self.server.hits = [{"id": "a-B"}, {"id": "01"}]
        self.assertEqual(self.client("text"), [[{"id": "a-B", "title": "Letters"},
                                                {"id": "01", "title": "Leading"}], 1])
        self.assertIn("canonical", self.client("models", ok=False))

    def test_invalid_scope_before_network_and_no_fallback_on_error(self):
        for op in ("nested", "bad", "paged"):
            self.client(op, ok=False)
        self.assertEqual(self.server.calls, [])
        self.client("broken", ok=False)
        for hits in ([{"id": 1}, {"id": "1"}], [{"id": None}], [{}], [{"id": True}],
                     [{"id": -1}], [{"id": 1.5}], [{"id": "no space"}]):
            self.server.hits = hits
            self.client("models", ok=False)

    def test_repair_list_validated_before_writes_and_joins_rollback(self):
        for ids in ("[]", "[1,2,null]", "[1,true]", "[3,3]", r'[1,"\u0031"]',
                    "[-3]", "[0.5]", "{}", "[[]]", '[1,""]', "[", json.dumps(list(range(101)))):
            self.client("many", ids, ok=False)
        self.assertEqual(self.client("undo", '[1,"gone"]'), 2)
        self.assertEqual(self.queued(), [])
        self.assertEqual(self.client("many", ' [1, "gone"] '), 2)
        self.assertEqual(self.queued(), ["1", "gone"])
        self.assertEqual(self.server.calls, [])

    def test_second_statement_failure_rolls_back_first(self):
        self.client("bad-size", ok=False)
        self.db.execute("CREATE TRIGGER reject_late BEFORE INSERT ON _vx_search_outbox "
                        "WHEN NEW.doc_id='17' BEGIN SELECT RAISE(ABORT, 'no room'); END")
        self.client("many", json.dumps(list(range(1, 19))), ok=False)
        self.assertEqual(self.queued(), [])
        self.assertEqual(self.server.calls, [])

    def test_backfill_reads_only_ids_and_preserves_binary_data(self):
        self.db.execute("ALTER TABLE books ADD COLUMN attachment BLOB")
        self.db.execute("UPDATE books SET attachment = X'00FF'")
        self.assertEqual(self.client("all"), 2)
        self.assertEqual(self.queued(), ["1", "4", "5"])
        self.assertEqual(self.db.execute("SELECT DISTINCT attachment FROM books").fetchall(), [(b"\x00\xff",)])
        self.assertEqual(self.server.calls, [])

    def test_backfill_is_bounded_and_resumable(self):
        self.client("bad-size", ok=False)
        self.db.executescript("""
            CREATE TRIGGER add_next AFTER INSERT ON _vx_search_outbox WHEN NEW.doc_id='1'
                BEGIN INSERT OR IGNORE INTO books VALUES (6,'Next',1,'red','secret'); END;
            CREATE TRIGGER reject_late BEFORE INSERT ON _vx_search_outbox WHEN NEW.doc_id='5'
                BEGIN SELECT RAISE(ABORT, 'no room'); END;
        """)
        self.client("all", ok=False)
        self.assertEqual(self.queued(), ["1", "4"])
        self.db.execute("DROP TRIGGER reject_late")
        self.assertEqual(self.client("all"), 2)
        self.assertEqual(self.queued(), ["1", "4", "5", "6"])
        # A fresh backfill inserts ID 6 during its first page. It must stay
        # outside this scan's original upper bound, even on the last page.
        self.db.execute("DELETE FROM _vx_search_outbox")
        self.db.execute("DELETE FROM books WHERE id = 6")
        self.assertEqual(self.client("all"), 2)
        self.assertEqual(self.queued(), ["1", "4", "5"])
        self.assertEqual(self.db.execute("SELECT max(id) FROM books").fetchone(), (6,))
        self.db.execute("UPDATE books SET visible=0")
        self.assertEqual(self.client("all"), 0)
        self.assertEqual(self.server.calls, [])
