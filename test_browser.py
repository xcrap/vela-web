"""Opt-in browser and Pusher interoperability. Use pre-installed test dependencies."""

import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from build import HERE, ROOT, SCRATCH, compile_app
from migrations import migrate
from transport import local_server


@unittest.skipUnless(os.getenv("VELA_TEST_CLIENTS"), "set VELA_TEST_CLIENTS as described in docs/frontend.md")
class Clients(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        SCRATCH.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(prefix="browser-", dir=SCRATCH)
        cls.addClassCleanup(tmp.cleanup)
        cls.root = Path(tmp.name)
        cls.program = cls.root / "server"
        compile_app(HERE / "starter", cls.program)

    def test_clients(self):
        cache = Path(os.environ["VELA_TEST_CLIENTS"])
        env = {k: v for k, v in os.environ.items() if not k.startswith("VELA_")}
        env.update(VELA_SSR_NODE=shutil.which("node"), VELA_PUSHER_KEY="web-test",
                   VELA_PUSHER_SECRET="synthetic-secret-" * 3, VELA_ENV="testing")
        for client in ("vue", "react", "svelte"):
            with self.subTest(client=client):
                app = self.root / client
                subprocess.run([ROOT / "vela", "web", "new", app, "--frontend", client],
                               stdout=subprocess.DEVNULL, check=True)
                # Reuse only dependencies. Compile resources freshly from this checkout.
                (app / "node_modules").symlink_to(cache / ("new-" + client) / "node_modules")
                subprocess.run(["npm", "run", "build:ssr"], cwd=app, stdout=subprocess.DEVNULL,
                               check=True, timeout=90)
                db = app / "storage/app.sqlite3"
                migrate(app, db)
                with patch.dict(os.environ, env, clear=True), local_server(app, self.program, db) as host:
                    subprocess.run(["node", HERE / "browser.cjs", f"http://{host[0]}:{host[1]}/",
                                    self.chrome], check=True, timeout=45)

    chrome = os.getenv("VELA_TEST_CHROMIUM", "")
