"""Portable deployment checks using the CLI's Linux SDK selection."""
from contextlib import closing
import hashlib
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import selectors
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[3]
CLI = ROOT / "vela"
if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from web_compiler import linux_sysroot


class Plan(unittest.TestCase):
    def setUp(self):
        (ROOT / ".build").mkdir(exist_ok=True)
        scratch = tempfile.TemporaryDirectory(dir=ROOT / ".build")
        self.addCleanup(scratch.cleanup)
        self.app = Path(scratch.name) / "notes"
        self.output = self.app.parent / "release"
        subprocess.run([CLI, "web", "new", self.app, "--concurrent"], check=True, stdout=subprocess.PIPE)

    def plan(self, *args, error=False, env=None):
        result = subprocess.run([CLI, "web", "deploy:plan", self.app, "-o", self.output, *args],
                                text=True, capture_output=True, timeout=360, env=env)
        message = result.stdout + result.stderr
        self.assertEqual(result.returncode == 0, not error, message)
        return message

    def test_bad_options_and_no_overwrite(self):
        for option, value in [("--workers", "0"), ("--workers", "33"), ("--port", "80"),
                              ("--handler-timeout-ms", "0"), ("--handler-timeout-ms", "300001"),
                              ("--sysroot", self.app)]:
            with self.subTest(option=option):
                self.assertIn(option, self.plan(option, value, error=True))
                self.assertFalse(self.output.exists())
        if sys.platform != "linux":
            env = dict(os.environ, VELA_LINUX_SYSROOT="")
            self.assertIn("--sysroot", self.plan(error=True, env=env))
        self.output.mkdir()
        (self.output / "server").write_text("preserve")
        self.assertIn("already exists", self.plan(error=True))
        self.assertEqual((self.output / "server").read_text(), "preserve")

    def check_startup(self, state):
        # Exercise the generated startup and working-directory contract
        # on this host. Cross builds need a separate native test binary.
        fixture = self.app.parent / "smoke"
        shutil.copytree(self.output, fixture)
        if sys.platform != "linux":
            (fixture / "server").unlink()
            subprocess.run([CLI, "web", "build", self.app, "-o", fixture / "server"], check=True,
                           timeout=360, stdout=subprocess.PIPE)
        settings = json.loads((fixture / "plan.json").read_text())
        settings["port"] = 0
        (fixture / "plan.json").write_text(json.dumps(settings))
        command = [sys.executable, "-IB", fixture / "start.py", "--state", state]
        with subprocess.Popen(command, stdout=subprocess.PIPE, text=True, cwd=state) as proc:
            try:
                with selectors.DefaultSelector() as selector:
                    selector.register(proc.stdout, selectors.EVENT_READ)
                    self.assertTrue(selector.select(timeout=10))
                banner = proc.stdout.readline()
                self.assertIn("Serving http://127.0.0.1:", banner)
                port = int(banner.strip().rsplit(":", 1)[1].rstrip("/"))
                with closing(HTTPConnection("127.0.0.1", port, timeout=5)) as client:
                    client.request("GET", "/summary/pt")
                    reply = client.getresponse()
                    self.assertEqual(reply.status, 200)
                    self.assertIn(b"Notas de campo", reply.read())
            finally:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    raise

    @unittest.skipUnless(sys.platform == "linux" or linux_sysroot(), "Set VELA_LINUX_SYSROOT for GNU cross-build")
    def test_compiled_plan(self):
        secret = self.app / ".env"
        secret.write_text("synthetic-secret")
        (self.app / "storage").mkdir()
        (self.app / "storage/app.sqlite3").write_text("synthetic-state")
        link = self.app / "migrations/099_link.sql"
        link.symlink_to(secret)
        self.assertIn("regular SQL migration", self.plan(error=True))
        self.assertFalse(self.output.exists())
        link.unlink()
        for directory, name in (("views", "unsafe.html"), ("lang", "unsafe.json")):
            link = self.app / directory / name
            link.symlink_to(secret)
            self.assertIn("regular", self.plan(error=True))
            self.assertFalse(self.output.exists())
            link.unlink()
        self.plan("--workers", "3", "--port", "8897", "--handler-timeout-ms", "800")
        bundle = self.output
        binary = (bundle / "server").read_bytes()
        self.assertEqual(binary[:6], b"\x7fELF\x02\x01")
        self.assertEqual(int.from_bytes(binary[18:20], "little"), 183)
        self.assertTrue(os.access(bundle / "server", os.X_OK))
        self.assertIn(b"--vela-handler", binary)
        self.assertNotIn(b"synthetic-secret", binary)
        self.assertNotIn(b"synthetic-state", binary)
        self.assertEqual(json.loads((bundle / "plan.json").read_text()), {
            "target": "aarch64-linux-gnu", "bind": "127.0.0.1", "port": 8897,
            "workers": 3, "handler_timeout_ms": 800})
        expected = {"plan.json", "server", "README.md", "start.py", "migrations.py", "Dockerfile",
                    ".dockerignore", "vela-web.service", "migrations/001_notes.sql", "migrations/002_welcome.sql",
                    "views/summary.html", "lang/en.json", "lang/pt.json"}
        files = {str(f.relative_to(bundle)) for f in bundle.rglob("*") if f.is_file()}
        self.assertEqual(files, expected | {"SHA256SUMS"})
        for entry in (bundle / "SHA256SUMS").read_text().splitlines():
            digest, name = entry.split("  ", 1)
            self.assertEqual(digest, hashlib.sha256((bundle / name).read_bytes()).hexdigest())
            expected.remove(name)
        self.assertEqual(expected, set())
        self.assertIn("http://127.0.0.1:8897/", (bundle / "README.md").read_text())
        self.assertIn("StateDirectory=vela-web", (bundle / "vela-web.service").read_text())
        self.assertIn("USER 65532:65532", (bundle / "Dockerfile").read_text())
        state = self.app.parent / "state"
        command = [sys.executable, "-IB", bundle / "start.py", "--state", state]
        for mode in ("--migrate-only", "--migrate-only", "--check"):
            subprocess.run([*command, mode], check=True, stdout=subprocess.PIPE)
        with closing(sqlite3.connect(state / "app.sqlite3")) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM notes").fetchone()[0], 2)
        self.check_startup(state)
        (bundle / "migrations/001_notes.sql").write_text("SELECT 1;")
        changed = subprocess.run([*command, "--migrate-only"], capture_output=True)
        self.assertNotEqual(changed.returncode, 0)
        self.assertIn(b"history changed", changed.stderr)


if __name__ == "__main__":
    unittest.main(verbosity=2)
