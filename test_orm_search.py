"""Loopback Meilisearch-compatible fixture with synthetic, index-scoped keys."""

from contextlib import closing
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
ADMIN = "synthetic-document-token"
READ = "synthetic-search-token"

SOURCE = r'''import orm
import ormsearch
import json

fn writeBooks(db: string) -> Result {
    orm.insert(db, "books", "{\"title\":\"Draft\",\"private\":\"sensitive\"}")?
    first = orm.where(orm.table(db, "books"), "id", "1")
    orm.begin(db)?
    orm.update(first, "{\"title\":\"Final\"}")?
    orm.commit(db)?
    orm.begin(db)?
    orm.insert(db, "books", "{\"id\":9,\"title\":\"Discarded\"}")?
    orm.rollback(db)?
    orm.insertMany(db, "books", "[{\"id\":2,\"title\":\"Hide\"},{\"id\":3,\"title\":\"Remove\"}]")?
    orm.update(orm.where(orm.table(db, "books"), "id", "2"), "{\"visible\":0}")?
    orm.delete(orm.where(orm.table(db, "books"), "id", "3"))?
    orm.delete(orm.where(orm.table(db, "books"), "id", "4"))?
    return success("saved")
}

fn synchronize(op: string, index: string, db: string) -> Result {
    orm.schema(db, "CREATE TABLE books (id INTEGER PRIMARY KEY, title TEXT NOT NULL, private TEXT, visible INTEGER DEFAULT 1)")?
    table = orm.table(db, "books")
    public = orm.where(table, "visible", "1")
    if op == "auto" {
        orm.observe(db, "books")?
        batch = ormsearch.transaction(public, index, "id, title", writeBooks)?
        return success("[" + json.quote(batch.value) + "," + batch.receipts + "," + batch.failed + "," + orm.events(db)? + "]")
    }
    if op == "rollback" {
        batch = ormsearch.transaction(public, index, "id, title", fn[](path) {
            orm.insert(path, "books", "{\"id\":1,\"title\":\"Undo\"}")?
            return failure("roll back")
        })
        if batch.ok || batch.error != "roll back" { return failure("Lost callback error") }
        broken = ormsearch.transaction(public, index, "id, title", fn[](path) {
            orm.insert(path, "books", "{\"id\":1,\"title\":\"Undo\"}")?
            ignored = orm.insert(path, "books", "{\"id\":1,\"title\":\"Conflict\"}")
            return success("ignored")
        })
        if broken.ok { return failure("Committed a failed transaction") }
        orm.begin(db)?
        nested = ormsearch.transaction(public, index, "id, title", writeBooks)
        repair = ormsearch.sync(public, index, "id, title", "1")
        orm.rollback(db)?
        if nested.ok || repair.ok { return failure("Allowed premature search") }
        return orm.count(table)
    }
    if op == "reject-scope" {
        invalid = ormsearch.transaction(public, index, "title", writeBooks)
        paged = ormsearch.transaction(orm.page(public, 2, 1), index, "id, title", writeBooks)
        renamed = ormsearch.transaction(public, index, "id, title", fn[](path) {
            orm.insert(path, "books", "{\"id\":1,\"title\":\"Stay\"}")?
            return orm.update(orm.where(orm.table(path, "books"), "id", "1"), "{\"id\":2}")
        })
        overflow = ormsearch.transaction(public, index, "id, title", fn[](path) {
            for i in 0..101 { orm.insert(path, "books", "{\"title\":\"bounded\"}")? }
            return success("")
        })
        if invalid.ok || paged.ok || renamed.ok || overflow.ok { return failure("Invalid search scope") }
        return orm.count(table)
    }
    if op == "read-error" {
        outcome = ormsearch.transaction(public, index, "id, missing", fn[](path) {
            return orm.insert(path, "books", "{\"id\":5,\"title\":\"Saved\"}")
        })?
        return success("[" + outcome.failed + "," + orm.count(table)? + "]")
    }
    batch = ormsearch.transaction(public, index, "id, title", fn[](path) {
        return orm.insert(path, "books", "{\"id\":7,\"title\":\"Retry\"}")
    })?
    direct = ormsearch.sync(public, index, "id, title", "7")
    if direct.ok { return failure("Lost provider error") }
    return success("[" + batch.value + "," + batch.receipts + "," + batch.failed + "," + orm.count(table)? + "]")
}

fn run(op: string, index: string, input: string) -> Result {
    if op == "auto" || op == "rollback" || op == "reject-scope" || op == "sync-error" || op == "read-error" {
        return synchronize(op, index, input)
    }
    if op == "page" { return ormsearch.page(index, input, 1, 2) }
    if op == "search" { return ormsearch.search(index, input, 1) }
    if op == "task" { return ormsearch.task(index, input) }
    if op == "delete" { return ormsearch.delete(index, input) }
    if op == "update" { return ormsearch.update(index, input) }
    if op == "bad-limit" { return ormsearch.search(index, input, 101) }
    if op == "bad-offset" { return ormsearch.page(index, input, 1000001, 1) }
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
        receipt = ormsearch.indexPage(query, index, "id, title")?
        return ormsearch.task(index, json.get(receipt, "taskUid")?)
    }
    return failure("Unknown test command")
}

fn main() {
    print(run(arg(1), arg(2), arg(3))?)
}
'''


class Fixture(BaseHTTPRequestHandler):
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
        except (BrokenPipeError, ConnectionResetError):
            pass  # The client closes as soon as the bounded reader refuses a response.

    def handle_api(self):
        n = int(self.headers.get("content-length", "0"))
        body = json.loads(self.rfile.read(n)) if n else None
        self.server.calls.append((self.command, self.path, body))
        if getattr(self.server, "database", None):
            with closing(sqlite3.connect(self.server.database, timeout=1)) as db:
                self.server.snapshots.append(db.execute("SELECT id,title,visible FROM books ORDER BY id").fetchall())
        search = self.path.endswith("/search")
        required = READ if search else ADMIN
        if self.headers.get("Authorization") != "Bearer " + required:
            return self.send(401, {"message": "Unexpected authorization"})
        if self.headers.get("Content-Type") != "application/json":
            return self.send(415, {})
        if self.path.startswith("/tasks/"):
            uid = int(self.path.split("/")[-1])
            status = "failed" if uid == 19 else "succeeded"
            return self.send(200, {
                "uid": uid + int(uid == 17), "indexUid": "other" if uid == 18 else "books",
                "status": status, "details": {"sensitive": ADMIN}, "error": {"message": ADMIN},
            })
        if search:
            query = body["q"]
            if query == "redirect":
                return self.send(307, {})
            if query == "secret":
                return self.send(403, {"message": ADMIN + " " + READ})
            if query == "malformed":
                return self.send(200, b"{")
            if query == "wrong-hit":
                return self.send(200, {"hits": ["bad"]})
            if query == "too-many":
                return self.send(200, {"hits": [{}, {}]})
            if query in ("large", "advertised"):
                return self.send(200, b"x" * (1024 * 1024 + 1), length=query == "advertised")
            return self.send(200, {"hits": [{"title": query}], "offset": body["offset"], "limit": body["limit"]})
        if self.path.startswith("/indexes/bad/"):
            return self.send(202, {"taskUid": True, "status": "enqueued"})
        return self.send(202, {"taskUid": 16, "status": "enqueued", "indexUid": None, "metadata": ADMIN})

    do_PUT = do_POST = do_DELETE = do_GET = handle_api


class Search(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        SCRATCH.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(prefix="orm-search-", dir=SCRATCH)
        cls.addClassCleanup(tmp.cleanup)
        cls.base = Path(tmp.name)
        cls.exe = cls.base / "client"
        for module in ("orm.vel", "ormsearch.vel", "searchOutbox.vel", "strings.vel", "support.vel"):
            shutil.copyfile(HERE / "starter" / module, cls.base / module)
        (cls.base / "main.vel").write_text(SOURCE)
        compile_app(cls.base, cls.exe)
        server = cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Fixture)
        cls.addClassCleanup(server.server_close)
        Thread(target=server.serve_forever, daemon=True).start()
        cls.addClassCleanup(server.shutdown)
        cls.env = {"HOME": tmp.name, "TMPDIR": tmp.name, "PATH": os.environ["PATH"],
                   "VELA_ENV": "testing", "VELA_MEILI_ENDPOINT": f"http://127.0.0.1:{server.server_port}",
                   "VELA_MEILI_API_KEY": ADMIN, "VELA_MEILI_SEARCH_KEY": READ}

    def setUp(self):
        self.server.calls = []
        self.server.database = None
        self.server.snapshots = []

    def invoke(self, op, value="", *, index="books", ok=True, **environment):
        result = subprocess.run([self.exe, op, index, value], env=dict(self.env, **environment),
                                cwd=self.base, capture_output=True, text=True, timeout=8)
        self.assertEqual(result.returncode, 0 if ok else 1, result.stderr)
        for token in (READ, ADMIN):
            self.assertNotIn(token, result.stdout + result.stderr)
        return json.loads(result.stdout) if ok else result.stderr

    def test_search_after_outer_commit(self):
        self.server.database = str(self.base / "visible.sqlite")
        value, receipts, failed, events = self.invoke("auto", self.server.database)
        self.assertEqual(value, "saved")
        self.assertEqual([item["taskUid"] for item in receipts], [16] * 3)
        self.assertEqual(failed, [])
        self.assertEqual([event["operation"] for event in events], ["insert", "update", "insertMany", "update", "delete"])
        self.assertEqual(self.server.calls, [
            ("POST", "/indexes/books/documents?primaryKey=id", [{"id": 1, "title": "Final"}]),
            ("DELETE", "/indexes/books/documents/2", None),
            ("DELETE", "/indexes/books/documents/3", None),
        ])
        self.assertEqual(self.server.snapshots, [[(1, "Final", 1), (2, "Hide", 0)]] * 3)

    def test_rollback_and_invalid_search_scope_do_not_publish(self):
        for op in ("rollback", "reject-scope"):
            self.assertEqual(self.invoke(op, ":memory:"), 0)
        self.assertEqual(self.server.calls, [])

    def test_search_failure_is_separate_from_committed_write(self):
        self.assertEqual(self.invoke("read-error", ":memory:"), [["5"], 1])
        self.assertEqual(self.server.calls, [])
        self.assertEqual(self.invoke("sync-error", ":memory:", index="bad"), [1, [], ["7"], 1])
        self.assertEqual(self.server.calls, [
            ("POST", "/indexes/bad/documents?primaryKey=id", [{"id": 7, "title": "Retry"}]),
        ] * 2)

    def test_scoped_projection_and_receipts(self):
        self.assertEqual(self.invoke("publish"), {"uid": 16, "indexUid": "books", "status": "succeeded"})
        update = [{"id": 1, "title": "Atlantic"}, {"id": "ref_1", "title": "🌊"}]
        accepted = {"taskUid": 16, "indexUid": "books", "status": "enqueued"}
        self.assertEqual(self.invoke("update", json.dumps(update)), accepted)
        self.assertEqual(self.invoke("update", '{"id":1}'), accepted)
        self.assertEqual(self.invoke("delete", "ref_1"), accepted)
        self.assertEqual(self.server.calls, [
            ("POST", "/indexes/books/documents?primaryKey=id", [{"id": 1, "title": "Ocean islands 🐋"}]),
            ("GET", "/tasks/16", None),
            ("PUT", "/indexes/books/documents?primaryKey=id", update),
            ("PUT", "/indexes/books/documents?primaryKey=id", [{"id": 1}]),
            ("DELETE", "/indexes/books/documents/ref_1", None),
        ])

    def test_search_pagination_and_read_only_key(self):
        query = 'São "Pico" & / ?\n🐋'
        result = self.invoke("page", query, VELA_MEILI_API_KEY="", VELA_SEARCH_PROVIDER="meilisearch")
        self.assertEqual(result, {"hits": [{"title": query}], "offset": 1, "limit": 2})
        self.assertEqual(self.server.calls, [
            ("POST", "/indexes/books/search", {"q": query, "offset": 1, "limit": 2})])

    def test_https_requires_trusted_certificate(self):
        config, cert, key = [self.base / name for name in ("local.cnf", "local.crt", "local.key")]
        config.write_text("[req]\ndistinguished_name=dn\nprompt=no\nx509_extensions=ext\n"
                          "[dn]\nCN=127.0.0.1\n[ext]\nsubjectAltName=IP:127.0.0.1\n"
                          "extendedKeyUsage=serverAuth\n")
        subprocess.run(["/usr/bin/openssl", "req", "-config", config, "-newkey", "rsa:2048", "-nodes",
                        "-x509", "-days", "1", "-keyout", key, "-out", cert], cwd=self.base, env=self.env,
                       capture_output=True, check=True, timeout=15)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(cert, key)
        with ThreadingHTTPServer(("127.0.0.1", 0), Fixture) as server:
            server.socket = context.wrap_socket(server.socket, server_side=True)
            server.calls = []
            Thread(target=server.serve_forever, daemon=True).start()
            options = {"VELA_ENV": "production", "VELA_MEILI_ENDPOINT": f"https://127.0.0.1:{server.server_port}"}
            try:
                self.invoke("search", "untrusted", ok=False, **options)
                self.assertEqual(server.calls, [])
                result = self.invoke("search", "trusted", VELA_MEILI_CA=str(cert), **options)
                self.assertEqual(result["hits"], [{"title": "trusted"}])
                self.assertEqual(len(server.calls), 1)
            finally:
                server.shutdown()

    def test_local_rejections(self):
        for op, value in (("bad-limit", ""), ("bad-offset", ""), ("too-large", ""), ("search", "x" * 4097),
                          ("task", "001"), ("task", "4294967296"), ("task", "1/other"), ("delete", ""),
                          ("delete", "../x"), ("delete", "x%2Fy")):
            self.invoke(op, value, ok=False)
        for data in ("[]", "false", '{"title":"x"}', '{"id":true}', '[{"id":1},{"id":"1"}]',
                     '{"id":"a/" }', json.dumps([{"id": i} for i in range(101)])):
            self.invoke("update", data, ok=False)
        for key in ("../x", "bad?token", "abc/def", "bad\nkey"):
            self.invoke("search", "valid", index=key, ok=False)
        for options in ({"VELA_ENV": "production"}, {"VELA_MEILI_API_KEY": ""},
                        {"VELA_MEILI_ENDPOINT": self.env["VELA_MEILI_ENDPOINT"] + "/path"},
                        {"VELA_MEILI_API_KEY": "bad\r\nToken"}):
            self.assertIn("Invalid VELA_MEILI", self.invoke("delete", "1", ok=False, **options))
        for provider in ("elastic", ""):
            self.assertIn("Invalid VELA_SEARCH_PROVIDER",
                          self.invoke("delete", "1", ok=False, VELA_SEARCH_PROVIDER=provider))
        self.assertEqual(self.server.calls, [])

    def test_redirects_invalid_responses_and_body_caps(self):
        for query in ("secret", "redirect", "malformed", "wrong-hit", "too-many", "large", "advertised"):
            self.invoke("search", query, ok=False)
        self.assertEqual([path for _, path, _ in self.server.calls], ["/indexes/books/search"] * 7)

    def test_task_validation_and_failure(self):
        self.invoke("task", "17", ok=False)
        self.invoke("task", "18", ok=False)
        self.invoke("delete", "14", index="bad", ok=False)
        self.assertEqual(self.invoke("task", "19"), {"uid": 19, "indexUid": "books", "status": "failed"})


if __name__ == "__main__":
    unittest.main()
