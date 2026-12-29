"""Offline checks for the provider runner. No provider binaries are launched."""

from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import cli
from integrations import verify


class ProviderVerification(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.fixture = self.root / "integrations"
        self.fixture.mkdir()
        self.env = {"PATH": os.defpath, "HOME": tmp.name, "VELA_AI_KEY": "private-value",
                    "VELA_DATABASE_URL": "private-value", "AWS_SECRET_ACCESS_KEY": "private-value",
                    "VELA_TEST_OTHER": "private-value"}

    def test_missing_tools_from_outside_an_app(self):
        result = subprocess.run([sys.executable, "-B", cli.HERE / "cli.py", "providers:verify"],
                                cwd=self.root, env=self.env, capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertFalse(result.stderr)
        data = json.loads(result.stdout)
        self.assertEqual(data["status"], "failed")
        self.assertEqual([r["provider"] for r in data["providers"]], ["ai", "search", "storage", "mail", "sqs"])
        for row in data["providers"]:
            self.assertEqual(row["status"], "failed")
            self.assertIn("VELA_TEST_", row["error"])
        self.assertNotIn("private-value", result.stdout)

    def test_reject_unknown_provider_and_detached_release(self):
        for packaged, name in [(False, "missing"), (True, "mail")]:
            with self.subTest(packaged=packaged), patch.object(cli, "PACKAGED", packaged), \
                    patch.object(sys, "argv", ["cli.py", "providers:verify", name]), \
                    redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as exc:
                cli.arguments()
            self.assertEqual(exc.exception.code, 2)

    def invoke(self, *names, expected=0):
        for _, tools in verify.PROVIDERS.values():
            for tool in tools:
                self.env["VELA_TEST_" + tool] = sys.executable
        out = io.StringIO()
        with patch.object(verify, "HERE", self.fixture), patch.object(verify, "SCRATCH", self.root / "tmp"), \
                patch.dict(os.environ, self.env, clear=True), redirect_stdout(out), \
                patch.object(sys, "argv", ["cli.py", "providers:verify", *names]):
            if expected:
                with self.assertRaises(SystemExit) as exc:
                    cli.main()
                self.assertEqual(exc.exception.code, expected)
            else:
                cli.main()
        self.assertFalse(list((self.root / "tmp").iterdir()))
        self.assertNotIn("private-value", out.getvalue())
        self.assertNotIn(str(self.root), out.getvalue())
        return json.loads(out.getvalue())

    def test_subset_deduplicates_and_isolates_each_child(self):
        (self.root / ".rustup").mkdir()
        for name in ("search", "mail"):
            backend, (tool,) = verify.PROVIDERS[name]
            (self.fixture / f"{name}.py").write_text(f"""
import json, os, sys
assert sys.dont_write_bytecode
assert [k for k in os.environ if k.startswith("VELA_TEST_")] == ["VELA_TEST_{tool}"]
assert "private-value" not in os.environ.values()
assert os.environ["HOME"] == os.environ["TMPDIR"]
assert os.environ["RUSTUP_HOME"] == {str(self.root / ".rustup")!r}
print("private-value", file=sys.stderr)
print(json.dumps(dict(provider="{name}", backend="{backend}", status="passed",
                      checks=["assertion", "private-value"], body="private-value")))
""")
        result = self.invoke("mail", "search", "mail")
        self.assertEqual(result, {"status": "passed", "providers": [
            {"provider": "mail", "backend": "Mailpit", "status": "passed", "checks": 2},
            {"provider": "search", "backend": "Meilisearch", "status": "passed", "checks": 2}]})

    def test_reports_all_failures_without_raw_output(self):
        for name, body in {
            "ai": 'print("private-value")',
            "storage": 'print("private-value" * 10000)',
            "sqs": 'print(\'{"provider":"other","status":"passed","checks":["private-value"]}\')',
            "mail": 'print(\'{"provider":"mail","backend":"Mailpit","status":"passed","checks":[]}\')',
            "search": 'raise SystemExit("private-value")',
        }.items():
            (self.fixture / f"{name}.py").write_text(body)
        result = self.invoke(expected=1)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(len(result["providers"]), 5)
        for row in result["providers"]:
            self.assertEqual(row["status"], "failed")
            self.assertIn("Provider check failed", row["error"])

    def test_terminates_stuck_probe(self):
        (self.fixture / "ai.py").write_text("import signal\nsignal.pause()")
        with patch.object(verify, "TIMEOUT", 0.1):
            result = self.invoke("ai", expected=1)
        self.assertIn("timed out", result["providers"][0]["error"])


if __name__ == "__main__":
    unittest.main()
