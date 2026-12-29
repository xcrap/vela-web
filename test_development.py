"""Start real CLI processes and ensure reload keeps serving after a compiler error."""

from contextlib import closing
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import selectors
import subprocess
import tempfile
import unittest
from urllib.parse import urlsplit

from build import ROOT, SCRATCH

WEB = [ROOT / "vela", "web"]


class Development(unittest.TestCase):
    def setUp(self):
        SCRATCH.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(prefix="dev-", dir=SCRATCH)
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.app = self.base / "notes"
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("VELA_")}
        self.cli("new", self.app, "--frontend", "react")
        self.cli("migrate", self.app)

    def cli(self, *args, ok=True):
        result = subprocess.run([*WEB, *args], env=self.env, capture_output=True, timeout=90, text=True)
        self.assertEqual(result.returncode == 0, ok, result.stderr)
        return result.stdout if ok else result.stderr

    def test_isolated_ticks(self):
        source = self.app / "commands.vel"
        source.write_text("import dates\n" + source.read_text().replace(
            '    if name == "notes:list"', '''    if name == "slow" { dates.pause(3000)? }
    if name == "fatal" {
        marker = readFile("seen")
        if marker.ok { return success("recovered") }
        writeFile("seen", "started")?
        fail("test fatal exit")
    }
    if name == "notes:list"'''))
        opts = ["--immediate", "--interval-ms", "10", "--jitter-ms", "2", "--max-runs", "2"]
        result = subprocess.run([*WEB, "tick:work", self.app, "fatal", *opts], env=self.env,
                                capture_output=True, timeout=90, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("recovered", result.stdout)
        self.assertIn("1 tick invocation", result.stderr)
        errors = self.cli("tick:work", self.app, "slow", "--timeout-ms", "50", *opts, ok=False)
        self.assertEqual(errors.count("timed out"), 2, errors)
        errors = self.cli("tick:work", self.app, "inspect", "--interval-ms", "0", ok=False)
        self.assertIn("interval", errors)

    def test_shutdown_tick(self):
        with subprocess.Popen([*WEB, "tick:work", self.app, "inspect", "--immediate", "--on-shutdown",
                               "--interval-ms", "60000"], env=self.env, stdout=subprocess.PIPE) as runner:
            try:
                with selectors.DefaultSelector() as selector:
                    selector.register(runner.stdout, selectors.EVENT_READ)
                    self.assertTrue(selector.select(timeout=60), "no initial tick")
                self.assertEqual(runner.stdout.readline(), b"{}\n")
                runner.terminate()
                self.assertEqual(runner.wait(timeout=10), 0)
                self.assertEqual(runner.stdout.read(), b"{}\n")
            finally:
                if runner.poll() is None:
                    runner.kill()

    def test_package_add_and_command_input(self):
        package = self.base / "billing"
        self.cli("package:new", package)
        self.cli("package:add", self.app, package)
        self.assertIn("already exists", self.cli("package:add", self.app, package, ok=False))
        self.assertTrue((self.app / "resources/app.jsx").exists())
        self.assertIn("billing", (self.app / "billing.vel").read_text())
        middleware = self.app / "middleware.vel"
        middleware.write_text("import billing\n" + middleware.read_text().replace(
            '    if web.production()', '''    registered = billing.register()
    if !registered.ok { return web.error(500, registered.error) }
    if web.production()'''))
        payload = self.base / "data"
        payload.write_text('{"title":"São Miguel"}')
        self.assertEqual(json.loads(self.cli("call", self.app, "inspect", "--input", payload)),
                         {"title": "São Miguel"})
        self.assertIn("Unknown application", self.cli("call", self.app, "missing", ok=False))

    def test_reload_and_failed_build(self):
        with subprocess.Popen([*WEB, "dev", self.app, "--port", "0"], env=self.env, text=True,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE) as dev:
            def receive(source):
                with selectors.DefaultSelector() as selector:
                    selector.register(source, selectors.EVENT_READ)
                    self.assertTrue(selector.select(timeout=45), "dev did not report a build")
                return source.readline()

            def get():
                with closing(HTTPConnection("127.0.0.1", port, timeout=8)) as client:
                    client.request("GET", "/")
                    return client.getresponse().read()

            try:
                line = receive(dev.stdout)
                self.assertIn("Serving", line)
                port = urlsplit(line.split()[1]).port
                self.assertIn(b"Field notes", get())
                main = self.app / "main.vel"
                main.write_text("bad program")
                self.assertTrue(receive(dev.stderr))
                self.assertIn(b"Field notes", get())
                main.write_text('import web\nfn main() { web.send(web.html(200, "changed")) }\n')
                self.assertEqual(receive(dev.stdout), line)
                self.assertEqual(get(), b"changed")
            finally:
                dev.terminate()
                dev.wait(timeout=15)
