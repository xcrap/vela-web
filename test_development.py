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
