"""Real scaffolds, package drift, upgrades and generated controllers."""
from http.cookies import SimpleCookie
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import unittest

from build import ROOT, SCRATCH
from checks import request
from transport import local_server


class WebProject(unittest.TestCase):
    def setUp(self):
        SCRATCH.mkdir(exist_ok=True)
        temp = tempfile.TemporaryDirectory(dir=SCRATCH)
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.app = self.base / "notes"
        self.cli("new", self.app)
        self.db = self.app / "storage/app.sqlite3"

    def cli(self, *args, ok=True):
        env = {k: v for k, v in os.environ.items() if not k.startswith("VELA_")}
        result = subprocess.run([ROOT / "vela", "web", *args], env=env, text=True, timeout=90,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.assertEqual(result.returncode == 0, ok, result.stderr + result.stdout)
        return result.stdout + result.stderr

    def test_upgrades_preserve_edits(self):
        lock = self.app / ".vela-web.lock"
        record = json.loads(lock.read_bytes())
        record["files"].pop("fields.vel")
        record["files"]["routes.vel"] = "0" * 64
        lock.write_text(json.dumps(record))
        fields = self.app / "fields.vel"
        fields.unlink()
        local = self.app / "routes.vel"
        old = local.read_bytes()
        local.write_text("// application changes\n")
        self.assertIn("Merge", self.cli("upgrade", self.app, "--apply", ok=False))
        self.assertFalse(fields.exists())
        local.write_bytes(old)
        self.assertIn("Preview", self.cli("upgrade", self.app))
        self.assertFalse(fields.exists())
        self.cli("upgrade", self.app, "--apply")
        self.assertTrue(fields.exists())
        self.assertIn("current", self.cli("upgrade", self.app))

    def test_protect_scaffold_history(self):
        lock = self.app / ".vela-web.lock"
        baseline = json.loads(lock.read_bytes())
        lock.write_text('{"format":1,"files":{}}')
        self.assertIn("Invalid scaffold lock", self.cli("upgrade", self.app, ok=False))
        lock.write_text(json.dumps(baseline))
        # A local migration can sort after a new migration added upstream.
        # Applying the latter silently would invalidate the deployed history.
        later = self.app / "migrations/099_extra.sql"
        later.write_text("SELECT 1;")
        baseline["files"].pop("migrations/006_auth_accounts.sql")
        missing = self.app / "migrations/006_auth_accounts.sql"
        missing.unlink()
        lock.write_text(json.dumps(baseline))
        self.assertIn("Merge", self.cli("upgrade", self.app, "--apply", ok=False))
        self.assertFalse(missing.exists())

    def test_reject_early_provider_sql_and_overlapping_routes(self):
        directory = self.base / "billing"
        self.cli("package:new", directory)
        (directory / "migrations").mkdir()
        (directory / "migrations/001_billing.sql").write_text("SELECT 1;")
        self.assertIn("append-only", self.cli("package:add", self.app, directory, ok=False))
        self.assertFalse((self.app / "billing.vel").exists())
        self.app = self.base / "typed"
        self.cli("new", self.app, "--typed")
        self.assertIn("conflict", self.cli("make:resource", self.app, "feed", ok=False))
        self.assertFalse((self.app / "feed_resource.vel").exists())

    def test_locked_packages(self):
        directory = self.base / "catalog"
        package = directory / "places"
        self.cli("package:new", package)
        self.cli("package:add", self.app, package)
        self.cli("package:verify", self.app)
        module = self.app / "places.vel"
        module.unlink()
        self.assertIn("missing", self.cli("package:verify", self.app, ok=False))
        self.cli("package:restore", self.app, directory)
        self.assertEqual(module.read_bytes(), (package / "places.vel").read_bytes())
        module.unlink()
        (package / "places.vel").write_text("// repacked\n")
        self.assertIn("differs", self.cli("package:restore", self.app, directory, ok=False))
        self.assertFalse(module.exists())

    def test_scoped_route_groups(self):
        main = self.app / "main.vel"
        entry = "fn dispatch(request: web.Request) -> web.Response {"
        helpers = r"""
fn visitors(group: routes.Group) -> routes.Group {
    label = "Visit "
    section = routes.get(group, "/{id}", fn[label](action) {
        body = label + routes.param(action, "team") + "/" + routes.param(action, "id")
        return web.html(200, escapeHtml(body))
    })
    return routes.delete(section, "/{id}", fn[](action) { return web.error(403, "Denied") })
}

fn teams(group: routes.Group) -> routes.Group {
    return routes.group(group, "/{team}/visitors", visitors)
}
"""
        code = main.read_text().replace(entry, helpers + entry)
        main.write_text(code.replace("return routes.finish(resources.register(routes.start(request, r)))", """
    section = routes.group(routes.start(request, r), "/teams", teams)
    section = routes.get(section, "/outside", fn[](action) { return web.noContent() })
    return routes.finish(resources.register(section))"""))
        self.assertIn("GET\t/teams/{team}/visitors/{id}", self.cli("routes", self.app))
        self.cli("migrate", self.app)
        server = self.base / "server"
        self.cli("build", self.app, "-o", server)
        with local_server(self.app, server, self.db, isolated=True) as host:
            path = "/teams/S%C3%A3o/visitors/77"
            def visit(method, target):
                return request(host, SimpleCookie(), method, target)
            response, body = visit("GET", path)
            self.assertEqual((response.status, body), (200, "Visit São/77"))
            self.assertEqual(visit("DELETE", path)[0].status, 403)
            self.assertEqual(visit("POST", path)[0].status, 405)
            self.assertEqual(visit("GET", "/outside")[0].status, 204)
            self.assertEqual(visit("GET", "/teams/outside")[0].status, 404)

    def test_generated_routes(self):
        self.cli("make:resource", self.app, "books")
        self.cli("make:resource", self.app, "islands")
        self.cli("make:resource", self.app, "books", ok=False)
        self.cli("migrate", self.app)
        server = self.base / "server"
        self.cli("build", self.app, "-o", server)
        doc = json.loads(self.cli("openapi", self.app))
        self.assertIn("requestBody", doc["paths"]["/api/books/{id}"]["put"])
        self.assertIn("/api/islands", doc["paths"])
        with local_server(self.app, server, self.db, isolated=True) as host:
            jar = SimpleCookie()
            def call(method, path, status, **body):
                response, text = request(host, jar, method, path, body=body or None)
                self.assertEqual(response.status, status, text)
                return json.loads(text) if text else None
            call("GET", "/api/books", 401)
            csrf = call("GET", "/auth/csrf", 200)["csrf"]
            call("POST", "/auth/register", 201, email="a@example.org", password="Azores island test 57", _token=csrf)
            call("GET", "/api/books", 403)
            with sqlite3.connect(self.db) as db:
                db.execute("INSERT INTO auth_permissions VALUES (1,'books.manage')")
            db.close()
            csrf = call("GET", "/auth/csrf", 200)["csrf"]
            # A permission change invalidates existing authenticated sessions.
            call("POST", "/auth/login", 200, email="a@example.org", password="Azores island test 57", _token=csrf)
            csrf = call("GET", "/auth/csrf", 200)["csrf"]
            call("POST", "/api/books", 403, title="Bad")
            call("POST", "/api/books", 422, title=" ", _token=csrf)
            call("POST", "/api/books", 201, title="Pico", _token=csrf)
            self.assertEqual(call("GET", "/api/books", 200), [{"id": 1, "title": "Pico"}])
            call("PATCH", "/api/books/1", 204, title="Faial", _token=csrf)
            self.assertEqual(call("GET", "/api/books/1", 200)["title"], "Faial")
            call("DELETE", "/api/books/1", 204, _token=csrf)
            call("GET", "/api/books/1", 404)
            call("GET", "/api/islands", 403)
            call("POST", "/api/books/1", 405, _token=csrf)
