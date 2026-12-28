"""One handler's fatal error must never terminate another request or the listener."""

from concurrent.futures import ThreadPoolExecutor
from http.cookies import SimpleCookie
import json
import os
from pathlib import Path
import shutil
import sqlite3
import socket
import signal
import subprocess
import time
from urllib.parse import urlsplit
import tempfile
import unittest
from unittest.mock import patch

from build import HERE, SCRATCH, compile_app
from checks import request
from transport import local_server

PROGRAM = r'''import web
import sqlite

fn main() {
    r = web.request()
    if r.path == "/fail" {
        web.setHeader("x-private", "secret")
        sqlite.exec(r.database, "insert into writes values ('one')")?
        fail("secret")
    }
    if r.path == "/bounds" {
        path = r.path
        print(path[path.len])
    }
    if r.path == "/error" { failure("secret")? }
    if r.path == "/loop" {
        writeFile(r.database + ".entered", "yes")?
        i = 0
        while r.path == "/loop" { i = i + 1 }
        print(i)
    }
    if r.path == "/socket" {
        web.send(web.socket("events"))
        return
    }
    if r.path == "/message" { web.broadcast("events", "ready") }
    web.send(web.html(200, escapeHtml(r.path)))
}
'''


class FatalIsolation(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        SCRATCH.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(prefix="isolation-", dir=SCRATCH)
        cls.addClassCleanup(tmp.cleanup)
        cls.app = Path(tmp.name)
        for file in (HERE / "starter").glob("*.vel"):
            shutil.copyfile(file, cls.app / file.name)
        (cls.app / "main.vel").write_text(PROGRAM)
        cls.exe = cls.app / "server"
        compile_app(cls.app, cls.exe)

    def setUp(self):
        self.database = self.app / self._testMethodName
        db = sqlite3.connect(self.database)
        db.execute("create table writes(value text)")
        self.addCleanup(db.close)
        self.db = db
        env = {k: v for k, v in os.environ.items() if not k.startswith("VELA_")}
        env.update(VELA_WORKERS="2", VELA_REQUEST_TIMEOUT_MS="900", VELA_WORKER_REQUESTS="5")
        with patch.dict(os.environ, env, clear=True):
            server = local_server(self.app, self.exe, self.database)
            self.address = server.__enter__()
            self.addCleanup(server.__exit__, None, None, None)

    def visit(self, path):
        response, body = request(self.address, SimpleCookie(), "GET", path)
        self.assertNotIn("x-private", response.headers)
        self.assertNotIn("secret", body)
        if path in ("/fail", "/bounds", "/error", "/loop"):
            self.assertEqual(response.status, 504 if path == "/loop" else 500)
            self.assertEqual(list(json.loads(body)), ["error"])
        else:
            self.assertEqual((response.status, body), (200, path))

    def test_recovers_without_replaying_writes(self):
        for path in ("/fail", "/ok", "/error", "/fine", "/bounds", "/last"):
            self.visit(path)
        self.assertEqual(self.db.execute("select * from writes").fetchall(), [("one",)])

    def test_concurrent_worker_failures_and_recycling(self):
        with ThreadPoolExecutor(5) as pool:
            list(pool.map(self.visit, ["/bounds", "/a", "/error", "/b", "/c", "/d"] * 4))
        self.visit("/healthy")

    def test_timeout_and_replacement(self):
        with ThreadPoolExecutor(2) as pool:
            stuck = pool.submit(self.visit, "/loop")
            self.visit("/live")
            stuck.result()
        self.visit("/recovered")

    def test_websocket_survives_fatal_worker(self):
        with socket.create_connection(self.address, timeout=5) as conn, conn.makefile("rb") as stream:
            conn.sendall((f"GET /socket HTTP/1.1\r\nHost: 127.0.0.1:{self.address[1]}\r\n"
                          "Upgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Version: 13\r\n"
                          "Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n\r\n").encode())
            self.assertIn(b"101 Switching Protocols", stream.readline())
            while stream.readline() not in (b"", b"\r\n"):
                pass
            self.visit("/bounds")
            self.visit("/message")
            self.assertEqual(stream.read(7), b"\x81\x05ready")

    def test_worker_killed_in_handler_and_replaced(self):
        env = {k: v for k, v in os.environ.items() if not k.startswith("VELA_")}
        env["VELA_WORKERS"] = "1"
        with subprocess.Popen([self.exe, "--serve", "0", self.database], cwd=self.app, env=env,
                              stdout=subprocess.PIPE, text=True) as host:
            try:
                url = urlsplit(host.stdout.readline().split()[1])
                address = (url.hostname, url.port)
                children = ["/usr/bin/pgrep", "-P", str(host.pid)]
                worker = int(subprocess.check_output(children))
                with ThreadPoolExecutor(1) as pool:
                    active = pool.submit(request, address, SimpleCookie(), "GET", "/loop")
                    for _ in range(100):
                        if Path(str(self.database) + ".entered").exists():
                            break
                        time.sleep(0.03)
                    else:
                        self.fail("Worker did not enter the test handler")
                    os.kill(worker, signal.SIGKILL)
                    reply, body = active.result(timeout=5)
                self.assertEqual(reply.status, 500)
                self.assertEqual(list(json.loads(body)), ["error"])
                reply, text = request(address, SimpleCookie(), "GET", "/fresh")
                self.assertEqual((reply.status, text), (200, "/fresh"))
                self.assertNotEqual(int(subprocess.check_output(children)), worker)
            finally:
                host.terminate()
                host.wait(timeout=5)
