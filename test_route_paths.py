"""One route declaration drives the matcher, generated clients and test inventory."""
from base64 import b64decode
from http.cookies import SimpleCookie
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from build import SCRATCH, ROOT, compile_app
from checks import request
from cli import scaffold
from migrations import migrate
from transport import local_server


PROGRAM = r'''import routes
import router
import records
import web
import json
import url

fn inspect(a: routes.Action) -> web.Response {
    return web.data(200, "{\"route\":" + json.quote(router.current()) + ",\"params\":" + a.params + "}")
}

fn main() {
    parsed = web.formRequest(web.request())?
    g = routes.start(parsed, router.start(parsed))
    g = routes.get(g, "/archives/{year}/{*file}", inspect)
    g = routes.permanentRedirect(g, "/old/{year}/{*file}", "/archives/{year}/{*file}")
    g = routes.post(g, "/links", fn[](a) {
        link = url.named("download", a.body)
        if !link.ok { return web.error(422, "Invalid destination") }
        return web.data(200, json.quote(link.value))
    })
    g = records.only(g, "/teams/{team}/posts", "post", "index|show", inspect)
    g = records.singleton(g, "/profile", "show|update", inspect)
    if parsed.method != "--routes" { web.send(routes.finish(g)) }
}
'''


class Paths(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        SCRATCH.mkdir(exist_ok=True)
        temp = tempfile.TemporaryDirectory(dir=SCRATCH)
        cls.addClassCleanup(temp.cleanup)
        cls.root = Path(temp.name)
        cls.app = cls.root / "app"
        scaffold(cls.app, quiet=True)
        (cls.app / "main.vel").write_text(PROGRAM)
        (cls.app / "config/openapi.json").write_text(json.dumps({"operations": {
            "GET /archives/{year}/{*file}": {"operationId": "download"}}}))
        cls.program = cls.root / "server"
        compile_app(cls.app, cls.program)
        cls.db = cls.app / "storage/app.sqlite3"
        migrate(cls.app, cls.db)

    def cli(self, *args):
        return subprocess.check_output([ROOT / "vela", *args], cwd=self.root, text=True, timeout=60)

    def test_duplicate_group_parameter(self):
        source = self.app / "main.vel"
        self.addCleanup(source.write_text, PROGRAM)
        source.write_text(PROGRAM.replace('    g = records.singleton', '''    g = routes.group(g, "/teams/{id}", fn[](nested) {
        return records.only(nested, "/posts", "id", "show", inspect)
    })
    g = records.singleton'''))
        program = self.root / "bad-routes"
        compile_app(self.app, program)
        result = subprocess.run([program, "--routes"], cwd=self.app, capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Duplicate route parameter id", result.stderr)

    def test_round_trip(self):
        params = {"year": "2026", "file": "text/Pico & São/one"}
        expected = "/archives/2026/text/Pico%20%26%20S%C3%A3o/one"
        with local_server(self.app, self.program, self.db, isolated=True) as host:
            def call(path, data=None, expected_status=200):
                response, body = request(host, SimpleCookie(), "GET" if data is None else "POST", path, data)
                self.assertEqual(response.status, expected_status, body)
                return response, body
            self.assertEqual(json.loads(call("/links", params)[1]), expected)
            self.assertEqual(json.loads(call(expected)[1]), {"params": params, "route": "/archives/{year}/{*file}"})
            self.assertEqual(call(expected.replace("/archives", "/old"), expected_status=301)[0].getheader("Location"), expected)
            for path in ("", "a/", "a//b", "../b", "a/./b", "/a", "a\\b"):
                call("/links", dict(params, file=path), 422)
            for suffix in ("", "a/", "a//b"):
                call("/archives/2026/" + suffix, expected_status=404)
            call("/archives/2026/x%2Fy", expected_status=400)
            self.assertEqual(json.loads(call("/teams/7/posts/3")[1])["params"], {"team": "7", "post": "3"})
            call("/teams/7/posts", {}, 405)
            call("/profile/3", expected_status=404)
            response, _ = request(host, SimpleCookie(), "PATCH", "/profile", {})
            self.assertEqual(b64decode(response.getheader("X-Vela-Test-Route")), b"PATCH /profile")

    def test_clients(self):
        paths = json.loads(self.cli("web", "openapi", self.app))["paths"]
        op = paths["/archives/{year}/{file}"]["get"]
        self.assertEqual(op["x-vela-wildcard"], "file")
        self.assertEqual(set(paths["/profile"]), {"get", "put", "patch"})
        self.cli("web", "api:client", self.app, "-o", "api.vel")
        (self.root / "test.vel").write_text(r'''import api
fn main() {
    origin = "https://notes.test"
    accepted = api.call_download(origin, "{\"year\":\"2026\",\"file\":\"a/One Two\"}")?
    print(accepted.url)
    rejected = api.call_download(origin, "{\"year\":\"2026\",\"file\":\"a/../b\"}")
    if rejected.ok { fail("Unsafe tail") }
}
''')
        self.assertEqual(self.cli("run", "test.vel").strip(), "https://notes.test/archives/2026/a/One%20Two")

    @unittest.skipUnless(shutil.which("node"), "install Node for generated JavaScript clients")
    def test_javascript_client(self):
        self.cli("web", "api:client", self.app, "-o", "api.mjs")
        subprocess.run(["node", "--input-type=module", "-e", """
            import {call_download} from './api.mjs'
            import assert from 'node:assert/strict'
            globalThis.fetch = async path => path
            const get = file => call_download({params: {year:2026, file}})
            assert.equal(await get("a/One Two"), "/archives/2026/a/One%20Two")
            for (const bad of ["a/../x", "/x", "a//x", "a/", "a".repeat(2048)]) await assert.rejects(get(bad))
        """], cwd=self.root, check=True)
