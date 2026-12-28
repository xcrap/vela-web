"""A blocked task must release the ordinary worker and never replay a write."""
from concurrent.futures import ThreadPoolExecutor
from http.cookies import SimpleCookie
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import time
import unittest
from unittest.mock import patch

from build import SCRATCH, compile_app
from checks import request
from cli import scaffold
from migrations import migrate
from transport import local_server


class Deferred(unittest.TestCase):
    def test_handler_slot_and_failure(self):
        SCRATCH.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=SCRATCH) as tmp:
            app = Path(tmp) / "app"
            scaffold(app, quiet=True)
            main = app / "main.vel"
            main.write_text("import tasks\n" + main.read_text().replace("    r = router.start(request)", r'''
    r = router.start(request)
    if request.path == "/job" { return tasks.defer("welcome", request.body, 3000) }
    if request.path == "/hold" { return tasks.defer("hold", "{}", 7000) }
    if request.path == "/timeout" { return tasks.defer("hold", "{}", 250) }
    if request.path == "/crash" { return tasks.defer("crash", "{}", 3000) }'''))
            jobs = app / "jobs.vel"
            jobs.write_text('import sqlite\n' + jobs.read_text().replace('    if name == "welcome"', r'''
    if name == "hold" {
        writeFile("started", "1")?
        input = readFile("gate")
        return success("{\"done\":true}")
    }
    if name == "crash" {
        sqlite.exec(database, "INSERT INTO notes(title) VALUES ('once')")?
        fail("private details")
    }
    if name == "welcome"'''))
            db = app / "storage/app.sqlite3"
            migrate(app, db)
            os.mkfifo(app / "gate")
            program = app / "server"
            compile_app(app, program)
            env = {k: v for k, v in os.environ.items() if not k.startswith("VELA_")}
            env["VELA_WORKERS"] = "1"
            with patch.dict(os.environ, env, clear=True), local_server(app, program, db) as host:
                def get(path, status):
                    result, data = request(host, SimpleCookie(), "GET", path)
                    self.assertEqual(result.status, status, data[:140])
                    self.assertNotIn("private details", data)
                    return json.loads(data)
                with ThreadPoolExecutor(max_workers=1) as pool:
                    task = pool.submit(get, "/hold", 200)
                    deadline = time.monotonic() + 5
                    while not (app / "started").exists() and time.monotonic() < deadline:
                        time.sleep(.02)
                    self.assertTrue((app / "started").exists())
                    self.assertEqual(get("/ready", 200), {"status": "ready"})
                    self.assertFalse(task.done())
                    with os.fdopen(os.open(app / "gate", os.O_WRONLY | os.O_NONBLOCK), "w"):
                        pass
                    self.assertEqual(task.result(), {"done": True})
                get("/timeout", 504)
                get("/crash", 500)
                result, data = request(host, SimpleCookie(), "POST", "/job", {"name":"Vi", "recipient":"r"})
                self.assertEqual(result.status, 200)
                self.assertEqual(json.loads(data)["message"], "Welcome, Vi!")
                db_conn = sqlite3.connect(db)
                self.assertEqual(db_conn.execute("SELECT COUNT(*) FROM notes WHERE title='once'").fetchone()[0], 1)
                db_conn.close()
