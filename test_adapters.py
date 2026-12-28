"""Inertia visits, optional scaffolds and subprocess supervision through a real host."""

from http.cookies import SimpleCookie
import json
from pathlib import Path
import re
import shutil
import tempfile
import unittest

from build import HERE, SCRATCH, compile_app
from checks import request
from cli import scaffold
import frontend
from migrations import migrate
from transport import local_server


class Adapters(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        SCRATCH.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(prefix="adapters-", dir=SCRATCH)
        cls.addClassCleanup(tmp.cleanup)
        cls.base = Path(tmp.name)
        cls.app = cls.base / "notes"
        shutil.copytree(HERE / "starter", cls.app, ignore=shutil.ignore_patterns("storage"))
        (cls.app / "config").mkdir(exist_ok=True)
        (cls.app / "config" / "processes.json").write_text(json.dumps({
            "echo": ["/bin/cat"],
            "wait": ["/bin/sleep", "5"],
            "environment": ["/usr/bin/env"],
            "large": ["/usr/bin/yes"],
        }))
        assets = cls.app / "public" / "assets"
        assets.mkdir(parents=True)
        (assets / "app.js").write_text("console.log('example')")
        (assets / "private.js").symlink_to(cls.app / "main.vel")
        main = cls.app / "main.vel"
        main.write_text("import tasks\nimport support\nimport context\n" + main.read_text().replace(
            '    r = router.get(r, "/ready")', '''    if request.path == "/limit" {
        response = context.throttle("demo", 2, 60)
        if response.status != 0 { return response }
        return web.data(200, "{}")
    }
    if request.path == "/scope" {
        old = context.resolve("user")
        if old.ok { return web.error(500, "Context leaked") }
        bound = context.bind("user", context.configValue("USER", "guest"))
        if !bound.ok { return web.error(500, bound.error) }
        context.recordEvent("scope.ready")
        who = context.resolve("user")
        date = support.iso(0)
        url = router.path("/hello/{name}", web.query("args"))
        if !url.ok { return web.error(422, url.error) }
        if !support.chance(1, 1) || support.chance(0, 1) { return web.error(500, "Invalid odds") }
        return web.html(200, who.value + " " + date.value + " " + support.slug("São Miguel") + " " + url.value)
    }
    if request.path == "/pair" {
        one = tasks.process("echo", web.query("text"))
        two = tasks.job("welcome", request.body)
        result = tasks.join(one, two, 1200)
        if !result.ok { return web.error(422, result.error) }
        return web.data(200, result.value)
    }
    if request.path == "/command" {
        result = tasks.run(tasks.process(web.query("name"), ""), 150)
        if !result.ok { return web.error(422, result.error) }
        return web.data(200, result.value)
    }
    r = router.get(r, "/ready")'''))
        cls.exe = cls.base / "server"
        compile_app(cls.app, cls.exe)
        db = cls.base / "app.sqlite3"
        migrate(cls.app, db)
        host = local_server(cls.app, cls.exe, db, isolated=True)
        cls.address = host.__enter__()
        cls.addClassCleanup(host.__exit__, None, None, None)

    def visit(self, path, status=200, body=None, **headers):
        reply, text = request(self.address, SimpleCookie(), "GET" if body is None else "POST",
                              path, body=body, headers=headers)
        self.assertEqual(reply.status, status, text[:120])
        return reply.headers, text

    def test_client_generation(self):
        for name in frontend.CLIENTS:
            app = self.base / name
            scaffold(app)
            frontend.install(app, name)
            self.assertTrue(list((app / "resources").glob("app.*")))
            self.assertTrue((app / "vite.config.js").exists())
            self.assertIn("vite", json.loads((app / "package.json").read_text())["devDependencies"])

    def test_inertia_document_partial_reload_version_and_assets(self):
        attack = "</script><strong>Test & review</strong>"
        self.visit("/api/notes", 201, {"title": attack})
        headers, page = self.visit("/board?lang=pt")
        self.assertIn("Notas de campo", page)
        self.assertNotIn("<strong>", page)
        data = json.loads(re.search("type='application/json'>(.*?)</script>", page)[1])
        self.assertEqual(data["props"]["notes"][0]["title"], attack)
        self.assertEqual(data["url"], "/board?lang=pt")
        self.assertEqual(headers["Vary"], "X-Inertia")
        headers = {"X-Inertia": "true", "X-Inertia-Partial-Component": "Board",
                   "X-Inertia-Partial-Data": "notes", "X-Inertia-Version": data["version"]}
        reply, raw = self.visit("/board", **headers)
        self.assertEqual(reply["X-Inertia"], "true")
        self.assertEqual(set(json.loads(raw)["props"]), {"errors", "notes"})
        reply, raw = self.visit("/board", **{**headers, "X-Inertia-Partial-Except": "notes"})
        self.assertNotIn("notes", json.loads(raw)["props"])
        reply, _ = self.visit("/board?lang=pt", 409, **{**headers, "X-Inertia-Version": "old"})
        self.assertEqual(reply["X-Inertia-Location"], "/board?lang=pt")
        headers, source = self.visit("/assets/app.js")
        self.assertEqual(source, "console.log('example')")
        self.assertEqual(headers.get_content_type(), "text/javascript")
        self.visit("/assets/private.js", 404)
        self.visit("/assets/main.vel", 404)

    def test_ordered_tasks_safe_input_and_deadline(self):
        _, text = self.visit("/pair?text=a%20%26%20b", body={"recipient": "ana", "name": "Ana"})
        result = json.loads(text)
        self.assertEqual(result[0]["stdout"], "a & b")
        self.assertEqual(json.loads(result[1]["stdout"])["message"], "Welcome, Ana!")
        self.visit("/command?name=unknown", 422)
        self.visit("/command?name=large", 422)
        _, text = self.visit("/command?name=wait")
        self.assertTrue(json.loads(text)["timeout"])
        _, text = self.visit("/command?name=environment")
        self.assertNotIn("HOME=", json.loads(text)["stdout"])
        self.visit("/ready")

    def test_scoped_bindings_routes_dates_and_rate_limits(self):
        for _ in range(5):
            _, page = self.visit("/scope?args=%7B%22name%22%3A%22S%C3%A3o+Miguel%22%7D")
            self.assertEqual(page, "guest 1970-01-01T00:00:00Z sao-miguel /hello/S%C3%A3o%20Miguel")
        self.visit("/scope?args=%7B%7D", 422)
        self.visit("/limit")
        headers, _ = self.visit("/limit")
        self.assertEqual(headers["X-RateLimit-Remaining"], "0")
        headers, _ = self.visit("/limit", 429)
        self.assertGreater(int(headers["Retry-After"]), 0)
