"""Loopback-only transport tests for the persistent native worker."""
from contextlib import closing
from http.client import HTTPResponse
import json
from pathlib import Path
import shutil
import signal
import subprocess
import socket
import sqlite3
import sys
import tempfile
import unittest

WEB = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(WEB))
import migrations
import worker


class NativeHttp(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        scratch = tempfile.TemporaryDirectory(prefix="vela-native-http-")
        cls.addClassCleanup(scratch.cleanup)
        cls.work = Path(scratch.name)
        cls.app = cls.work / "notes"
        cls.program = cls.work / "serve"
        shutil.copytree(WEB / "example", cls.app, ignore=shutil.ignore_patterns("storage"))
        source = cls.app / "main.vel"
        declaration = "fn dispatch(request: web.Request) -> web.Response {"
        source.write_text(source.read_text().replace(declaration, declaration + '''
    if request.path == "/large" {
        page = "0123456789abcdef"
        for i in 0..18 { page = page + page }
        return web.html(200, page)
    }
    if request.path == "/bad-status" { return web.html(150, "invalid") }
    if request.path == "/bad-data" { return web.data(200, "{} []") }
    if request.path == "/bad-redirect" { return web.redirect("//external") }
    if request.path == "/bad-header" { return web.Response(405, "html", "GET\\nOops", "") }
'''))
        worker.build(cls.app, cls.program)

    def setUp(self):
        db = self.work / (self._testMethodName + ".sqlite3")
        self.database = db
        migrations.migrate(self.app, db)
        active = worker.running(self.app, self.program, db)
        self.server = active.__enter__()
        self.addCleanup(active.__exit__, None, None, None)
        self.host = "%s:%s" % self.server.server_address

    def request(self, expected, method="GET", path="/", headers=(), body=b"", host=True):
        lines = [f"{method} {path} HTTP/1.1"]
        if host:
            lines.append("Host: " + self.host)
        lines.extend(headers)
        raw = ("\r\n".join(lines) + "\r\n\r\n").encode("ascii")
        with socket.create_connection(self.server.server_address, timeout=8) as client:
            client.sendall(raw + body)
            client.shutdown(socket.SHUT_WR)
            with HTTPResponse(client) as response:
                response.begin()
                data = response.fp.read() if method == "HEAD" else response.read()
                self.assertEqual(response.status, expected, (method, path[:64], headers, data[:100]))
                self.assertEqual(response.headers["Connection"], "close")
                self.assertEqual(response.headers["Cache-Control"], "no-store")
                self.assertEqual(response.headers["X-Content-Type-Options"], "nosniff")
                self.assertIn("frame-ancestors 'none'", response.headers["Content-Security-Policy"])
                if method == "HEAD":
                    self.assertFalse(data)
                else:
                    self.assertEqual(len(data), int(response.headers["Content-Length"]))
                return response.headers, data

    def post(self, code, body, media="application/json", headers=()):
        return self.request(code, "POST", "/api/notes", [
            f"Content-Length: {len(body)}", "Content-Type: " + media, *headers], body)

    def test_host_origin_and_method(self):
        self.request(400, host=False)
        self.request(400, headers=["Host: localhost"])
        self.request(400, headers=["Host:"])
        self.request(400, "HEAD", headers=["Host: outside.invalid"], host=False)
        self.request(400, headers=["Host: localhost:1"], host=False)
        self.request(400, headers=["Host: outside.invalid"], host=False)
        self.request(200, headers=["Host: localhost", "Origin: http://localhost"], host=False)
        origin = "Origin: http://" + self.host
        self.request(200, headers=[origin])
        self.request(403, headers=[origin, origin])
        self.request(403, headers=["Origin: https://" + self.host])
        self.request(403, headers=["Origin: null"])
        self.request(403, headers=["Origin:"])
        head, _ = self.request(200, "HEAD")
        _, data = self.request(200)
        self.assertEqual(int(head["Content-Length"]), len(data))
        allow, _ = self.request(405, "DELETE", "/api/notes")
        self.assertEqual(allow["Allow"], "GET, HEAD, POST")

    def test_shutdown_idle_and_mid_request(self):
        for sig in (signal.SIGTERM, signal.SIGINT):
            with subprocess.Popen([self.program, "0", self.work / "unused.sqlite3"], cwd=self.app,
                                  stdout=subprocess.PIPE, start_new_session=True, text=True) as proc:
                try:
                    line = proc.stdout.readline()
                    port = int(line.rsplit(":", 1)[1].strip("/\n"))
                    if sig == signal.SIGINT:
                        with socket.create_connection(("127.0.0.1", port), timeout=2) as client:
                            client.sendall(b"GET / HTTP/1.1\r\n")
                            proc.send_signal(sig)
                            self.assertEqual(proc.wait(timeout=2), -sig)
                    else:
                        proc.send_signal(sig)
                        self.assertEqual(proc.wait(timeout=2), -sig)
                finally:
                    if proc.poll() is None:
                        proc.kill()
                        proc.wait()

    def test_background_worker_restores_shutdown_signals(self):
        # A shell can run a background job with SIGINT ignored. A service
        # launcher can also leave a signal blocked across exec.
        launch = """
import os, signal, sys
signal.signal(signal.SIGINT, signal.SIG_IGN)
signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM})
os.execv(sys.argv[1], sys.argv[1:])
"""
        for sig in (signal.SIGINT, signal.SIGTERM):
            args = [sys.executable, "-c", launch, self.program, "0", self.database]
            with self.subTest(signal=sig), subprocess.Popen(
                    args, cwd=self.app, stdout=subprocess.PIPE, start_new_session=True) as proc:
                try:
                    self.assertIn(b"Serving http://127.0.0.1:", proc.stdout.readline())
                    proc.send_signal(sig)
                    self.assertEqual(proc.wait(timeout=2), -sig)
                finally:
                    if proc.poll() is None:
                        proc.kill()

    def test_split_body_and_client_disconnect(self):
        with socket.create_connection(self.server.server_address, timeout=5) as client:
            body = b'{"title":"Vela"}'
            headers = f"Content-Type: application/json\r\nContent-Length: {len(body)}\r\n\r"
            for part in (b"POST /api/notes HTTP/1.1\r", b"\nHost: localhost\r\n",
                         headers.encode("ascii"), b"\n" + body[:10], body[10:]):
                client.sendall(part)
            with HTTPResponse(client) as response:
                response.begin()
                self.assertEqual(response.status, 201)
                self.assertEqual(json.loads(response.read()), {"title": "Vela"})
        with socket.create_connection(self.server.server_address, timeout=5) as client:
            client.sendall(b"GET / HTTP/1.1\r\nHost: localhost\r\n\r\n")
        self.request(200)

    def test_large_response_and_head(self):
        # Exceed the socket send buffer so the worker must resume mid-body.
        expected = b"0123456789abcdef" * (1 << 18)
        headers, _ = self.request(200, "HEAD", "/large")
        self.assertEqual(headers["Content-Length"], str(len(expected)))
        _, data = self.request(200, "GET", "/large")
        self.assertEqual(data, expected)
        self.request(200)

    def test_worker_reopens_replaced_database(self):
        self.request(200, path="/api/notes")
        for size in (65536, 4096):
            replacement = self.work / "next.sqlite3"
            title = f"Updated on {size}-byte pages"
            with closing(sqlite3.connect(replacement)) as db, db:
                db.execute(f"PRAGMA page_size={size}")
                db.execute("CREATE TABLE notes(id INTEGER PRIMARY KEY, title TEXT)")
                db.execute("INSERT INTO notes VALUES(1, ?)", (title,))
            replacement.replace(self.database)
            _, body = self.request(200, path="/api/notes")
            self.assertEqual(json.loads(body), [{"id": 1, "title": title}])

    def test_framing(self):
        for method in ("POST", "PUT", "PATCH"):
            self.request(411, method)
        for headers in [
            ["Transfer-Encoding: chunked"], ["Content-Length: 1", "Transfer-Encoding: chunked"],
            ["Content-Length: 0", "Content-Length: 0"], ["Content-Length: -1"],
            ["Content-Length: +1"], ["Content-Length: xyz"], ["Upgrade: websocket"],
        ]:
            self.request(400, "POST", headers=headers)
        self.request(400, headers=["Content-Length: 1"], body=b"x")
        self.request(400, "POST", headers=["Content-Length: 5", "Content-Type: application/json"], body=b"{}")
        self.request(413, "POST", headers=["Content-Length: 16385"])
        self.request(431, headers=["X-Long: " + "x" * 10000])
        self.request(415, "POST", headers=["Content-Length: 2"], body=b"{}")
        self.post(415, b"{}", "text/plain")
        self.post(415, b"{}", "application/json; charset=latin-1")
        self.post(415, b"{}", headers=["Content-Type: application/json"])
        self.post(415, b"{}", headers=["Content-Encoding: gzip"])
        self.post(422, b"{}" + b" " * 16382)
        self.request(200)

    def test_path(self):
        self.request(200, path="/notes/%31?note=ignored")
        self.request(404, path="/noteX/1")
        self.request(404, path="/notes/")
        self.request(414, path="/" + "a" * 2048)
        for target in ["/%", "/%XZ", "/%00", "/%7F", "/%C0%AF", "/bad%2fpath",
                       "/bad%5Cpath", "/a/..", "/a/%2E/", "/bad#fragment"]:
            self.request(400, path=target)

    def test_json_duplicate_names_utf8_and_types(self):
        for raw in [b"{}", b'{"title":null}', b'{"title":false}', b'{"title":123}']:
            self.post(422, raw)
        for raw in [
            b"[1]", b"null", b"{", b'{"a":1,"a":2}', br'{"a":1,"\u0061":2}',
            br'{"rows":[{"a":1,"\u0061":2}]}', b'{"v":1e9999}', b'{"x":NaN}',
            br'{"title":"\ud800"}', b'{"title":"\xff"}', b'{"title":"a\0b"}', b"{} {}",
        ]:
            self.post(400, raw)
        data = {"title": "Café 🌊", "values": [{"a": 1.5}, {"a": 2}]}
        _, reply = self.post(201, json.dumps(data).encode(), 'application/json; charset="UTF-8"')
        self.assertEqual(json.loads(reply), {"title": data["title"]})

    def test_form_decoding_and_response_checks(self):
        form = "application/x-www-form-urlencoded"
        for raw in [b"title=%", b"key", b"title=a&title=b", b"title=%FF", b"title=a&",
                    b"t%69tle=first&title=second", b"&".join(f"a{i}=0".encode() for i in range(101))]:
            self.post(400, raw, form)
        _, data = self.post(201, b"title=S%C3%A3o+%22Miguel%22+%2B+Pico", form)
        self.assertEqual(json.loads(data), {"title": 'São "Miguel" + Pico'})
        for path in ["/bad-status", "/bad-data", "/bad-redirect", "/bad-header"]:
            headers, _ = self.request(500, path=path)
            self.assertNotIn("Location", headers)
            self.assertNotIn("Allow", headers)
        self.request(200)


if __name__ == "__main__":
    unittest.main(verbosity=2)
