"""CLI suite regressions. Use real compiled routes and private loopback data."""

import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from build import ROOT, SCRATCH


class Suite(unittest.TestCase):
    def setUp(self):
        SCRATCH.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(prefix="suite-test-", dir=SCRATCH)
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.app = self.base / "Field book"
        self.report = self.base / "coverage.json"
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("VELA_")}
        self.env.update(VELA_DATABASE_URL="invalid://never-use", VELA_ENV="production")
        if os.getenv("VELA_TEST_CHROMIUM"):
            self.env["VELA_TEST_CHROMIUM"] = os.environ["VELA_TEST_CHROMIUM"]
        self.cli("new")

    def cli(self, command, *args, ok=True):
        result = subprocess.run([ROOT / "vela", "web", command, self.app, *args], env=self.env,
                                cwd=ROOT, timeout=100, capture_output=True, text=True)
        self.assertEqual(result.returncode == 0, ok, result.stderr + result.stdout)
        return result.stdout if ok else result.stderr

    def write(self, name, cases):
        source = self.app / name
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_text(json.dumps(cases))

    def test_form_sessions_and_database_assertions(self):
        title = "Terceira & São Jorge's view"
        cases = [
            {"method": "GET", "path": "/", "status": 200, "head": {"title": "Index · Field notes"},
             "containsInOrder": ["Pico skyline", "Porto Pim"], "database": [{"table": "notes", "count": 2}]},
            {"method": "POST", "path": "/notes", "form": {"title": title}, "csrf": True, "status": 303,
             "database": [{"table": "notes", "where": {"title": title}, "exists": True},
                          {"table": "notes", "where": {"title": "unknown"}, "exists": False}]},
            {"method": "GET", "path": "/api/notes", "status": 200, "session": "other",
             "jsonTypes": {"$": "array", "0.title": "string", "0.id": "integer"},
             "database": [{"table": "notes", "count": 3}]},
        ]
        self.write("tests.json", cases)
        self.cli("suite")
        self.cli("test")
        cases[-1]["database"][0]["count"] = 2
        self.write("tests.json", cases)
        self.assertIn("database assertion failed", self.cli("test", ok=False))

    def hits(self):
        doc = json.loads(self.report.read_text())
        self.assertEqual(doc["covered"], sum(r["hits"] > 0 for r in doc["routes"]))
        self.assertEqual(doc["total"], len(doc["routes"]))
        self.assertAlmostEqual(doc["percent"], 100 * doc["covered"] / doc["total"], places=5)
        return {(r["method"], r["path"]): r["hits"] for r in doc["routes"] if r["hits"]}

    def test_isolated_parallel_files_exact_matches(self):
        # Both isolated databases must create an independent note with id 3.
        for name, title in (("tests.json", "Evening tide"), ("tests/other.json", "Morning tide")):
            self.write(name, [
                {"method": "POST", "path": "/api/notes", "status": 201, "body": {"title": title}},
                {"method": "GET", "path": "/api/notes?q=tide", "status": 200, "save": {"id": "0.id"},
                 "jsonPath": {"0.id": 3, "0.title": title}},
                {"method": "GET", "path": "/notes/{{id}}", "status": 200, "contains": title},
                {"method": "HEAD", "path": "/notes/1", "status": 200, "text": ""},
                {"method": "GET", "path": "/notes/999", "status": 404},
                {"method": "POST", "path": "/notes", "status": 403, "body": {"title": "Missing token"}},
                {"method": "DELETE", "path": "/api/notes", "status": 405},
                {"method": "GET", "path": "/up", "status": 200},
                {"method": "GET", "path": "/missing", "status": 404},
            ])
        self.write("tests/browser/ignored.json", [])
        out = self.cli("suite", "--jobs", "2", "--coverage", self.report, "--min-coverage", "0.5")
        self.assertIn("Route coverage: 3/", out)
        self.assertLess(out.index("tests.json"), out.index("tests/other.json"))
        self.assertEqual(self.hits(), {("GET", "/api/notes"): 2, ("POST", "/api/notes"): 2,
                                       ("GET", "/notes/{id}"): 6})
        self.assertNotIn("tide", self.report.read_text())
        self.assertFalse((self.app / "storage").exists())
        self.assertIn("already exists", self.cli("suite", "--coverage", self.report, ok=False))

    def test_redirects_csrf_and_coverage_floor(self):
        (self.app / "tests.json").unlink()
        self.write("tests/form.json", [
            {"method": "POST", "path": "/notes", "status": 200, "csrf": True, "follow": True,
             "body": {"title": "Follow this note"}, "contains": "Follow this note"},
        ])
        error = self.cli("suite", "--coverage", self.report, "--min-coverage", "100", ok=False)
        self.assertIn("below 100%", error)
        self.assertEqual(self.hits(), {("GET", "/auth/csrf"): 1, ("POST", "/notes"): 1, ("GET", "/"): 1})

    def test_file_failures_and_original_test_command(self):
        self.write("tests.json", [{"method": "GET", "path": "/", "status": 200}])
        self.write("tests/a.json", [{"method": "GET", "path": "/", "status": 404}])
        self.write("tests/b.json", [{"method": "GET", "path": "/notes/{{id}}", "status": 200}])
        self.assertIn("1 HTTP tests passed", self.cli("test"))
        error = self.cli("suite", "--jobs", "2", ok=False)
        self.assertIn("tests/a.json case 1: expected 404, got 200", error)
        self.assertIn("tests/b.json case 1: unknown saved variable id", error)
        (self.app / "tests/b.json").unlink()
        (self.app / "tests/b.json").symlink_to(self.app / "tests.json")
        self.assertIn("regular suite file", self.cli("suite", ok=False))

    def test_invalid_options(self):
        for option, value in (("--jobs", "0"), ("--jobs", "9"), ("--min-coverage", "-1"),
                              ("--min-coverage", "NaN"), ("--min-coverage", "100.01")):
            self.assertIn(option, self.cli("suite", option, value, ok=False))

    @unittest.skipUnless(os.getenv("VELA_TEST_BROWSER") == "1", "set VELA_TEST_BROWSER=1 and install Playwright")
    def test_real_browser(self):
        self.write("tests.json", [{"method": "GET", "path": "/api/notes", "status": 200, "jsonCount": {"$": 2}}])
        self.write("tests/browser/note.json", [
            {"visit": "/", "visible": "#title"},
            {"fill": "#title", "value": "Watch the tide"},
            {"click": "form button", "contains": "Watch the tide"},
            {"click": "a[href='/notes/3']", "path": "/notes/3", "visible": "h1", "contains": "Watch the tide"},
        ])
        self.cli("suite", "--browser", "--jobs", "2", "--coverage", self.report)
        self.assertEqual(self.hits(), {("GET", "/api/notes"): 1, ("POST", "/notes"): 1, ("GET", "/"): 2,
                                       ("GET", "/notes/{id}"): 1})
        self.write("tests/browser/note.json", [{"visit": "//example.invalid/"}])
        self.assertIn("expected a local path", self.cli("suite", "--browser", ok=False))


if __name__ == "__main__":
    unittest.main()
