"""Route inspection, optional segments, method guards and reverse links."""
from base64 import b64decode
from http.cookies import SimpleCookie
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit

from build import SCRATCH, compile_app
from checks import exchange, request
from cli import scaffold
from migrations import migrate
from transport import local_server


PROGRAM = r'''
import routes
import router
import web
import json
import url
import crypto

fn photo(a: routes.Action) -> web.Response {
    if web.query("signature") != "" && !crypto.validSignature() { return web.error(403, "Invalid signature") }
    return web.html(200, escapeHtml(routes.value(a, "id", "album")))
}

fn guard(a: routes.Action) -> web.Response {
    if routes.param(a, "id") == "hidden" { return web.error(403, "Blocked") }
    return web.Response(0, "", "", "")
}

fn link(a: routes.Action) -> web.Response {
    name = routes.param(a, "name")
    path = url.named("photoShow", "{\"id\":" + json.quote(name) + "}")
    if !path.ok { return web.error(400, "Invalid link") }
    target = url.query(path.value, "tag", "São + & *~")
    if !target.ok { return web.error(400, "Invalid query") }
    return web.data(200, json.quote(target.value))
}

fn generate(a: routes.Action) -> Result {
    operation = routes.param(a, "operation")
    if operation == "query" {
        return url.query(json.getString(a.body, "path")?, json.getString(a.body, "key")?, json.getString(a.body, "value")?)
    }
    if operation == "named" { return url.named("photoShow", a.body) }
    return url.signed(operation, a.body, 300)
}

fn target(a: routes.Action) -> web.Response {
    result = generate(a)
    if !result.ok { return web.error(422, result.error) }
    return web.data(200, json.quote(result.value))
}

fn handle(r: web.Request) -> web.Response {
    g = routes.start(r, router.start(r))
    g = routes.optional(g, "GET", "/photos", "id", photo)
    g = routes.where(g, "GET", "/order/{id}", "id", routes.digits, photo)
    g = routes.protect(g, "DELETE", "/photos/{id}", guard, photo)
    g = routes.get(g, "/link/{name}", link)
    g = routes.post(g, "/target/{operation}", target)
    g = routes.on(g, "GET|POST", "/search", photo)
    g = routes.any(g, "/events", photo)
    g = routes.redirect(g, "/today", "/photos")
    g = routes.permanentRedirect(g, "/old/{id}", "/photos/{id}")
    g = routes.redirect(g, "/invalid", "//example.test")
    g = routes.view(g, "/show/{id}", "photo")
    g = routes.page(g, "/preview/{id}", "Photo", "en", "Snapshot")
    return routes.fallback(g, fn[](path) { return web.html(404, "Missing " + escapeHtml(path)) })
}

fn main() {
    parsed = web.formRequest(web.request())
    if !parsed.ok { web.send(web.error(400, parsed.error)) }
    else { web.send(handle(parsed.value)) }
}
'''


class Routing(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        SCRATCH.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(dir=SCRATCH)
        cls.addClassCleanup(tmp.cleanup)
        cls.app = Path(tmp.name) / "routes"
        scaffold(cls.app, quiet=True)
        (cls.app / "main.vel").write_text(PROGRAM)
        (cls.app / "views/photo.html").write_text("<p>{{id}}</p>")
        assets = cls.app / "public/assets"
        assets.mkdir(parents=True, exist_ok=True)
        (assets / "app.js").write_text("// example")
        cls.config = cls.app / "config/openapi.json"
        cls.config.write_text(json.dumps({"operations": {"GET /photos/{id}": {"operationId": "photoShow"},
                                                        "DELETE /photos/{id}": {"operationId": "photoDelete"}}}))
        cls.program = cls.app / "server"
        compile_app(cls.app, cls.program)
        cls.db = cls.app / "storage/app.sqlite3"
        migrate(cls.app, cls.db)

    def test_multiple_methods_and_pages(self):
        rows = subprocess.check_output([self.program, "--routes"], cwd=self.app, text=True)
        verbs = ("GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS")
        self.assertEqual([s.split("\t")[0] for s in rows.splitlines() if s.endswith("\t/events")], list(verbs))
        with local_server(self.app, self.program, self.db, isolated=True) as host:
            def visit(path, method="GET", headers=None):
                body = {} if method in ("POST", "PUT", "PATCH") else None
                return request(host, SimpleCookie(), method, path, body, headers)
            for verb in (*verbs, "HEAD"):
                response, text = visit("/events", verb)
                self.assertEqual(response.status, 200, (verb, text))
                self.assertEqual(text, "" if verb == "HEAD" else "album")
            self.assertEqual(visit("/search", "POST")[0].status, 200)
            wrong, _ = visit("/search", "DELETE")
            self.assertEqual((wrong.status, wrong.getheader("Allow")), (405, "GET, HEAD, POST"))
            for path, code, target in (("/today", 302, "/photos"), ("/old/Pico%20%26%20Faial", 301,
                                       "/photos/Pico%20%26%20Faial"), ("/invalid", 500, None)):
                reply, _ = visit(path)
                self.assertEqual((reply.status, reply.getheader("Location")), (code, target))
            self.assertEqual(visit("/show/%3Ctitle%3E")[1], "<p>&lt;title&gt;</p>")
            reply, text = visit("/preview/42", headers={"X-Inertia":"true"})
            self.assertEqual(reply.status, 200, text)
            self.assertEqual(json.loads(text)["component"], "Photo")
            self.assertEqual(json.loads(text)["props"]["id"], "42")

    def test_links_and_matching(self):
        rows = subprocess.check_output([self.program, "--routes"], cwd=self.app, text=True)
        self.assertIn("GET\t/photos\nGET\t/photos/{id}\n", rows)
        with local_server(self.app, self.program, self.db, isolated=True) as host:
            def get(path, status=200):
                response, body = request(host, SimpleCookie(), "GET", path)
                self.assertEqual(response.status, status, body)
                return body
            self.assertEqual(get("/photos"), "album")
            self.assertEqual(get("/order/302"), "302")
            self.assertEqual(get("/order/A", 404), "Missing /order/A")
            self.assertEqual(json.loads(get("/link/Pico%20%26%20Faial")),
                             "/photos/Pico%20%26%20Faial?tag=S%C3%A3o%20%2B%20%26%20%2A~")
            saved = self.config.read_text()
            try:
                self.config.write_text('{"operations":{"GET /a":{"operationId":"photoShow"},'
                                       '"GET /b":{"operationId":"photoShow"}}}')
                get("/link/name", 400)
            finally:
                self.config.write_text(saved)

    def test_protection_and_form_override(self):
        with local_server(self.app, self.program, self.db, isolated=True) as host:
            for path, method, status in (("/photos/11", "DELETE", 200), ("/photos/hidden", "DELETE", 403),
                                         ("/photos/11", "GET", 400), ("/order/12", "PUT", 405),
                                         ("/order/foo", "PUT", 404)):
                result, _ = exchange(host, SimpleCookie(), "POST", path, "_method=" + method,
                                     {"Content-Type": "application/x-www-form-urlencoded"})
                self.assertEqual(result.status, status, path)
                if method == "DELETE":
                    self.assertEqual(b64decode(result.getheader("X-Vela-Test-Route")), b"DELETE /photos/{id}")
            result, _ = request(host, SimpleCookie(), "POST", "/photos/11", {"_method": "DELETE"})
            self.assertEqual(result.status, 405)
            self.assertEqual(result.getheader("Allow"), "GET, HEAD, DELETE")

    def test_mixed_case_form_media(self):
        with local_server(self.app, self.program, self.db, isolated=True) as host:
            forms = [
                ("Application/X-Www-Form-Urlencoded; charset=UTF-8", "_method=DELETE"),
                ("Multipart/Form-Data; boundary=Sample", '--Sample\r\nContent-Disposition: form-data; '
                 'name="_method"\r\n\r\nDELETE\r\n--Sample--\r\n'),
            ]
            for kind, body in forms:
                with self.subTest(media=kind):
                    for name, status in (("visible", 200), ("hidden", 403)):
                        result, _ = exchange(host, SimpleCookie(), "POST", "/photos/" + name, body,
                                             {"Content-Type": kind})
                        self.assertEqual(result.status, status)

    def test_query_keys_and_request_target_limits(self):
        with local_server(self.app, self.program, self.db, isolated=True) as host:
            def query(path, key="q", value="", status=422):
                result, body = request(host, SimpleCookie(), "POST", "/target/query",
                                       {"path": path, "key": key, "value": value})
                self.assertEqual(result.status, status, body[:100])
                if status == 200:
                    link = json.loads(body)
                    self.assertEqual(request(host, SimpleCookie(), "GET", link)[0].status, 200)
                    return link
            for path in ("/photos?q=a", "/photos?%71=a", "/photos?x=a&x=b", "/photos?=bad",
                         "/photos?x=ok&", "/photos?x=%ZZ", "/photos?x=%00", "/photos?x=%FF",
                         "/photos/%2E%2e", "/photos/%2F", "/photos/%5C", "/photos/%", "/raw space",
                         "//other", "relative", "/photos#fragment"):
                with self.subTest(path=path):
                    query(path)
            query("/photos?sort+by=a", "sort by")
            query("/photos?%C3%A9=a", "é")
            query("/photos", "")
            many = "/photos?" + "&".join(f"k{i}=a" for i in range(99))
            query(many, status=200)
            query(many + "&k99=a")
            self.assertEqual(query("/photos?x=a+b", "tag", "a & b", 200), "/photos?x=a+b&tag=a%20%26%20b")
            self.assertEqual(query("/photos?flag", "tag", "", 200), "/photos?flag&tag=")
            self.assertEqual(len(query("/photos", value="a" * 2038, status=200)), 2048)
            query("/photos", value="a" * 2039)
            query("/photos", value="é" * 340)

    def test_named_and_signed_target_limits(self):
        env = {k: v for k, v in os.environ.items() if not k.startswith("VELA_")}
        env["VELA_APP_KEY"] = "AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxwdHh8="
        with patch.dict(os.environ, env, clear=True), local_server(self.app, self.program, self.db) as host:
            def generate(operation, size, status):
                result, body = request(host, SimpleCookie(), "POST", "/target/" + operation, {"id": "a" * size})
                self.assertEqual(result.status, status, body[:100])
                if status == 200:
                    url = urlsplit(json.loads(body))
                    target = url.path + ("?" + url.query if url.query else "")
                    self.assertEqual(request(host, SimpleCookie(), "GET", target)[0].status, 200)
                    return len(target)
            self.assertEqual(generate("named", 2040, 200), 2048)
            generate("named", 2041, 422)
            generate("photoDelete", 1, 422)
            size = 2048 - generate("photoShow", 1, 200) + 1
            self.assertEqual(generate("photoShow", size, 200), 2048)
            generate("photoShow", size + 1, 422)
