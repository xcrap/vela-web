"""Generate and exercise clients against a disposable Vela application."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from build import SCRATCH, ROOT, compile_app
from cli import scaffold
from migrations import migrate
from transport import local_server


class Catalog(unittest.TestCase):
    def setUp(self):
        SCRATCH.mkdir(exist_ok=True)
        temp = tempfile.TemporaryDirectory(dir=SCRATCH)
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.app = self.root / "app"
        scaffold(self.app, quiet=True)
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("VELA_")}

    def cli(self, *args):
        return subprocess.check_output([ROOT / "vela", *args], env=self.env, cwd=self.root, timeout=90, text=True)

    def test_vela_module_from_full_app(self):
        config = self.app / "config/openapi.json"
        spec = json.loads(config.read_text())
        spec["operations"]["HEAD /api/notes"] = {"operationId": "notesHead"}
        config.write_text(json.dumps(spec))
        self.cli("web", "api:client", self.app, "-o", "api.vel")
        (self.root / "main.vel").write_text(r'''import api
import http
import json
fn main() {
    blocked = api.call_get_notes_id(arg(1), "{\"id\":\"..\"}")
    if blocked.ok { fail("unexpected path") }
    encoded = api.call_get_notes_id(arg(1), "{\"id\":\"São & Pico\"}")?
    print(encoded.url)
    request = api.call_notesStore(arg(1), "{}", "{\"title\":\"Floresta\"}")?
    saved = http.response(http.send(request)?)
    print(saved.status)
    print(saved.body)
    rows = http.response(http.send(api.call_notesIndex(arg(1), "{}")?)?)
    print(json.getString(json.at(rows.body, 0)?, "title")?)
    metadata = http.response(http.send(api.call_notesHead(arg(1), "{}")?)?)
    if metadata.status != 200 || metadata.body != "" { fail("unexpected HEAD response") }
}
''')
        db = self.app / "storage/app.sqlite3"
        migrate(self.app, db)
        program = self.app / "server"
        compile_app(self.app, program)
        with local_server(self.app, program, db, isolated=True) as host:
            origin = f"http://{host[0]}:{host[1]}"
            result = self.cli("run", "main.vel", "--", origin).splitlines()
            self.assertEqual(result[0], origin + "/notes/S%C3%A3o%20%26%20Pico")
            self.assertEqual(result[1], "201")
            self.assertEqual(json.loads(result[2]), {"title": "Floresta"})
            self.assertEqual(result[3], "Floresta")

    def test_portable_docs_and_js(self):
        app = self.root / "portable"
        self.cli("web", "--portable", "new", app)
        doc = json.loads(self.cli("web", "openapi", app))
        self.assertNotIn("/up", doc["paths"])
        (app / "config").mkdir(exist_ok=True)
        (app / "config/openapi.json").write_text(json.dumps({
            "operations": {"GET /notes/{id}": {"summary": "<script>alert(1)</script>"},
                           "HEAD /notes/{id}": {"operationId": "noteHead"}}}))
        paths = json.loads(self.cli("web", "openapi", app))["paths"]
        self.assertEqual(paths["/notes/{id}"]["head"]["parameters"][0]["name"], "id")
        self.cli("web", "api:docs", app, "-o", "catalog.html")
        page = (self.root / "catalog.html").read_text()
        self.assertEqual(page.count("<details "), sum(len(v) for v in doc["paths"].values()) + 1)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", page)
        self.cli("web", "api:client", app, "-o", "client.mjs")
        if shutil.which("node"):
            subprocess.run(["node", "--input-type=module", "-e", """
                import {call_get_notes_id, call_noteHead} from './client.mjs'
                import assert from 'node:assert/strict'
                globalThis.fetch = async (path,options) => [path,options.method]
                assert.deepEqual(await call_get_notes_id({params:{id:3},query:{q:'a b'}}),
                                 ['/notes/3?q=a+b','GET'])
                assert.deepEqual(await call_noteHead({params:{id:3}}), ['/notes/3','HEAD'])
                await assert.rejects(call_get_notes_id({params:{id:'..'}}))
                await assert.rejects(call_get_notes_id({params:{id:'a/b'}}))
            """], check=True, cwd=self.root)

    @unittest.skipUnless(os.getenv("VELA_TEST_BROWSER") == "1", "set VELA_TEST_BROWSER=1 and install Playwright")
    def test_scoped_route_inspector_and_reference(self):
        from unittest.mock import patch
        here = Path(__file__).parent
        # Run the guide's exact snippet with the generated resource registry.
        snippet = (here / "docs/tooling.md").read_text().split("```vela\n")[1].split("```")[0].strip()
        main = self.app / "main.vel"
        main.write_text(main.read_text().replace("return routes.finish(resources.register(routes.start(request, r)))", snippet))
        self.cli("web", "make:resource", self.app, "books")
        reference = self.root / "reference.html"
        self.cli("web", "api:docs", self.app, "-o", reference)
        db = self.app / "storage/app.sqlite3"
        migrate(self.app, db)
        program = self.app / "server"
        compile_app(self.app, program)
        chrome = os.getenv("VELA_TEST_CHROMIUM", "")
        env = dict(self.env, VELA_WEB_INSPECT="1")
        with patch.dict(os.environ, env, clear=True), local_server(self.app, program, db) as host:
            subprocess.run(["node", here / "api/browser.cjs", f"http://{host[0]}:{host[1]}",
                            reference.as_uri(), chrome], check=True, timeout=30)
