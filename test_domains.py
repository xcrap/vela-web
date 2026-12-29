"""Explicit host routing: whole-label typed captures, exact ports and named absolute links."""
import json
from pathlib import Path
import subprocess
import tempfile
import unittest

from build import SCRATCH, compile_app
from cli import scaffold


PROGRAM = r'''import router
import domains
import web

const sites = "app=https://{account:label}.notes.test\napi=http://{version:digits}.api.notes.test:8443\nadmin=https://admin.notes.test"

fn show(r: router.Router, label: string) -> string {
    if r.matched { return "match " + label + " " + r.params }
    if r.allow == "" { return "404" }
    return "405 " + r.allow
}

fn dispatch(method: string, path: string, host: string) -> string {
    r = router.Router(method, path, false, "{}", "")
    // The literal host comes first; the capture would otherwise claim it.
    r = domains.get(r, domains.site(sites, "admin"), host, "/notes/{id}")
    if r.matched { return show(r, "admin") }
    r = domains.get(r, domains.site(sites, "app"), host, "/notes/{id}")
    if r.matched { return show(r, "app") }
    r = domains.post(r, domains.site(sites, "api"), host, "/users/{id}")
    if r.matched { return show(r, "api") }
    r = router.get(r, "/health")
    return show(r, "health")
}

fn main() {
    request = web.request()
    if request.method == "--routes" {
        r = router.start(request)
        r = domains.get(r, domains.site(sites, "app"), "", "/notes/{id}")
        r = router.get(r, "/health")
        if r.matched { fail("Inventory must not match") }
    } else if request.method == "--link" {
        link = domains.named(sites, request.path, request.body, request.database)
        if link.ok { print("ok " + link.value) } else { print("error " + link.error) }
    } else if request.method == "--bad" {
        d = domains.Domain("bad", "https", request.path)
        r = router.Router("GET", "/x", false, "{}", "")
        r = domains.get(r, d, "a.notes.test", request.body)
        print(r.params)
    } else {
        print(dispatch(request.method, request.path, request.body))
    }
}
'''


class Domains(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        SCRATCH.mkdir(exist_ok=True)
        temp = tempfile.TemporaryDirectory(dir=SCRATCH)
        cls.addClassCleanup(temp.cleanup)
        cls.root = Path(temp.name)
        cls.app = cls.root / "app"
        scaffold(cls.app, quiet=True)
        (cls.app / "main.vel").write_text(PROGRAM)
        cls.program = cls.root / "server"
        compile_app(cls.app, cls.program)

    def run_app(self, *args):
        return subprocess.run([self.program, *args], cwd=self.app, capture_output=True, text=True, timeout=30)

    def dispatch(self, method, path, host):
        result = self.run_app(method, path, host)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip()

    def params(self, method, path, host):
        out = self.dispatch(method, path, host)
        self.assertTrue(out.startswith("match "), out)
        route, document = out[6:].split(" ", 1)
        return route, json.loads(document)

    def test_typed_captures(self):
        self.assertEqual(self.params("GET", "/notes/7", "pico.notes.test"),
                         ("app", {"account": "pico", "id": "7"}))
        # Host names are case-insensitive; captured values are normalized.
        self.assertEqual(self.params("GET", "/notes/7", "Pico.Notes.TEST")[1]["account"], "pico")
        self.assertEqual(self.params("POST", "/users/3", "2.api.notes.test:8443"),
                         ("api", {"version": "2", "id": "3"}))
        self.assertEqual(self.params("GET", "/notes/1", "admin.notes.test"), ("admin", {"id": "1"}))

    def test_no_permissive_matching(self):
        misses = [
            ("GET", "/notes/7", "a.b.notes.test"),      # a capture is one whole label
            ("GET", "/notes/7", "notes.test"),
            ("GET", "/notes/7", "pico.notes.test.evil.test"),
            ("GET", "/notes/7", "pico.notes.test."),
            ("GET", "/notes/7", "-pico.notes.test"),
            ("GET", "/notes/7", "pi_co.notes.test"),
            ("GET", "/notes/7", "[::1]"),
            ("GET", "/notes/7", "user@pico.notes.test"),
            ("GET", "/notes/7", ""),
            ("POST", "/users/3", "v2.api.notes.test:8443"),  # digits rule
            ("GET", "/notes/7", "x" * 64 + ".notes.test"),
        ]
        for case in misses:
            self.assertEqual(self.dispatch(*case), "404", case)

    def test_explicit_ports(self):
        self.assertEqual(self.dispatch("POST", "/users/3", "2.api.notes.test"), "404")
        self.assertEqual(self.dispatch("POST", "/users/3", "2.api.notes.test:443"), "404")
        self.assertEqual(self.dispatch("POST", "/users/3", "2.api.notes.test:08443"), "404")
        self.assertEqual(self.dispatch("GET", "/notes/7", "pico.notes.test:443"), "404")
        self.assertEqual(self.dispatch("GET", "/notes/7", "pico.notes.test:99999"), "404")

    def test_existing_semantics(self):
        # Methods on a matching host still report 405; other hosts add nothing to Allow.
        self.assertEqual(self.dispatch("DELETE", "/notes/7", "pico.notes.test"), "405 GET, HEAD")
        self.assertEqual(self.dispatch("GET", "/users/3", "2.api.notes.test:8443"), "405 POST")
        self.assertEqual(self.dispatch("GET", "/users/3", "pico.notes.test"), "404")
        self.assertEqual(self.params("GET", "/health", "anything.test"), ("health", {}))
        rows = self.run_app("--routes")
        self.assertEqual(rows.returncode, 0, rows.stderr)
        self.assertEqual(rows.stdout.splitlines(), ["GET\t/notes/{id}", "GET\t/health"])

    def test_named_links(self):
        def link(name, path, params):
            result = self.run_app("--link", name, path, json.dumps(params))
            self.assertEqual(result.returncode, 0, result.stderr)
            return result.stdout.strip()
        self.assertEqual(link("app", "/notes/{id}", {"account": "pico", "id": "a b"}),
                         "ok https://pico.notes.test/notes/a%20b")
        self.assertEqual(link("api", "/users/{id}", {"version": "2", "id": "3"}),
                         "ok http://2.api.notes.test:8443/users/3")
        self.assertEqual(link("admin", "/", {}), "ok https://admin.notes.test/")
        for name, params in (("app", {"account": "a.b", "id": "1"}), ("app", {"account": "Pico", "id": "1"}),
                             ("app", {"id": "1"}), ("api", {"version": "x", "id": "1"}),
                             ("app", {"account": "", "id": "1"}), ("missing", {"id": "1"})):
            self.assertTrue(link(name, "/notes/{id}", params).startswith("error "), (name, params))

    def test_invalid_declarations(self):
        for pattern, path in (("{account}.notes.test", "/x/{account}"), ("notes.{tld}", "/x"),
                              ("{a}.{a}.test", "/x"), ("{a:any}.test", "/x"), ("*.test", "/x"),
                              ("a..test", "/x"), ("a.test:0", "/x"), ("{a}x.test", "/x")):
            result = self.run_app("--bad", pattern, path)
            self.assertNotEqual(result.returncode, 0, pattern)


if __name__ == "__main__":
    unittest.main()
