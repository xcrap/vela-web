"""Local TLS fixtures for Algolia, Typesense and Turbopuffer with synthetic keys."""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import sqlite3
import ssl
import subprocess
import tempfile
from threading import Thread
import unittest

from build import compile_app

HERE = Path(__file__).resolve().parent
SCRATCH = HERE.parents[1] / ".build"
WRITE = "synthetic-write-token"
READ = "synthetic-read-token"
MEILI = "synthetic-meili-token"
APP = "SYNTH42"
QUERY = 'São "Pico" & / ?\n🐋'

SOURCE = r'''import orm
import ormsearch
import json

fn run(op: string, index: string, input: string) -> Result {
    if op == "models" {
        scope = orm.where(orm.table(input, "books"), "visible", "1")
        return ormsearch.models(scope, index, "id, title", "Stale", 0, 3)
    }
    if op == "deliver" {
        books = orm.table(input, "books")
        report = ormsearch.drain(books, index, "id, title", 1)?
        return success("[" + text(report.succeeded) + "," + text(report.pending) + "," + text(report.failed) + "]")
    }
    if op == "stage" {
        ormsearch.install(input)?
        return ormsearch.durable(orm.table(input, "books"), index, "id, title", fn[](db) {
            return orm.insert(db, "books", "{\"id\":1,\"title\":\"Atlas\",\"private\":\"omit\"}")
        })
    }
    if op == "page" { return ormsearch.page(index, input, 1, 2) }
    if op == "search" { return ormsearch.search(index, input, 1) }
    if op == "task" { return ormsearch.task(index, input) }
    if op == "delete" { return ormsearch.delete(index, input) }
    if op == "update" { return ormsearch.update(index, input) }
    if op == "bad-limit" { return ormsearch.search(index, input, 101) }
    if op == "bad-offset" { return ormsearch.page(index, input, 1000001, 1) }
    if op == "last-page" { return ormsearch.page(index, input, 900, 100) }
    if op == "past-end" { return ormsearch.page(index, input, 901, 100) }
    if op == "too-large" {
        body = "x"
        for i in 0..19 { body = body + body }
        return ormsearch.update(index, "{\"id\":1,\"text\":" + json.quote(body) + "}")
    }
    if op == "publish" {
        db = ":memory:"
        orm.schema(db, "CREATE TABLE books (id INTEGER PRIMARY KEY, title TEXT NOT NULL, private TEXT NOT NULL)")?
        orm.insert(db, "books", "{\"id\":1,\"title\":\"Ocean islands 🐋\",\"private\":\"sensitive\"}")?
        orm.insert(db, "books", "{\"id\":2,\"title\":\"Not published\",\"private\":\"other\"}")?
        query = orm.where(orm.table(db, "books"), "id", "1")
        return ormsearch.indexPage(query, index, "id, title")
    }
    return failure("Unknown test command")
}

fn main() {
    print(run(arg(1), arg(2), arg(3))?)
}
'''


class Fixture(BaseHTTPRequestHandler):
    def handle(self):
        try:
            super().handle()
        except (BrokenPipeError, ConnectionResetError):
            # A TLS name mismatch closes the connection before any HTTP request.
            if hasattr(self, "raw_requestline"):
                raise

    def log_message(self, *_):
        pass

    def send(self, code, payload, length=True):
        data = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        self.send_response(code)
        if code == 307:
            self.send_header("Location", "/credential-capture")
        self.send_header("Content-Type", "application/json")
        if length:
            self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        try:
            self.wfile.write(data)
        except OSError:
            pass  # The client closes as soon as the bounded reader refuses a response.

    def handle_api(self):
        n = int(self.headers.get("content-length", "0"))
        raw = self.rfile.read(n).decode() if n else ""
        lines = "/documents/import?" in self.path
        body = [json.loads(line) for line in raw.split("\n")] if lines else json.loads(raw) if raw else None
        self.server.calls.append((self.command, self.path, body))
        if MEILI in str(self.headers):
            return self.send(400, {})
        if self.path.startswith("/1/indexes/"):
            return self.algolia(body)
        if self.path.startswith("/v2/namespaces/"):
            return self.turbopuffer(body)
        return self.typesense(body, lines)

    do_PUT = do_POST = do_DELETE = do_GET = handle_api

    def results(self, query, result, wrap=lambda result: result):
        if query == "redirect":
            return self.send(307, {})
        if query == "secret":
            return self.send(403, {"message": WRITE + " " + READ})
        if query == "malformed":
            return self.send(200, b"{")
        if query in ("large", "advertised"):
            return self.send(200, b"x" * (1024 * 1024 + 1), length=query == "advertised")
        if query == "wrong-hit":
            result["hits"] = ["bad"]
        if query == "too-many":
            result["hits"] *= 2
        return self.send(200, wrap(result))

    def algolia(self, body):
        search = self.path.endswith("/query")
        if (self.headers.get("X-Algolia-Application-Id") != APP or
                self.headers.get("X-Algolia-API-Key") != (READ if search else WRITE) or
                self.headers.get("Content-Type") != "application/json" or "Authorization" in self.headers):
            return self.send(401, {"message": "Unexpected credentials " + WRITE})
        if search:
            return self.results(body["query"], {"hits": [{"objectID": "1", "id": 1, "title": body["query"]}],
                                                "nbHits": 5, "page": 0, "params": READ})
        if self.path.startswith("/1/indexes/staging_bad/"):
            return self.send(200, {"taskID": True})
        if "/task/" in self.path:
            uid = int(self.path.rsplit("/", 1)[1])
            status = {7: "notPublished", 8: "unknown"}.get(uid, "published")
            return self.send(200, {"status": status, "pendingTask": uid == 7, "message": WRITE})
        return self.send(200, {"taskID": 1234567890123, "objectIDs": ["1"], "deletedAt": WRITE})

    def typesense(self, body, lines):
        search = self.path == "/multi_search"
        if (self.headers.get("X-TYPESENSE-API-KEY") != (READ if search else WRITE) or
                self.headers.get("Content-Type") != ("text/plain" if lines else "application/json") or
                "Authorization" in self.headers):
            return self.send(401, {"message": "Unexpected credentials " + WRITE})
        if search:
            query = body["searches"][0]["q"]
            if query == "failed":
                return self.send(200, {"results": [{"code": 404, "error": "Not found " + READ}]})
            result = {"found": 3, "out_of": 9, "page": 1, "request_params": {"q": READ},
                      "hits": [{"document": {"id": "1", "title": query}, "highlights": [READ], "text_match": 7}]}
            return self.results(query, result, lambda result: {"results": [result]})
        if lines:
            replies = [{"success": True} if row.get("title") != "reject" else
                       {"success": False, "error": WRITE, "document": json.dumps(row)} for row in body]
            return self.send(200, "\n".join(map(json.dumps, replies)).encode())
        removed = self.path.rsplit("/", 1)[1]
        return self.send(200, {"id": "other" if removed == "mismatch" else removed, "secret": WRITE})

    def turbopuffer(self, body):
        search = self.path.endswith("/query")
        if (self.command != "POST" or not isinstance(body, dict) or
                self.headers.get("Authorization") != "Bearer " + (READ if search else WRITE) or
                self.headers.get("Content-Type") != "application/json" or
                "X-TYPESENSE-API-KEY" in self.headers or "X-Algolia-API-Key" in self.headers):
            return self.send(401, {"message": "Unexpected credentials " + WRITE})
        if search:
            query = body["rank_by"][2]
            rows = [{"id": key, "title": query, "$dist": score}
                    for key, score in (("foo", 0.3), ("bar", 0.2), ("baz", 0.1))]
            if query == "missing-id":
                del rows[0]["id"]
            if query == "duplicate-id":
                rows[1]["id"] = rows[0]["id"]
            if query == "error":
                return self.send(200, {"rows": [], "error": READ})
            if query == "wrong-rows":
                return self.send(200, {"rows": {}, "detail": READ})
            return self.results(query, {"hits": rows[:body["top_k"]]},
                                lambda result: {"rows": result["hits"], "billing": {"detail": READ}})
        rows = body.get("upsert_rows") or body.get("patch_rows") or body.get("deletes", [])
        count = len(rows)
        if self.path.endswith("/staging_bad"):
            count = True
        if self.path.endswith("/staging_partial") or rows == ["absent"]:
            count -= 1
        status = "failed" if self.path.endswith("/staging_failed") else "OK"
        return self.send(200, {"status": status, "rows_affected": count, "billing": {"detail": WRITE}})


class HostedSearch(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        SCRATCH.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(prefix="orm-search-hosted-", dir=SCRATCH)
        cls.addClassCleanup(tmp.cleanup)
        cls.base = Path(tmp.name)
        cls.exe = cls.base / "client"
        for module in ("orm.vel", "ormsearch.vel", "searchOutbox.vel", "strings.vel", "support.vel"):
            shutil.copyfile(HERE / "starter" / module, cls.base / module)
        (cls.base / "main.vel").write_text(SOURCE)
        compile_app(cls.base, cls.exe)
        config, cert, key = [cls.base / name for name in ("local.cnf", "local.crt", "local.key")]
        config.write_text("[req]\ndistinguished_name=dn\nprompt=no\nx509_extensions=ext\n"
                          "[dn]\nCN=127.0.0.1\n[ext]\nsubjectAltName=IP:127.0.0.1\n"
                          "extendedKeyUsage=serverAuth\n")
        subprocess.run(["/usr/bin/openssl", "req", "-config", config, "-newkey", "rsa:2048", "-nodes",
                        "-x509", "-days", "1", "-keyout", key, "-out", cert], cwd=cls.base,
                       env={"HOME": tmp.name, "PATH": os.environ["PATH"]},
                       capture_output=True, check=True, timeout=15)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(cert, key)
        server = cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Fixture)
        server.socket = context.wrap_socket(server.socket, server_side=True)
        cls.addClassCleanup(server.server_close)
        Thread(target=server.serve_forever, daemon=True).start()
        cls.addClassCleanup(server.shutdown)
        cls.origin = f"https://127.0.0.1:{server.server_port}"
        # Meilisearch credentials stay in the environment and must never be sent.
        cls.env = {"HOME": tmp.name, "TMPDIR": tmp.name, "PATH": os.environ["PATH"],
                   "VELA_ENV": "testing", "VELA_MEILI_API_KEY": MEILI}
        cls.providers = {
            "algolia": {"VELA_SEARCH_PROVIDER": "algolia", "VELA_ALGOLIA_APP_ID": APP,
                        "VELA_ALGOLIA_ENDPOINT": cls.origin, "VELA_ALGOLIA_CA": str(cert),
                        "VELA_ALGOLIA_WRITE_KEY": WRITE, "VELA_ALGOLIA_SEARCH_KEY": READ,
                        "VELA_ALGOLIA_INDEX_PREFIX": "staging_"},
            "typesense": {"VELA_SEARCH_PROVIDER": "typesense", "VELA_TYPESENSE_ENDPOINT": cls.origin,
                          "VELA_TYPESENSE_CA": str(cert), "VELA_TYPESENSE_WRITE_KEY": WRITE,
                          "VELA_TYPESENSE_SEARCH_KEY": READ, "VELA_TYPESENSE_INDEX_PREFIX": "staging_",
                          "VELA_TYPESENSE_QUERY_BY": "title,summary"},
            "turbopuffer": {"VELA_SEARCH_PROVIDER": "turbopuffer", "VELA_TURBOPUFFER_ENDPOINT": cls.origin,
                            "VELA_TURBOPUFFER_CA": str(cert), "VELA_TURBOPUFFER_WRITE_KEY": WRITE,
                            "VELA_TURBOPUFFER_SEARCH_KEY": READ, "VELA_TURBOPUFFER_INDEX_PREFIX": "staging_",
                            "VELA_TURBOPUFFER_QUERY_BY": "title"},
        }

    def setUp(self):
        self.server.calls = []

    # Pass None to remove a variable from the provider's configuration.
    def invoke(self, provider, op, value="", *, index="books", ok=True, **environment):
        env = dict(self.env, **self.providers[provider])
        env.update(environment)
        env = {name: setting for name, setting in env.items() if setting is not None}
        result = subprocess.run([self.exe, op, index, value], env=env, cwd=self.base,
                                capture_output=True, text=True, timeout=8)
        self.assertEqual(result.returncode, 0 if ok else 1, result.stderr)
        for token in (READ, WRITE, MEILI):
            self.assertNotIn(token, result.stdout + result.stderr)
        return json.loads(result.stdout) if ok else result.stderr

    def test_ranked_models_across_provider_envelopes(self):
        db = self.base / "ranked.sqlite"
        connection = sqlite3.connect(db, isolation_level=None)
        self.addCleanup(connection.close)
        connection.executescript("""
            CREATE TABLE books (id TEXT PRIMARY KEY, title TEXT, visible INTEGER);
            INSERT INTO books VALUES ('1','Current',1),('baz','Last',1),('bar','Hidden',0),('foo','First',1);
        """)
        for provider in self.providers:
            with self.subTest(provider=provider):
                expected = [{"id": "1", "title": "Current"}]
                if provider == "turbopuffer":
                    expected = [{"id": "foo", "title": "First"}, {"id": "baz", "title": "Last"}]
                self.assertEqual(self.invoke(provider, "models", db), expected)

    def test_outbox_waits_for_publication_only_on_async_providers(self):
        for provider in self.providers:
            with self.subTest(provider=provider):
                self.server.calls = []
                db = self.base / (provider + ".sqlite")
                connection = sqlite3.connect(db, isolation_level=None)
                self.addCleanup(connection.close)
                connection.execute("CREATE TABLE books (id INTEGER PRIMARY KEY, title TEXT, private TEXT)")
                self.assertEqual(self.invoke(provider, "stage", db), 1)
                self.assertFalse(self.server.calls)
                batch = self.invoke(provider, "deliver", db)
                self.assertEqual(len(self.server.calls), 1)
                self.assertIn("Atlas", str(self.server.calls[0]))
                self.assertNotIn("omit", str(self.server.calls[0]))
                if provider == "algolia":
                    self.assertEqual(batch, [0, 1, 0])
                    self.assertEqual(connection.execute("SELECT task_uid FROM _vx_search_outbox").fetchall(),
                                     [("1234567890123",)])
                    connection.execute("UPDATE _vx_search_outbox SET available_at=0")
                    batch = self.invoke(provider, "deliver", db)
                    self.assertEqual(self.server.calls[-1], ("GET", "/1/indexes/staging_books/task/1234567890123", None))
                self.assertEqual(batch, [1, 0, 0])
                self.assertFalse(connection.execute("SELECT 1 FROM _vx_search_outbox").fetchall())

    def test_algolia_batches_receipts_and_tasks(self):
        accepted = {"taskUid": 1234567890123, "indexUid": "books", "status": "enqueued"}
        self.assertEqual(self.invoke("algolia", "publish"), accepted)
        update = [{"id": 1, "title": "Atlantic"}, {"id": "ref_1", "title": "🌊", "tags": ["a", {"id": 9}]}]
        self.assertEqual(self.invoke("algolia", "update", json.dumps(update), VELA_ALGOLIA_SEARCH_KEY=None),
                         accepted)
        self.assertEqual(self.invoke("algolia", "delete", "ref_1"), accepted)
        self.assertEqual(self.invoke("algolia", "task", "1234567890123"),
                         {"uid": 1234567890123, "indexUid": "books", "status": "succeeded"})
        self.assertEqual(self.invoke("algolia", "task", "7"), {"uid": 7, "indexUid": "books", "status": "processing"})
        batch = "/1/indexes/staging_books/batch"
        self.assertEqual(self.server.calls, [
            ("POST", batch, {"requests": [{"action": "updateObject",
                                           "body": {"objectID": "1", "id": 1, "title": "Ocean islands 🐋"}}]}),
            ("POST", batch, {"requests": [{"action": "partialUpdateObject", "body": dict(row, objectID=str(row["id"]))}
                                          for row in update]}),
            ("DELETE", "/1/indexes/staging_books/ref_1", None),
            ("GET", "/1/indexes/staging_books/task/1234567890123", None),
            ("GET", "/1/indexes/staging_books/task/7", None),
        ])

    def test_algolia_search_uses_only_the_read_key(self):
        result = self.invoke("algolia", "page", QUERY, VELA_ALGOLIA_WRITE_KEY=None)
        self.assertEqual(result, {"hits": [{"objectID": "1", "id": 1, "title": QUERY}], "offset": 1, "limit": 2,
                                  "total": 5})
        self.assertEqual(self.server.calls, [("POST", "/1/indexes/staging_books/query", {
            "query": QUERY, "offset": 1, "length": 2, "attributesToHighlight": [], "attributesToSnippet": []})])

    def test_typesense_imports_and_deletes(self):
        done = {"indexUid": "books", "status": "succeeded"}
        self.assertEqual(self.invoke("typesense", "publish"), done)
        update = [{"id": 1, "title": "Atlantic"}, {"id": "ref_1", "title": "🌊", "tags": ["a", {"id": 9}]}]
        self.assertEqual(self.invoke("typesense", "update", json.dumps(update), VELA_TYPESENSE_SEARCH_KEY=None), done)
        self.assertEqual(self.invoke("typesense", "delete", "ref_1"), done)
        partial = [{"id": 1, "title": "reject"}, {"id": 2}]
        self.assertIn("rejected 1 of 2", self.invoke("typesense", "update", json.dumps(partial), ok=False))
        self.invoke("typesense", "delete", "mismatch", ok=False)
        self.assertIn("no tasks", self.invoke("typesense", "task", "1", ok=False))
        imports = "/collections/staging_books/documents/import?action="
        self.assertEqual(self.server.calls, [
            ("POST", imports + "upsert", [{"id": "1", "title": "Ocean islands 🐋"}]),
            ("POST", imports + "emplace", [dict(row, id=str(row["id"])) for row in update]),
            ("DELETE", "/collections/staging_books/documents/ref_1", None),
            ("POST", imports + "emplace", [{"id": "1", "title": "reject"}, {"id": "2"}]),
            ("DELETE", "/collections/staging_books/documents/mismatch", None),
        ])

    def test_typesense_search_returns_documents(self):
        result = self.invoke("typesense", "page", QUERY, VELA_TYPESENSE_WRITE_KEY=None)
        self.assertEqual(result, {"hits": [{"id": "1", "title": QUERY}], "offset": 1, "limit": 2, "total": 3})
        self.invoke("typesense", "search", "failed", ok=False)
        search = {"collection": "staging_books", "q": QUERY, "query_by": "title,summary", "offset": 1, "limit": 2}
        self.assertEqual(self.server.calls[0], ("POST", "/multi_search", {"searches": [search]}))
        self.assertEqual(len(self.server.calls), 2)

    def test_turbopuffer_upsert_patch_and_idempotent_delete(self):
        done = {"indexUid": "books", "status": "succeeded"}
        self.assertEqual(self.invoke("turbopuffer", "publish", VELA_TURBOPUFFER_SEARCH_KEY=None), done)
        updates = [{"id": 1, "title": "Atlantic"}, {"id": "ref_1", "title": "🌊"}]
        self.assertEqual(self.invoke("turbopuffer", "update", json.dumps(updates)), done)
        for key in ("ref_1", "absent"):
            self.assertEqual(self.invoke("turbopuffer", "delete", key, VELA_TURBOPUFFER_QUERY_BY=None), done)
        self.assertIn("no tasks", self.invoke("turbopuffer", "task", "1", ok=False))
        target = "/v2/namespaces/staging_books"
        schema = {"title": {"type": "string", "full_text_search": True}}
        self.assertEqual(self.server.calls, [
            ("POST", target, {"schema": schema, "upsert_rows": [{"id": "1", "title": "Ocean islands 🐋"}]}),
            ("POST", target, {"schema": schema, "patch_rows": [dict(row, id=str(row["id"])) for row in updates]}),
            ("POST", target, {"deletes": ["ref_1"]}),
            ("POST", target, {"deletes": ["absent"]}),
        ])

    def test_turbopuffer_bm25_pagination(self):
        result = self.invoke("turbopuffer", "page", QUERY, VELA_TURBOPUFFER_WRITE_KEY=None)
        self.assertEqual(result, {"hits": [{"id": "bar", "title": QUERY}, {"id": "baz", "title": QUERY}],
                                  "offset": 1, "limit": 2})
        self.assertEqual(self.invoke("turbopuffer", "last-page", QUERY), {"hits": [], "offset": 900, "limit": 100})
        self.invoke("turbopuffer", "past-end", QUERY, ok=False)
        self.assertEqual(self.server.calls, [
            ("POST", "/v2/namespaces/staging_books/query",
             {"rank_by": ["title", "BM25", QUERY], "include_attributes": True, "top_k": count})
            for count in (3, 1000)])

    def test_turbopuffer_incomplete_receipts_and_invalid_rows(self):
        self.invoke("turbopuffer", "update", '[{"id":1,"title":"A"},{"id":2,"title":"B"}]',
                    index="partial", ok=False)
        for index in ("bad", "failed"):
            self.invoke("turbopuffer", "delete", "1", index=index, ok=False)
        for query in ("missing-id", "wrong-rows", "error"):
            self.invoke("turbopuffer", "search", query, ok=False)
        self.invoke("turbopuffer", "page", "duplicate-id", ok=False)
        self.assertEqual(len(self.server.calls), 7)

    def test_verified_tls_and_explicit_configuration(self):
        port = self.server.server_port
        for provider in self.providers:
            prefix = "VELA_" + provider.upper() + "_"
            cases = [
                ({prefix + "CA": None}, "Search transport failed"),
                ({prefix + "ENDPOINT": f"https://localhost:{port}"}, "Search transport failed"),
                ({prefix + "ENDPOINT": f"http://127.0.0.1:{port}"}, prefix + "ENDPOINT"),
                ({prefix + "ENDPOINT": self.origin + "/path"}, prefix + "ENDPOINT"),
                ({prefix + "SEARCH_KEY": None}, prefix + "SEARCH_KEY"),
                ({prefix + "SEARCH_KEY": WRITE}, prefix + "SEARCH_KEY"),
                ({prefix + "SEARCH_KEY": "bad\r\nToken"}, prefix + "SEARCH_KEY"),
                ({prefix + "CA": "local.crt"}, prefix + "CA"),
                ({prefix + "INDEX_PREFIX": "../"}, prefix + "INDEX_PREFIX"),
                ({"VELA_SEARCH_PROVIDER": "elastic"}, "Invalid VELA_SEARCH_PROVIDER"),
                ({"VELA_SEARCH_PROVIDER": ""}, "Invalid VELA_SEARCH_PROVIDER"),
                ({"VELA_SEARCH_PROVIDER": None}, "Invalid VELA_MEILI configuration"),
            ]
            if provider == "algolia":
                cases.append(({"VELA_ALGOLIA_APP_ID": "bad app"}, "VELA_ALGOLIA_APP_ID"))
            elif provider == "typesense":
                cases += [({"VELA_TYPESENSE_QUERY_BY": None}, "VELA_TYPESENSE_QUERY_BY"),
                          ({"VELA_TYPESENSE_QUERY_BY": "title,"}, "VELA_TYPESENSE_QUERY_BY")]
            else:
                cases += [({prefix + "QUERY_BY": field}, prefix + "QUERY_BY")
                          for field in (None, "id", "title,summary")]
                cases += [({prefix + "ENDPOINT": None, prefix + "REGION": region}, prefix + "REGION")
                          for region in (None, "region.example.test")]
                self.assertIn(prefix + "QUERY_BY", self.invoke(provider, "publish", ok=False,
                                                                VELA_TURBOPUFFER_QUERY_BY=None))
            for options, message in cases:
                with self.subTest(provider=provider, options=options):
                    self.assertIn(message, self.invoke(provider, "search", "trusted", ok=False, **options))
            for options in ({prefix + "WRITE_KEY": None}, {prefix + "WRITE_KEY": READ}):
                with self.subTest(provider=provider, options=options):
                    self.assertIn(prefix + "WRITE_KEY", self.invoke(provider, "delete", "1", ok=False, **options))
        self.assertEqual(self.server.calls, [])

    def test_local_rejections(self):
        documents = ("[]", "false", '{"title":"x"}', '{"id":true}', '{"id":1.5}', '{"id":-1}', '{"id":""}',
                     '{"id":"a/"}', '[{"id":1},{"id":"1"}]', '{"id":1,"id":2}', '[{"id":1},2]',
                     '{"id":12345678901234567}', json.dumps([{"id": i} for i in range(101)]))
        for provider in self.providers:
            for op, value in (("bad-limit", ""), ("bad-offset", ""), ("too-large", ""), ("search", "x" * 4097),
                              ("delete", ""), ("delete", "../x"), ("delete", "x%2Fy")):
                with self.subTest(provider=provider, op=op, value=value[:12]):
                    self.invoke(provider, op, value, ok=False)
            for data in documents:
                with self.subTest(provider=provider, data=data[:24]):
                    self.invoke(provider, "update", data, ok=False)
            # The configured prefix counts toward the 128-byte index name limit.
            for index in ("../x", "bad?token", "x" * 121):
                with self.subTest(provider=provider, index=index[:12]):
                    self.assertIn("Invalid search index", self.invoke(provider, "search", "ok", index=index, ok=False))
        for uid in ("001", "1/other", "12345678901234567", ""):
            self.invoke("algolia", "task", uid, ok=False)
        self.invoke("algolia", "update", '{"id":1,"objectID":"2"}', ok=False)
        self.invoke("turbopuffer", "search", "", ok=False)
        self.invoke("turbopuffer", "publish", VELA_TURBOPUFFER_QUERY_BY="summary", ok=False)
        self.invoke("turbopuffer", "update", '{"id":1,"title":9}', ok=False)
        self.invoke("turbopuffer", "update", '{"id":1,"$dist":1}', ok=False)
        self.assertEqual(self.server.calls, [])

    def test_invalid_responses_omit_provider_text(self):
        queries = ("secret", "redirect", "malformed", "wrong-hit", "too-many", "large", "advertised")
        for provider in self.providers:
            for query in queries:
                with self.subTest(provider=provider, query=query):
                    self.invoke(provider, "search", query, ok=False)
        self.invoke("algolia", "delete", "1", index="bad", ok=False)
        self.invoke("algolia", "task", "8", ok=False)
        self.assertEqual([path for _, path, _ in self.server.calls],
                         ["/1/indexes/staging_books/query"] * 7 + ["/multi_search"] * 7 +
                         ["/v2/namespaces/staging_books/query"] * 7 +
                         ["/1/indexes/staging_bad/1", "/1/indexes/staging_books/task/8"])


if __name__ == "__main__":
    unittest.main()
