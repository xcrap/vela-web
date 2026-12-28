"""Verify boot order and service injection through a real HTTP request."""

from http.cookies import SimpleCookie
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from build import ROOT, SCRATCH
from checks import request
from transport import local_server


class Application(unittest.TestCase):
    def setUp(self):
        SCRATCH.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(prefix="application-", dir=SCRATCH)
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.app = self.base / "notes"
        self.packages = self.base / "packages"
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("VELA_")}

    def cli(self, *args, ok=True):
        result = subprocess.run([ROOT / "vela", "web", *args], env=self.env, capture_output=True,
                                timeout=90, text=True)
        self.assertEqual(result.returncode == 0, ok, result.stderr)
        return result.stdout if ok else result.stderr

    def provider(self, folder, name, version, requires, function):
        directory = self.packages / folder
        directory.mkdir(parents=True)
        (directory / "vela-web.json").write_text(json.dumps({
            "provider": name, "version": version, "requires": requires}))
        (directory / f"{name}.vel").write_text(
            "import context\nfn register() -> Result {\n" + function + "\n}\n")

    def get(self, path, status, **env):
        with patch.dict(os.environ, {**self.env, **env}, clear=True):
            with local_server(self.app, self.base / "app", self.app / "storage/app.sqlite3") as host:
                reply, text = request(host, SimpleCookie(), "GET", path)
                self.assertEqual(reply.status, status, text[:200])
                return json.loads(text)

    def test_dependency_discovery_and_boot(self):
        self.cli("new", self.app)
        self.provider("reports", "reports", "1.0.0", {"zebra": "^1.2.0"},
                      'value = context.resolve("zebra")?\nreturn context.bind("reports", value)')
        self.provider("v2", "zebra", "2.0.0", {}, 'return failure("wrong version")')
        self.assertIn("incompatible", self.cli("package:discover", self.app, self.packages, ok=False))
        self.assertFalse((self.app / "reports.vel").exists())
        self.provider("v1", "zebra", "1.9.0", {}, 'return context.bind("zebra", "striped")')
        self.cli("package:discover", self.app, self.packages)
        self.assertEqual(self.cli("package:list", self.app), "zebra 1.9.0\nreports 1.0.0\n")
        main = self.app / "main.vel"
        main.write_text("import context\n" + main.read_text().replace(
            "    r = router.start(request)", '''    r = router.start(request)
    if request.path == "/reports" {
        report = context.resolve("reports")
        return web.data(200, json.quote(report.value))
    }'''))
        self.cli("migrate", self.app)
        self.cli("build", self.app, "-o", self.base / "app")
        self.assertEqual(self.get("/reports", 200), "striped")

    def test_cycle_rejected_and_registry_preserved(self):
        self.cli("new", self.app)
        self.provider("a", "foo", "1.2.0", {"bar": "*"}, 'return success("")')
        self.provider("b", "bar", "1.2.0", {"foo": "*"}, 'return success("")')
        self.assertIn("cycle", self.cli("package:discover", self.app, self.packages, ok=False))
        self.assertFalse((self.app / "providers.json").exists())
        (self.app / "providers.vel").write_text("// local edit")
        self.cli("package:new", self.base / "custom")
        self.assertIn("overwrite", self.cli("package:add", self.app, self.base / "custom", ok=False))
        self.assertEqual((self.app / "providers.vel").read_text(), "// local edit")

    def test_openapi_from_source_and_release(self):
        self.cli("new", self.app)
        doc = json.loads(self.cli("openapi", self.app))
        self.assertEqual(doc["paths"]["/notes/{id}"]["get"]["parameters"][0]["name"], "id")
        self.assertTrue(doc["paths"]["/api/notes"]["post"]["requestBody"]["required"])
        output = self.base / "release"
        self.cli("release", self.app, "-o", output)
        self.assertEqual(doc, json.loads(subprocess.check_output([output / "web", "openapi"])))
        (self.app / "config/openapi.json").write_text('{"operations":{"GET /gone":{}}}')
        self.assertIn("Unmatched", self.cli("openapi", self.app, ok=False))

    @unittest.skipUnless(os.getenv("VELA_TEST_COMPILER_05"), "Set VELA_TEST_COMPILER_05 to a 0.5 compiler")
    def test_dependency_injection(self):
        self.env["VELA_WEB_COMPILER"] = os.environ["VELA_TEST_COMPILER_05"]
        self.cli("new", self.app, "--typed")
        self.cli("migrate", self.app)
        self.cli("build", self.app, "-o", self.base / "app")
        feed = self.get("/api/feed", 200, VELA_CONFIG_FEED_SIZE="1", VELA_CONFIG_FEED_TITLE="Ilhas")
        self.assertEqual(feed, {"title": "Ilhas", "notes": [{"id": 2, "title": "Sketch the Pico skyline"}]})
        self.get("/api/feed", 503, VELA_CONFIG_FEED_SIZE="900")
        main = self.app / "main.vel"
        self.assertIn("pipeline.serve", main.read_text())
        self.assertIn("HTTP tests passed", self.cli("test", self.app))
        main.write_text(main.read_text().replace("feed.resolve, feed.index", "feed.resolve, controller.index"))
        check = subprocess.run([self.env["VELA_WEB_COMPILER"], "check", main],
                               capture_output=True, text=True, timeout=30)
        self.assertNotEqual(check.returncode, 0)
        self.assertIn("controller.index", check.stderr)
