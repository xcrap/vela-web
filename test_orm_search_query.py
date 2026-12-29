"""Exercise typed search requests and ranked, scoped eager loads on loopback."""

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
import test_orm_search_hosted as hosted
from test_orm_search_models import Provider
from test_services_production import certificates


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
    if op == "models" || op == "eager" || op == "typesense" || op == "relevance" {
        settings = ormSearchQuery.whereText(settings, "tag", "=", "a OR b")
        settings = ormSearchQuery.whereInteger(settings, "price", ">=", i64(0) - 5)
        settings = ormSearchQuery.whereBoolean(settings, "printed", "!=", false)
        settings = ormSearchQuery.whereIn(settings, "id", "[1,4,5]")
        settings = ormSearchQuery.whereNotIn(settings, "tag", "[\"rare\", \"été\"]")
        if op != "relevance" { settings = ormSearchQuery.orderBy(settings, "price", true) }
        if op == "models" || op == "eager" { settings = ormSearchQuery.orderBy(settings, "id", false) }
    }
    if op == "algolia-values" {
        settings = ormSearchQuery.whereIn(settings, "price", value)
        settings = ormSearchQuery.whereNotIn(settings, "price", "[2,3]")
        settings = ormSearchQuery.whereText(settings, "tag", "=", "-rare")
        settings = ormSearchQuery.whereText(settings, "tag", "!=", "-signed")
        settings = ormSearchQuery.whereIn(settings, "tag", "[\"blue\",\"édition\"]")
        settings = ormSearchQuery.whereBoolean(settings, "printed", "=", true)
    }
    if op == "expanded" {
        for i in 0..11 { settings = ormSearchQuery.whereIn(settings, "tag", value) }
    }
    if op == "field" { settings = ormSearchQuery.whereText(settings, value, "=", "ok") }
    if op == "literal" { settings = ormSearchQuery.whereText(settings, "tag", "=", value) }
    if op == "operator" { settings = ormSearchQuery.whereInteger(settings, "price", value, i64(1)) }
    if op == "sort" { settings = ormSearchQuery.orderBy(settings, value, true) }
    if op == "list" { settings = ormSearchQuery.whereIn(settings, "id", value) }
    if op == "invalid" { settings.clauses = value }
    if op == "fields" { settings.filterable = value }
    if op == "bad-id" { settings = ormSearchQuery.whereInteger(settings, "id", ">", i64(1)) }
    if op == "many-sorts" {
        settings.sortable = "price,title,printed,tag"
        settings = ormSearchQuery.orderBy(settings, "price", true)
        settings = ormSearchQuery.orderBy(settings, "title", true)
        settings = ormSearchQuery.orderBy(settings, "printed", true)
        settings = ormSearchQuery.orderBy(settings, "tag", true)
    }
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
        words = "read"
        if op == "words" { words = value }
        rows = ormSearchQuery.models(scope, index, columns, words, settings, 3, 8)?
    }
    return success("[" + rows + "," + text(orm.queryCount() - before) + "]")
}

fn main() {
    print(run(arg(1), arg(2), arg(3))?)
}
'''


class HostedQuery(hosted.Fixture):
    def algolia(self, body):
        if (self.path not in ("/1/indexes/staging_books/query", "/1/indexes/staging_books_price/query")
                or self.headers.get("X-Algolia-API-Key") != hosted.READ
                or self.headers.get("X-Algolia-Application-Id") != hosted.APP
                or "Authorization" in self.headers or "X-TYPESENSE-API-KEY" in self.headers):
            return self.send(401, {"error": hosted.WRITE})
        rows = [{"objectID": str(row["id"]), **row} for row in self.server.hits]
        if self.server.failed:
            return self.send(200, {"error": hosted.READ, "hits": rows, "nbHits": 100})
        self.send(200, {"hits": rows, "nbHits": 100, "params": hosted.READ})

    def typesense(self, body, lines):
        if (self.path != "/multi_search" or self.headers.get("X-TYPESENSE-API-KEY") != hosted.READ
                or "Authorization" in self.headers):
            return self.send(401, {"error": hosted.WRITE})
        result = {"found": 100, "hits": [{"document": row} for row in self.server.hits]}
        if self.server.failed:
            result = {"error": hosted.READ}
        return self.send(200, {"results": [result]})

    def turbopuffer(self, body):
        if (self.path != "/v2/namespaces/staging_books/query"
                or self.headers.get("Authorization") != "Bearer " + hosted.READ
                or "X-TYPESENSE-API-KEY" in self.headers):
            return self.send(401, {"error": hosted.WRITE})
        return self.send(200, {"error": hosted.READ} if self.server.failed else {"rows": self.server.hits})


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

        context = certificates(cls.base)
        secure = cls.secure = ThreadingHTTPServer(("127.0.0.1", 0), HostedQuery)
        cls.addClassCleanup(secure.server_close)
        secure.socket = context.wrap_socket(secure.socket, server_side=True)
        Thread(target=secure.serve_forever, daemon=True).start()
        cls.addClassCleanup(secure.shutdown)
        cls.origin = f"https://127.0.0.1:{secure.server_port}"
        cls.providers = {}
        for provider in ("algolia", "typesense", "turbopuffer"):
            prefix = "VELA_" + provider.upper() + "_"
            cls.providers[provider] = {
                "VELA_SEARCH_PROVIDER": provider, "VELA_MEILI_API_KEY": hosted.MEILI,
                prefix + "SEARCH_KEY": hosted.READ, prefix + "WRITE_KEY": hosted.WRITE,
                prefix + "ENDPOINT": cls.origin, prefix + "CA": str(cls.base / "ca.pem"),
                prefix + "INDEX_PREFIX": "staging_",
            }
            if provider == "algolia":
                cls.providers[provider][prefix + "APP_ID"] = hosted.APP
            else:
                cls.providers[provider][prefix + "QUERY_BY"] = "title"

    def setUp(self):
        self.server.calls = []
        self.secure.calls = []
        self.secure.failed = False
        self.secure.hits = [{"id": "2"}, {"id": "4", "title": "Stale", "debug": hosted.READ},
                            {"id": "3"}, {"id": "1"}]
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

    def query(self, provider, op, value="", **options):
        return hosted.HostedSearch.invoke(self, provider, op, json.dumps([str(self.path), value]), **options)

    def test_algolia_facet_numeric_and_object_id_filters_use_read_credentials(self):
        self.assertEqual(self.query("algolia", "relevance", VELA_ALGOLIA_WRITE_KEY=None),
                         [[{"id": 4, "title": "Current"}, {"id": 1, "title": "One"}], 1])
        self.assertEqual(self.secure.calls, [("POST", "/1/indexes/staging_books/query", {
            "query": "read", "offset": 3, "length": 8, "attributesToRetrieve": ["id"],
            "attributesToHighlight": [], "attributesToSnippet": [], "numericFilters": ["price >= -5"],
            "facetFilters": ["tag:a OR b", "printed:-false", ["objectID:1", "objectID:4", "objectID:5"],
                             "tag:-rare", "tag:-été"],
        })])

    def test_algolia_membership_exclusion_and_escaped_facet_values(self):
        self.query("algolia", "algolia-values", "[-4611686018427387,4611686018427387]")
        body = self.secure.calls[-1][2]
        self.assertEqual(body["numericFilters"], [
            ["price = -4611686018427387", "price = 4611686018427387"], "price != 2", "price != 3"])
        self.assertEqual(body["facetFilters"], [
            r"tag:\-rare", r"tag:-\-signed", ["tag:blue", "tag:édition"], "printed:true"])
        self.query("algolia", "words", "é" * 256)
        self.assertEqual(self.secure.calls[-1][2]["query"], "é" * 256)

    def test_algolia_only_the_exact_order_uses_an_authorized_replica(self):
        routes = [["books", [["price", "asc"]], "books_cheap"],
                  ["books", [["price", "desc"], ["id", "asc"]], "books_price"]]
        result = self.query("algolia", "eager", VELA_ALGOLIA_REPLICAS=json.dumps(routes))
        self.assertEqual(result, [[
            {"id": 4, "title": "Current", "notes": [{"body": "first"}, {"body": "second"}]},
            {"id": 1, "title": "One", "notes": [{"body": "one"}]}], 2])
        self.assertEqual(self.secure.calls[0][1], "/1/indexes/staging_books_price/query")
        self.assertNotIn("sort", self.secure.calls[0][2])
        self.query("algolia", "plain", VELA_ALGOLIA_REPLICAS=json.dumps(routes))
        self.assertEqual(self.secure.calls[1][1], "/1/indexes/staging_books/query")

    def test_algolia_rejects_bad_routes_and_inputs_before_sending(self):
        order = [["price", "desc"], ["id", "asc"]]
        good = ["books", order, "books_price"]
        for routes in ([], [good, good], [["books", order, "books"]], [["other", order, "books_price"]],
                       [["books", order[::-1], "books_price"]], [["books", order[:1], "books_price"]],
                       [["books", order, "x" * 128]], [["books", order, "../other"]], [["books", None, "books_price"]]):
            with self.subTest(routes=routes):
                error = self.query("algolia", "models", ok=False, VELA_ALGOLIA_REPLICAS=json.dumps(routes))
                self.assertIn("VELA_ALGOLIA_REPLICAS", error)
        for op, value in (("models", ""), ("algolia-values", "[4611686018427388]"),
                          ("algolia-values", '["ten",20]'), ("expanded", json.dumps(["a"] * 100)),
                          ("words", "é" * 257)):
            with self.subTest(op=op, value=value):
                self.query("algolia", op, value, ok=False)
        self.assertEqual(self.secure.calls, [])
        self.assertEqual(self.server.calls, [])

    def test_algolia_disagrees_with_sql_key_in_hit(self):
        self.secure.hits = [{"id": 1}, {"id": 4, "objectID": "5"}]
        self.assertIn("ID mismatch", self.query("algolia", "plain", ok=False))

    def test_typesense_applies_allowlisted_fields_before_the_page(self):
        self.assertEqual(self.query("typesense", "typesense", VELA_TYPESENSE_WRITE_KEY=None),
                         [[{"id": 4, "title": "Current"}, {"id": 1, "title": "One"}], 1])
        self.assertEqual(self.secure.calls, [("POST", "/multi_search", {"searches": [{
            "collection": "staging_books", "q": "read", "query_by": "title", "include_fields": "id",
            "limit": 8, "offset": 3, "sort_by": "price:desc",
            "filter_by": "tag:=`a OR b` && price:>=-5 && printed:!=false && id:=[1,4,5] && tag:!=[`rare`,`été`]",
        }]})])

    def test_turbopuffer_filters_text_when_ordering_by_attributes(self):
        self.assertEqual(self.query("turbopuffer", "eager", VELA_TURBOPUFFER_WRITE_KEY=None), [[
            {"id": 4, "title": "Current", "notes": [{"body": "first"}, {"body": "second"}]},
            {"id": 1, "title": "One", "notes": [{"body": "one"}]}], 2])
        filters = [["tag", "Eq", "a OR b"], ["price", "Gte", -5], ["printed", "NotEq", False],
                   ["id", "In", ["1", "4", "5"]], ["tag", "NotIn", ["rare", "été"]]]
        self.assertEqual(self.secure.calls, [("POST", "/v2/namespaces/staging_books/query", {
            "rank_by": [["price", "desc"], ["id", "asc"]], "limit": 8, "offset": 3,
            "include_attributes": False, "filters": ["And", [*filters, ["title", "ContainsAnyToken", "read"]]],
        })])
        self.query("turbopuffer", "relevance")
        self.assertEqual(self.secure.calls[-1][2], {"rank_by": ["title", "BM25", "read"], "limit": 8,
                                                  "offset": 3, "include_attributes": False, "filters": ["And", filters]})

    def test_unsupported_hosted_expressions_never_send_a_request(self):
        for provider in self.providers:
            for op, value in (("bad-id", ""), ("field", "private"), ("operator", "LIKE"),
                              ("sort", "private"), ("list", "[null]")):
                with self.subTest(provider=provider, op=op):
                    self.query(provider, op, value, ok=False)
            self.query(provider, "plain", ok=False, **{"VELA_" + provider.upper() + "_SEARCH_KEY": None})
        for op, value in (("models", ""), ("many-sorts", ""), ("literal", "a` || price:>1"),
                          ("literal", "*"), ("literal", "a && b")):
            with self.subTest(op=op, value=value):
                self.query("typesense", op, value, ok=False)
        self.assertEqual(self.secure.calls, [])
        self.assertEqual(self.server.calls, [])

    def test_hosted_rejections_and_invalid_rankings_never_return_partial_pages(self):
        for provider in self.providers:
            self.secure.failed = True
            self.query(provider, "plain", ok=False)
            self.secure.failed = False
            for hits in ([{"id": "1"}, {"id": 1}], [{"id": "01"}], [{"id": "1"}] * 9):
                self.secure.hits = hits
                self.query(provider, "plain", ok=False)
        self.assertEqual(self.server.calls, [])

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
        for provider in self.providers:
            self.client("plain", ok=False, VELA_SEARCH_PROVIDER=provider)
        self.assertEqual(self.server.calls, [])

    def test_bad_hits_and_failed_relation_queries_fail_the_whole_page(self):
        self.db.execute("DROP TABLE notes")
        self.client("eager", ok=False)
        for hits in ([{"id": 1}, {"id": "1"}], [{"id": None}], [{}], [{"id": "01"}], [{"id": 1}] * 9):
            self.server.hits = hits
            self.client("models", ok=False)
