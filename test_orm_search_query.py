"""Exercise typed Meilisearch requests and ranked, scoped eager loads on loopback."""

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
from test_orm_search_models import Provider


SOURCE = r'''import json
import orm
import ormSearchQuery

fn run(op: string, index: string, input: string) -> Result {
    path = json.at(input, 0)?
    value = json.at(input, 1)?
    scope = orm.where(orm.where(orm.table(path, "books"), "tenant", "red"), "visible", "1")
    columns = "id,title"
    if op == "transaction" { orm.begin(path)? }
    if op == "paged" { scope = orm.page(scope, 1, 2) }
    if op == "projection" { columns = "title" }
    settings = ormSearchQuery.options("tag, price, printed", "price,id")
    if op == "models" || op == "eager" {
        settings = ormSearchQuery.whereText(settings, "tag", "=", "a OR b")
        settings = ormSearchQuery.whereInteger(settings, "price", ">=", i64(0) - 5)
        settings = ormSearchQuery.whereBoolean(settings, "printed", "!=", false)
        settings = ormSearchQuery.whereIn(settings, "id", "[1,4,5]")
        settings = ormSearchQuery.whereNotIn(settings, "tag", "[\"rare\", \"été\"]")
        settings = ormSearchQuery.orderBy(settings, "price", true)
        settings = ormSearchQuery.orderBy(settings, "id", false)
    }
    if op == "field" { settings = ormSearchQuery.whereText(settings, value, "=", "ok") }
    if op == "literal" { settings = ormSearchQuery.whereText(settings, "tag", "=", value) }
    if op == "operator" { settings = ormSearchQuery.whereInteger(settings, "price", value, i64(1)) }
    if op == "sort" { settings = ormSearchQuery.orderBy(settings, value, true) }
    if op == "list" { settings = ormSearchQuery.whereIn(settings, "id", value) }
    if op == "invalid" { settings.clauses = value }
    if op == "fields" { settings.filterable = value }
    if op == "duplicate" {
        settings = ormSearchQuery.orderBy(settings, "id", false)
        settings = ormSearchQuery.orderBy(settings, "id", true)
    }
    if op == "count" {
        for i in 0..17 { settings = ormSearchQuery.whereInteger(settings, "price", "<", i64(i)) }
    }
    before = orm.queryCount()
    rows = ""
    if op == "eager" {
        visible = orm.matching(orm.children("notes", "book_id"), "tenant", "red")
        relation = orm.columns(visible, "body")
        rows = ormSearchQuery.eager(scope, index, columns, "read", settings, 3, 8, relation)?
    } else {
        rows = ormSearchQuery.models(scope, index, columns, "read", settings, 3, 8)?
    }
    return success("[" + rows + "," + text(orm.queryCount() - before) + "]")
}

fn main() {
    print(run(arg(1), arg(2), arg(3))?)
}
'''


class SearchQuery(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        SCRATCH.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(prefix="search-query-", dir=SCRATCH)
        cls.addClassCleanup(tmp.cleanup)
        cls.base = Path(tmp.name)
        cls.exe = cls.base / "client"
        for module in ("orm.vel", "ormsearch.vel", "strings.vel", "support.vel", "searchOutbox.vel",
                       "ormSearchQuery.vel"):
            shutil.copyfile(HERE / "starter" / module, cls.base / module)
        (cls.base / "main.vel").write_text(SOURCE)
        compile_app(cls.base, cls.exe)
        server = cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Provider)
        cls.addClassCleanup(server.server_close)
        Thread(target=server.serve_forever, daemon=True).start()
        cls.addClassCleanup(server.shutdown)
        cls.env = {"HOME": tmp.name, "TMPDIR": tmp.name, "PATH": os.environ["PATH"],
                   "VELA_ENV": "testing", "VELA_MEILI_ENDPOINT": f"http://127.0.0.1:{server.server_port}",
                   "VELA_MEILI_SEARCH_KEY": search.READ, "VELA_MEILI_API_KEY": search.ADMIN}

    def setUp(self):
        self.server.calls = []
        self.server.hits = [{"id": 2}, {"id": 9}, {"id": "4", "title": "Stale", "private": "do not leak"},
                            {"id": 3, "tenant": "red"}, {"id": 1}, {"id": 5}]
        self.path = self.base / (self._testMethodName + ".sqlite")
        self.db = sqlite3.connect(self.path, isolation_level=None)
        self.addCleanup(self.db.close)
        self.db.executescript("""
            CREATE TABLE books (id INTEGER PRIMARY KEY, title TEXT, visible INTEGER, tenant TEXT, private TEXT);
            INSERT INTO books VALUES (1,'One',1,'red','secret'),(2,'Hidden',0,'red','secret'),
                (3,'Other',1,'blue','secret'),(4,'Current',1,'red','secret'),(5,'Five',1,'red','secret');
            CREATE TABLE notes (id INTEGER PRIMARY KEY, book_id INTEGER, body TEXT, tenant TEXT);
            INSERT INTO notes VALUES (1,1,'one','red'),(2,2,'hidden','red'),(3,4,'secret','blue'),
                (4,4,'first','red'),(5,4,'second','red');
        """)

    def client(self, op, value="", **options):
        return search.Search.invoke(self, op, json.dumps([str(self.path), value]), **options)

    def test_request_carries_bounded_filters_sort_and_paging_and_preserves_scope(self):
        self.assertEqual(self.client("models"), [[{"id": 4, "title": "Current"}, {"id": 1, "title": "One"},
                                                   {"id": 5, "title": "Five"}], 1])
        self.assertEqual(self.server.calls, [("POST", "/indexes/books/search", {
            "q": "read", "limit": 8, "offset": 3, "attributesToRetrieve": ["id"],
            "filter": ['tag = "a OR b"', "price >= -5", "printed != false", "id IN [1, 4, 5]",
                       'tag NOT IN ["rare", "été"]'],
            "sort": ["price:desc", "id:asc"],
        })])
        self.client("plain")
        self.assertEqual(self.server.calls[-1][2], {"q": "read", "limit": 8, "offset": 3,
                                                     "attributesToRetrieve": ["id"]})

    def test_eager_loads_one_relation_query_in_rank_order(self):
        self.assertEqual(self.client("eager"), [[
            {"id": 4, "title": "Current", "notes": [{"body": "first"}, {"body": "second"}]},
            {"id": 1, "title": "One", "notes": [{"body": "one"}]},
            {"id": 5, "title": "Five", "notes": []},
        ], 2])
        self.db.execute("UPDATE books SET visible=0")
        self.assertEqual(self.client("eager"), [[], 1])
        self.server.hits = []
        self.assertEqual(self.client("eager"), [[], 0])

    def test_malformed_filters_and_field_names_never_reach_provider(self):
        for op, values in {
            "field": ["private", "id OR price", "id:asc", ""],
            "sort": ["tag", "price:asc"],
            "fields": ["tag,tag", "a,private)", "0field", "tag,"],
            "literal": ['" OR id = 1', "x'y", "back\\slash", "line\nbreak", "x" * 513],
            "operator": ["LIKE", "!= 1 OR id =", ""],
            "list": ['[]', '["x\\"y"]', '[null]', '[true]', '[{}]', '[1.5]', '[1,]', '1',
                     json.dumps(list(range(101)))],
            "invalid": ['"private = 1"', '["integer","price","=","1 OR id=3"]', '["sort","id","x",""]'],
        }.items():
            for value in values:
                with self.subTest(op=op, value=value):
                    self.client(op, value, ok=False)
        self.assertEqual(self.server.calls, [])

    def test_invalid_queries_and_unsupported_providers_never_fall_back(self):
        for op in ("transaction", "paged", "projection", "count", "duplicate"):
            self.client(op, ok=False)
        for provider in ("typesense", "algolia", "turbopuffer"):
            self.assertIn("require Meilisearch", self.client("models", ok=False, VELA_SEARCH_PROVIDER=provider))
        self.assertEqual(self.server.calls, [])

    def test_bad_hits_and_failed_relation_queries_fail_the_whole_page(self):
        self.db.execute("DROP TABLE notes")
        self.client("eager", ok=False)
        for hits in ([{"id": 1}, {"id": "1"}], [{"id": None}], [{}], [{"id": "01"}], [{"id": 1}] * 9):
            self.server.hits = hits
            self.client("models", ok=False)
