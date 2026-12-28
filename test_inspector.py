from http.cookies import SimpleCookie
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from build import SCRATCH, compile_app
from checks import request
from cli import scaffold
from migrations import migrate
import services
from transport import local_server


class Inspector(unittest.TestCase):
    def test_native_history_survives_handler_exit_and_omits_inputs(self):
        SCRATCH.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=SCRATCH) as tmp:
            app = Path(tmp) / "site"
            scaffold(app, quiet=True)
            main = app / "main.vel"
            main.write_text("import orm\n" + main.read_text().replace("    r = router.start(request)", '''
    r = router.start(request)
    r = router.get(r, "/bad/{secret}")
    if r.matched { fail("private details") }
    r = router.get(r, "/loop/{secret}")
    if r.matched {
        for i in 0..4 {
            item = orm.find(request.database, "notes", text(i))
            if !item.ok { return web.error(503, "read failed") }
        }
        return web.data(200, "{}")
    }'''))
            db = app / "storage/app.sqlite3"
            migrate(app, db)
            services.prepare(db)
            program = app / "binary"
            compile_app(app, program)
            with local_server(app, program, db, isolated=True) as host:
                self.assertEqual(request(host, SimpleCookie(), "GET", "/__vela")[0].status, 404)
            env = {k: v for k, v in os.environ.items() if not k.startswith("VELA_")}
            env.update(VELA_WEB_INSPECT="1", VELA_WORKERS="1")
            with patch.dict(os.environ, env, clear=True), local_server(app, program, db) as host:
                def get(path, status=200):
                    result, data = request(host, SimpleCookie(), "GET", path)
                    self.assertEqual(result.status, status, data[:160])
                    self.assertNotIn("hidden-input", data)
                    self.assertNotIn("private details", data)
                    return data
                get("/loop/hidden-input?q=hidden-input")
                get("/bad/hidden-input", 500)
                data = json.loads(get("/__vela?format=json"))
                self.assertEqual(len(data["requests"]), 2)
                crash, read = data["requests"]
                self.assertEqual(crash["outcome"], "Worker failure")
                self.assertEqual(read["queries"], 4)
                self.assertEqual(read["warnings"], 1)
                self.assertEqual(read["route"], "/loop/{secret}")
                html = get("/__vela")
                self.assertIn("Worker failure", html)
                self.assertIn("possible N+1", html)
