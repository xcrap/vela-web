"""Request parsing, middleware input normalization and response negotiation."""
from http.client import HTTPConnection
import json
from pathlib import Path
import tempfile
import unittest
from urllib.parse import urlencode

from build import SCRATCH, compile_app
from checks import exchange, request
from cli import scaffold
from migrations import migrate
from transport import local_server


PROGRAM = r'''
import web
import json
import middleware
import storage

fn handle(r: web.Request) -> web.Response {
    if r.path == "/raw" {
        body = web.rawBody()
        if !body.ok { return web.error(415, body.error) }
        return web.data(200, json.quote(body.value))
    }
    if r.path == "/files" {
        saved = storage.save("fixture", "docs[1]")
        if !saved.ok { return web.error(422, saved.error) }
        return storage.download("fixture", saved.value)
    }
    if r.path == "/flags" {
        flags = ""
        if web.accepts("text/csv") { flags = flags + "C" }
        if web.wantsJson() { flags = flags + "J" }
        if web.prefetch() { flags = flags + "P" }
        return web.data(200, json.quote(flags))
    }
    if r.path == "/input" {
        body = web.input(r)
        fields = web.queryFields()
        if !body.ok || !fields.ok { return web.error(422, "Invalid input") }
        return web.data(200, "[" + body.value + "," + fields.value + "]")
    }
    if r.path == "/normalize" {
        cleaned = middleware.normalize(r)
        if !cleaned.ok { return web.error(422, cleaned.error) }
        resolved = cleaned.value
        return web.data(200, resolved.body)
    }
    if r.path == "/star" { web.setHeader("Vary", "*") }
    else if r.path == "/listed" { web.setHeader("Vary", "Cookie, aCcEpT") }
    else { web.setHeader("Vary", "X-Test") }
    return web.negotiate(200, "<h1>Page</h1>", "{\"ok\":true}")
}

fn main() {
    web.send(handle(web.request()))
}
'''


class RouteInput(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        SCRATCH.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(dir=SCRATCH)
        cls.addClassCleanup(tmp.cleanup)
        app = Path(tmp.name) / "app"
        scaffold(app, quiet=True)
        (app / "main.vel").write_text(PROGRAM)
        compile_app(app, app / "server")
        db = app / "storage/app.sqlite3"
        migrate(app, db)
        server = local_server(app, app / "server", db, isolated=True)
        cls.host = server.__enter__()
        cls.addClassCleanup(server.__exit__, None, None, None)

    def test_quality_specificity_exclusions_and_order(self):
        for accept, expected in (
            (None, "text/html"),
            ("*/*", "text/html"),
            ("application/json, text/html", "application/json"),
            ("text/html;q=0.1, application/json;q=0.95", "application/json"),
            ("application/json;q=0, */*;q=1", "text/html"),
            ("text/html;q=0, text/*;q=1, application/*;q=0.1", "application/json"),
            ("text/*;q=0.3, APPLICATION/JSON; Q=0.300", "text/html"),
            ("text/html; charset=utf-8", "text/html"),
            ("text/html; charset=iso-8859-1", None),
            ("text/xml, image/png", None),
            ("text/html;q=0.000, */*;q=0", None),
            ("text/html;q=1.1,application/json;q=0.0001", None),
            ('text/csv;profile="a, application/json, z"', None),
        ):
            with self.subTest(accept=accept):
                headers = {} if accept is None else {"Accept": accept}
                reply, body = request(self.host, {}, "GET", "/", headers=headers)
                self.assertEqual(reply.status, 200 if expected else 406)
                self.assertEqual(reply.getheader("Vary"), "X-Test, Accept")
                if expected:
                    self.assertEqual(reply.getheader("Content-Type").split(";")[0], expected)
                    self.assertEqual(body, "<h1>Page</h1>" if expected == "text/html" else '{"ok":true}')

    def test_repeated_accept_and_head(self):
        client = HTTPConnection(*self.host, timeout=10)
        self.addCleanup(client.close)
        client.putrequest("HEAD", "/")
        client.putheader("Accept", "text/html;q=0.2")
        client.putheader("Accept", "application/json")
        client.endheaders()
        response = client.getresponse()
        self.assertEqual(response.status, 200)
        self.assertEqual(response.getheader("Content-Type").split(";")[0], "application/json")
        self.assertEqual(response.read(), b"")
        for path, vary in (("/star", "*"), ("/listed", "Cookie, aCcEpT")):
            response, _ = request(self.host, {}, "GET", path)
            self.assertEqual(response.getheader("Vary"), vary)

    def test_accepts_wants_json_and_prefetch(self):
        for headers, expected in (
            ({}, "C"),
            ({"Accept": "application/vnd.api+json", "Purpose": "prefetch"}, "JP"),
            ({"Accept": "application/json, text/csv;q=0.2"}, "CJ"),
            ({"Accept": "text/*, application/json;q=0.2", "Sec-Purpose": "prefetch;prerender"}, "CP"),
            ({"Accept": "text/csv;q=0, */*", "Purpose": "prefetch-other"}, ""),
            ({"Accept": "image/png, application/json;q=0.7"}, ""),
        ):
            with self.subTest(headers=headers):
                reply, body = request(self.host, {}, "GET", "/flags", headers=headers)
                self.assertEqual(reply.status, 200)
                self.assertEqual(json.loads(body), expected)

    def form(self, data, path="/input"):
        return exchange(self.host, {}, "POST", path, urlencode(data),
                        {"Content-Type": "application/x-www-form-urlencoded"})

    def test_nested_fields_and_query_isolation(self):
        reply, body = self.form({"items[1][sku]": "A", "items[0][sku]": "B", "sort": "body",
                                 "author[city]": "São Miguel"}, "/input?sort=query&filter%5Bid%5D=42")
        self.assertEqual(reply.status, 200)
        self.assertEqual(json.loads(body), [{"items": [{"sku": "B"}, {"sku": "A"}],
                                            "sort": "body", "author": {"city": "São Miguel"}},
                                           {"sort": "query", "filter": {"id": "42"}}])
        raw = b'{"a[b]":2.7000,"id":18446744073709551615}'
        reply, body = exchange(self.host, {}, "POST", "/input?id=1", raw, {"Content-Type": "application/json"})
        self.assertEqual(reply.status, 200)
        self.assertEqual(body, b'[' + raw + b',{"id":"1"}]')

    def test_reject_ambiguous_malformed_or_sparse_fields(self):
        for data in ({"a": "x", "a[b]": "y"}, {"a[b]": "y", "a": "x"},
                     {"a[1]": "x"}, {"a[00]": "x"},
                     {"a[0]": "x", "a[key]": "y"}, {"a[][]": "x"},
                     {"a[b": "x"}, {"a[b]c": "x"}, {"a" + "[x]" * 17: "x"}):
            with self.subTest(data=data):
                self.assertEqual(self.form(data)[0].status, 422)
        self.assertEqual(self.form({"key": "ok"}, "/input?x=1&x[y]=2")[0].status, 422)
        self.assertEqual(self.form({"a" + "[x]" * 16: "x"})[0].status, 200)

    def test_append_order_and_conflicts(self):
        data = [("a[]", "3"), ("filters[tags][]", "z"), ("a[]", "1"), ("filters[tags][]", "a")]
        reply, body = self.form(data, "/input?a%5B%5D=first&a[]=second")
        self.assertEqual(reply.status, 200)
        self.assertEqual(json.loads(body), [{"a": ["3", "1"], "filters": {"tags": ["z", "a"]}},
                                            {"a": ["first", "second"]}])
        for key in ("a", "a[0]", "a[1]", "a[b]", "a[0][]"):
            for keys in ((key, "a[]"), ("a[]", key)):
                pairs = [(k, "value") for k in keys]
                with self.subTest(keys=keys):
                    self.assertEqual(self.form(pairs)[0].status, 400)
                    self.assertEqual(request(self.host, {}, "GET", "/input?" + urlencode(pairs))[0].status, 400)
        self.assertEqual(self.form([("a[]", "ok")] * 100)[0].status, 200)
        self.assertEqual(self.form([("a[]", "ok")] * 101)[0].status, 400)
        self.assertEqual(self.form([("a", "one"), ("a", "two")])[0].status, 400)

    def multipart(self, path, pairs):
        parts = []
        for name, value in pairs:
            disposition = f'Content-Disposition: form-data; name="{name}"'
            if isinstance(value, bytes):
                disposition += '; filename="test.bin"'
            else:
                value = value.encode()
            parts.append(b"--Form\r\n" + disposition.encode() + b"\r\n\r\n" + value + b"\r\n")
        return exchange(self.host, {}, "POST", path, b"".join(parts) + b"--Form--\r\n",
                        {"Content-Type": "multipart/form-data; boundary=Form"})

    def test_multipart_lists(self):
        reply, body = self.multipart("/input", [("a[]", "one"), ("a[]", "two"), ("user[name]", "Ana")])
        self.assertEqual(reply.status, 200)
        self.assertEqual(json.loads(body), [{"a": ["one", "two"], "user": {"name": "Ana"}}, {}])
        reply, body = self.multipart("/files", [("docs[]", b"A"), ("docs[]", b"B\x00\xff")])
        self.assertEqual((reply.status, body), (200, b"B\x00\xff"))
        for pairs in ([("a[]", "z"), ("a[1]", "x")], [("a[]", b"one"), ("a[]", "two")],
                      [("a", b"one"), ("a[]", "two")], [("a[]", "1"), ("a[]", b"two")]):
            self.assertEqual(self.multipart("/input", pairs)[0].status, 400)

    def test_raw_body_is_request_local(self):
        for media, body in (("application/x-www-form-urlencoded", b"n=1+2&n2=%2f%2B&A[]=1&A[]=2"),
                            ("application/json", b' { "n" : 1.2300, "name":"\\u0041" } ')):
            reply, result = exchange(self.host, {}, "POST", "/raw", body, {"Content-Type": media})
            self.assertEqual(reply.status, 200)
            self.assertEqual(json.loads(result).encode(), body)
        self.assertEqual(self.multipart("/raw", [("f", b"hello")])[0].status, 415)
        self.assertEqual(request(self.host, {}, "GET", "/raw")[1], '""')

    def test_normalization_preserves_passwords_keys_and_raw_numbers(self):
        body = b'{"a ":["  ok ", " ",{"password":" x ","current_password":" y "}],"n":1.2300}'
        reply, result = exchange(self.host, {}, "POST", "/normalize?role=admin", body,
                                 {"Content-Type": "application/json"})
        self.assertEqual(reply.status, 200)
        self.assertIn(b'"n":1.2300', result)
        self.assertEqual(json.loads(result), {"a ": ["ok", None, {"password": " x ", "current_password": " y "}],
                                              "n": 1.23})
        reply, result = self.form({"a[b]": "  Sé  ", "a[c]": "\t", "password_confirmation": " é "},
                                  "/normalize")
        self.assertEqual(reply.status, 200)
        self.assertEqual(json.loads(result), {"a": {"b": "Sé", "c": None}, "password_confirmation": " é "})
