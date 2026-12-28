"""Public CLI checks for the shared native listener and independent handlers."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from http.client import HTTPConnection, HTTPResponse, RemoteDisconnected
import json
import os
from pathlib import Path
import selectors
import socket
import subprocess
import sys
import tempfile
import unittest

WEB = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(WEB))
import worker

CLI = WEB.parents[1] / "vela"


@contextmanager
def serve(app, workers=2, deadline=5000):
    command = [CLI, "web", "serve", app, "--native", "--workers", str(workers), "--port", "0",
               "--handler-timeout-ms", str(deadline)]
    with subprocess.Popen(command, stdout=subprocess.PIPE, text=True) as server:
        try:
            with selectors.DefaultSelector() as selector:
                selector.register(server.stdout, selectors.EVENT_READ)
                if not selector.select(timeout=30):
                    raise AssertionError("CLI did not signal readiness")
            line = server.stdout.readline().strip()
            if not line.startswith("Serving http://127.0.0.1:"):
                raise AssertionError(f"Unexpected readiness message {line!r}")
            address = ("127.0.0.1", int(line.rsplit(":", 1)[1].rstrip("/")))
            yield address
        finally:
            server.terminate()
            try:
                server.wait(timeout=5)
            except subprocess.TimeoutExpired:
                server.kill()
                raise
        if not server.returncode:
            raise AssertionError("Unexpected normal exit before SIGTERM")


def call(address, title=None, path="/api/notes"):
    conn = HTTPConnection(*address, timeout=3)
    try:
        if title:
            conn.request("POST", path, json.dumps({"title": title}), {"Content-Type": "application/json"})
        else:
            conn.request("GET", path)
        response = conn.getresponse()
        return response.status, json.loads(response.read())
    finally:
        conn.close()


class NativePool(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.app = Path(scratch.name) / "notes"
        for command in ("new", "migrate"):
            subprocess.run([CLI, "web", "--portable", command, self.app], check=True, stdout=subprocess.PIPE)

    def test_worker_limit(self):
        for command in ("serve", "test"):
            for flags in (["--workers", "2"], ["--native", "--workers", "0"],
                          ["--native", "--workers", "17"]):
                with self.subTest(command=command, flags=flags):
                    run = subprocess.run([CLI, "web", command, self.app, *flags], timeout=10,
                                         capture_output=True, text=True)
                    self.assertEqual(run.returncode, 2)
                    self.assertIn("--workers", run.stderr)

    def test_control_socket_eof(self):
        program = self.app.parent / "server"
        worker.build(self.app, program)
        db = self.app / "storage" / "app.sqlite3"
        with self.assertRaisesRegex(ValueError, "exited unexpectedly"):
            with worker.running(self.app, program, db, workers=2) as server:
                # The OS closes these sockets if the supervisor dies. Even a
                # worker blocked in accept must then release its listener.
                for control in server.children:
                    control.close()
                for proc in server.processes:
                    self.assertEqual(proc.wait(timeout=3), 1)
        for fd in ("fd:0:1", "fd:9999999999999999:4", "fd:3:3", "fd:3:4x"):
            with self.subTest(fd=fd):
                bad = subprocess.run([program, fd, db], capture_output=True, timeout=3)
                self.assertEqual(bad.returncode, 1)
                self.assertIn(b"Invalid inherited HTTP listener", bad.stderr)

    def test_slow_client_and_replacement(self):
        source = self.app / "main.vel"
        declaration = "fn dispatch(request: web.Request) -> web.Response {"
        source.write_text(source.read_text().replace(declaration, declaration + '''
    if request.path == "/stop" { fail("intentional test exit") }
'''))
        with serve(self.app) as address:
            # One request remains incomplete while a second worker exits.
            # A replacement must answer before the first client's deadline.
            with socket.create_connection(address, timeout=3) as first:
                first.sendall(b"GET /api/notes HTTP/1.1\r\n")
                with self.assertRaises((RemoteDisconnected, ConnectionResetError)):
                    call(address, path="/stop")
                self.assertEqual(call(address)[0], 200)
                first.sendall(b"Host: localhost\r\n\r\n")
                with HTTPResponse(first) as response:
                    response.begin()
                    self.assertEqual(response.status, 200)
                    self.assertIn(b"Pico", response.read())

    def test_only_worker_replaced_after_crashes_and_timeout(self):
        source = self.app / "main.vel"
        os.mkfifo(self.app / "storage" / "app.sqlite3.wait")
        declaration = "fn dispatch(request: web.Request) -> web.Response {"
        source.write_text("import model\n" + source.read_text().replace(declaration, declaration + '''
    if request.path == "/stop" { fail("intentional test exit") }
    if request.path == "/timeout" {
        write = model.create(request.database, "once")
        if !write.ok { fail(write.error) }
        wait = readFile(request.database + ".wait")
        return web.html(200, wait.value)
    }
'''))
        with serve(self.app, workers=1, deadline=500) as address:
            for path in ["/stop"] * 4 + ["/timeout"]:
                with self.assertRaises((RemoteDisconnected, ConnectionResetError)):
                    call(address, path=path)
                status, notes = call(address)
                self.assertEqual(status, 200)
            self.assertEqual(sum(row["title"] == "once" for row in notes), 1)

    def test_concurrent_writes_and_shutdown(self):
        with serve(self.app) as address:
            titles = [f"Concurrent note {i}" for i in range(10)]
            with ThreadPoolExecutor(max_workers=4) as clients:
                results = list(clients.map(lambda title: call(address, title), titles))
            self.assertEqual(results, [(201, {"title": title}) for title in titles])
            status, received = call(address)
            self.assertEqual(status, 200)
            self.assertTrue(set(titles).issubset({row["title"] for row in received}))
            for _ in range(2):
                stalled = socket.create_connection(address, timeout=2)
                self.addCleanup(stalled.close)
                stalled.sendall(b"GET / HTTP/1.1\r\n")
        with self.assertRaises(ConnectionRefusedError):
            socket.create_connection(address, timeout=1).close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
