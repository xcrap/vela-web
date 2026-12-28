"""Inspect the same compiled route table from source and a detached release."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from build import ROOT, SCRATCH


class RouteListing(unittest.TestCase):
    def test_source_and_detached_release(self):
        SCRATCH.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=SCRATCH) as tmp:
            root = Path(tmp)
            app, bundle = root / "app", root / "release"
            web = [ROOT / "vela", "web"]
            env = {k: v for k, v in os.environ.items() if not k.startswith("VELA_")}

            def run(*args, status=0):
                result = subprocess.run(args, cwd=root, env=env, text=True, capture_output=True, timeout=90)
                self.assertEqual(result.returncode, status, result.stderr)
                return result.stdout if not status else result.stderr

            run(*web, "new", app)
            listing = run(*web, "routes", app)
            self.assertIn("GET\t/notes/{id}\n", listing)
            self.assertEqual(run(*web, "route:list", app), listing)
            expected = [{"method": "GET", "path": "/api/notes/export"},
                        {"method": "GET", "path": "/api/notes"}]
            filters = ["--json", "--method", "get", "--path", "api/notes"]
            self.assertEqual(json.loads(run(*web, "route:list", app, *filters)), expected)
            self.assertIn("invalid choice", run(*web, "routes", app, "--method", "UNKNOWN", status=2))
            run(*web, "release", app, "-o", bundle)
            shutil.rmtree(app)
            launcher = bundle / "web"
            self.assertEqual(run(launcher, "routes"), listing)
            self.assertEqual(json.loads(run(launcher, "route:list", *filters)), expected)
            self.assertEqual(run(launcher, "routes", "--method", "POST", "--path", "api/notes"),
                             "POST\t/api/notes\n")
            self.assertEqual(run(launcher, "route:list", "--path", "{id}", "--method", "GET",
                                 "--method", "DELETE"), "DELETE\t/auth/tokens/{id}\nGET\t/notes/{id}\n")
            self.assertEqual(json.loads(run(launcher, "route:list", "--json", "--path", "/missing")), [])


if __name__ == "__main__":
    unittest.main()
