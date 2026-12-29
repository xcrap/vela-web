"""Crash, deadline and recovery checks against a real compiled portable server."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing, contextmanager
import errno
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
from pathlib import Path
import selectors
import socket
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import threading
import unittest

ROOT = Path(__file__).resolve().parents[3]
CLI = ROOT / "vela"

# The held request can't complete until the test has observed the other
# request's failure. A FIFO with no writer also simulates a stuck provider.
HANDLER = '''
    if request.path == "/hold0" || request.path == "/hold1" ||
       request.path == "/hold2" || request.path == "/hold3" {
        gate = readFile(request.database + ".gates" + request.path)
        if !gate.ok { fail(gate.error) }
        return web.html(200, gate.value)
    }
    if request.path == "/hold" {
        gate = readFile(request.database + ".gate")
        if !gate.ok { fail(gate.error) }
        return web.html(200, gate.value)
    }
    if request.path == "/sessions" {
        for i in 0..32 {
            session = http.session()
            if !session.ok { return web.error(500, "session scope") }
        }
        return web.html(200, "ok")
    }
    if request.path == "/pair" {
        origin = readFile(request.database + ".origin")
        if !origin.ok { fail(origin.error) }
        a = http.request("GET", origin.value + "/one")
        b = http.request("GET", origin.value + "/two")
        a.options = http.options(1000, 3000, 0, 0, 0)
        b.options = a.options
        // Rejecting the second request must cancel the first. Repeat past
        // the client's 32-job limit before the real pair.
        for i in 0..33 {
            broken = parallel.fetch(a, http.request("GET", ""))
            if broken.ok { return web.error(500, "Invalid provider accepted") }
        }
        pair = parallel.fetch(a, b)
        if !pair.ok { return web.error(502, "Provider failed") }
        first = http.response(pair.first)
        second = http.response(pair.second)
        return web.html(200, first.body + second.body)
    }
    if request.path == "/large" {
        page = readFile(request.database + ".page")
        if !page.ok { fail(page.error) }
        return web.html(200, page.value)
    }
    if request.path == "/trap" {
        path = request.path
        return web.html(200, text(path[path.len]))
    }
    if request.path == "/commit" || request.path == "/stall" {
        saved = model.create(request.database, request.path)
        if !saved.ok { fail(saved.error) }
        if request.path == "/commit" { fail("private details after commit") }
        wait = readFile(request.database + ".stall")
        return web.html(200, wait.value)
    }
'''


class Isolation(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        scratch = ROOT / ".build"
        scratch.mkdir(exist_ok=True)
        temp = tempfile.TemporaryDirectory(dir=scratch)
        cls.addClassCleanup(temp.cleanup)
        cls.directory = Path(temp.name)
        cls.app = cls.directory / "fixture"
        cls.server = cls.directory / "server"
        for command in ("new", "migrate"):
            flags = ["--concurrent"] if command == "new" else []
            subprocess.run([CLI, "web", "--portable", command, cls.app, *flags], check=True)
        cls.database = cls.app / "storage/app.sqlite3"
        cls.gate = Path(f"{cls.database}.gate")
        os.mkfifo(cls.gate)
        cls.gates = Path(f"{cls.database}.gates")
        cls.gates.mkdir()
        for i in range(4):
            os.mkfifo(cls.gates / f"hold{i}")
        os.mkfifo(f"{cls.database}.stall")
        source = cls.app / "main.vel"
        declaration = "fn dispatch(request: web.Request) -> web.Response {"
        source.write_text("import model\nimport http\nimport parallel\n" +
                          source.read_text().replace(declaration, declaration + HANDLER))
        subprocess.run([CLI, "web", "build", cls.app, "--concurrent", "-o", cls.server],
                       check=True, timeout=360)

    @contextmanager
    def serving(self, workers=2, deadline=5000, expect_exit=False):
        with subprocess.Popen([self.server, "0", self.database, str(workers), str(deadline)],
                              stdout=subprocess.PIPE, text=True, start_new_session=True) as proc:
            try:
                with selectors.DefaultSelector() as selector:
                    selector.register(proc.stdout, selectors.EVENT_READ)
                    self.assertTrue(selector.select(timeout=10))
                line = proc.stdout.readline()
                self.assertIn("Serving http://127.0.0.1:", line)
                self.port = int(line.rsplit(":", 1)[1].strip().rstrip("/"))
                yield proc
                if not expect_exit:
                    self.assertIsNone(proc.poll())
            finally:
                proc.terminate()
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    raise

    def request(self, path):
        with closing(HTTPConnection("127.0.0.1", self.port, timeout=8)) as client:
            client.request("GET", path)
            response = client.getresponse()
            body = response.read()
            self.assertEqual(response.getheader("X-Content-Type-Options"), "nosniff")
            self.assertNotIn(b"private details", body)
            return response.status, body

    def writes(self, path):
        with closing(sqlite3.connect(self.database)) as db:
            return db.execute("SELECT COUNT(*) FROM notes WHERE title=?", (path,)).fetchone()[0]

    def hold_open(self, path=None):
        for _ in range(300):
            try:
                return os.open(path or self.gate, os.O_WRONLY | os.O_NONBLOCK)
            except OSError as error:
                if error.errno != errno.ENXIO:
                    raise
                time.sleep(.01)
        self.fail("First Vela handler did not reach its gate")

    def processes(self):
        if sys.platform == "linux":
            # BusyBox ps lacks the Darwin flags and can truncate the command.
            executable = self.server.resolve()
            for proc in Path("/proc").glob("[0-9]*"):
                try:
                    if (proc / "exe").readlink() != executable:
                        continue
                    status = (proc / "status").read_bytes().splitlines()
                    parent = next(int(line.split()[1]) for line in status if line.startswith(b"PPid:"))
                    cmd = (proc / "cmdline").read_bytes().rstrip(b"\0").replace(b"\0", b" ")
                except (FileNotFoundError, ProcessLookupError, PermissionError):
                    continue  # Other processes may exit while the directory is scanned.
                yield int(proc.name), parent, cmd
            return
        rows = subprocess.check_output(["ps", "-axww", "-o", "pid=", "-o", "ppid=", "-o", "command="])
        for row in rows.splitlines():
            fields = row.split(None, 2)
            if len(fields) == 3:
                yield int(fields[0]), int(fields[1]), fields[2]

    def worker_pids(self):
        target = b" --vela-handler " + os.fsencode(self.database)
        return {pid for pid, _, cmd in self.processes() if cmd.endswith(target)}

    def test_reuses_application_pid_and_replaces_it_after_a_trap(self):
        with self.serving(workers=1), ThreadPoolExecutor(1) as clients:
            initial = self.worker_pids()
            self.assertEqual(len(initial), 1)
            for cycle in range(2):
                call = clients.submit(self.request, "/hold")
                with os.fdopen(self.hold_open(), "wb") as gate:
                    active = self.worker_pids()
                    if cycle == 0:
                        self.assertEqual(active, initial)
                    else:
                        self.assertEqual(len(active), 1)
                        self.assertTrue(active.isdisjoint(initial))
                    gate.write(b"ok")
                self.assertEqual(call.result(), (200, b"ok"))
                self.assertEqual(self.request("/api/notes")[0], 200)
                self.assertEqual(self.worker_pids(), active)
                if cycle == 0:
                    self.assertEqual(self.request("/trap")[0], 500)

    def test_submission_deadline_and_single_delivery_under_backpressure(self):
        # Link just the channel and clock functions, without the Vela runtime.
        target = self.directory / "submission"
        flags = (["-Wl,-dead_strip"] if sys.platform == "darwin" else
                 ["-ffunction-sections", "-fdata-sections", "-Wl,--gc-sections"])
        subprocess.run(["cc", "-O2", "test_submission.c", "channel.c", "../native/server.c",
                        *flags, "-o", target], cwd=Path(__file__).parent, check=True)
        subprocess.run([target], check=True, timeout=10)

    def test_full_wave_waits_for_the_broker(self):
        # Stop just the broker so all 32 submissions need space at once.
        # Neither the listener nor the application workers are stopped.
        with self.serving(workers=32, deadline=6000) as server, ThreadPoolExecutor(32) as clients:
            initial = self.worker_pids()
            self.assertEqual(len(initial), 32)
            target = os.fsencode(f" --vela-broker {self.database} 32")
            [broker] = [pid for pid, parent, cmd in self.processes()
                        if parent == server.pid and cmd.endswith(target)]
            os.kill(broker, signal.SIGSTOP)
            try:
                calls = [clients.submit(self.request, "/sessions") for _ in range(32)]
                until = time.monotonic() + 3
                while time.monotonic() < until:
                    if any(call.done() for call in calls):
                        break
                    if sum(parent == server.pid and pid != broker for pid, parent, _ in self.processes()) == 32:
                        break
                    time.sleep(.01)
                else:
                    self.fail("32 callbacks did not reach the paused broker")
            finally:
                os.kill(broker, signal.SIGCONT)
            self.assertEqual([call.result() for call in calls], [(200, b"ok")] * 32)
            self.assertEqual(initial, self.worker_pids())

    def test_four_prewarmed_workers_route_overlapping_replies(self):
        with self.serving(workers=4), ThreadPoolExecutor(4) as clients:
            initial = self.worker_pids()
            self.assertEqual(len(initial), 4)
            for cycle in range(2):
                calls = [clients.submit(self.request, f"/hold{i}") for i in range(4)]
                with ExitStack() as stack:
                    gates = [stack.enter_context(os.fdopen(self.hold_open(self.gates / f"hold{i}"), "wb"))
                             for i in range(4)]
                    self.assertEqual(self.worker_pids(), initial)
                    for i in reversed(range(4)):
                        body = f"reply {cycle}/{i}".encode()
                        gates[i].write(body)
                        gates[i].close()
                        self.assertEqual(calls[i].result(), (200, body))
                self.assertEqual(self.worker_pids(), initial)
        self.assertEqual(self.worker_pids(), set())

    def test_lost_callback_releases_blocked_worker(self):
        with self.serving(workers=1, deadline=10000) as server, ThreadPoolExecutor(1) as clients:
            initial = self.worker_pids()
            call = clients.submit(self.request, "/hold")
            with os.fdopen(self.hold_open(), "wb", buffering=0) as gate:
                target = os.fsencode(f"{self.server} 0 {self.database} 1 10000")
                callbacks = [pid for pid, parent, cmd in self.processes()
                             if parent == server.pid and cmd == target]
                self.assertEqual(len(callbacks), 1)
                os.kill(callbacks[0], signal.SIGKILL)
                with self.assertRaises((ConnectionError, OSError)):
                    call.result(timeout=3)
                for _ in range(300):
                    try:
                        os.write(gate.fileno(), b"x")
                    except BrokenPipeError:
                        break
                    time.sleep(.01)
                else:
                    self.fail("Abandoned application worker still blocked after callback loss")
                self.assertEqual(self.request("/api/notes")[0], 200)
                replacement = self.worker_pids()
                self.assertEqual(len(replacement), 1)
                self.assertTrue(replacement.isdisjoint(initial))

    def test_abort_after_write_preserves_inflight_request(self):
        with self.serving(), ThreadPoolExecutor(1) as clients:
            other = clients.submit(self.request, "/hold")
            with os.fdopen(self.hold_open(), "wb") as gate:
                before = self.writes("/commit")
                self.assertEqual(self.request("/commit")[0], 500)
                self.assertEqual(self.request("/api/notes")[0], 200)
                self.assertEqual(self.writes("/commit"), before + 1)
                gate.write(b"still running")
            self.assertEqual(other.result(), (200, b"still running"))

    def test_crashes_replace_the_only_worker(self):
        with self.serving(workers=1):
            for _ in range(5):
                self.assertEqual(self.request("/trap")[0], 500)
                self.assertEqual(self.request("/api/notes")[0], 200)

    def test_launcher_pipe_releases_listener(self):
        reader, writer = os.pipe()
        with os.fdopen(reader, "rb"), os.fdopen(writer, "wb") as launcher:
            args = [self.server, "0", self.database, "1", "5000", str(reader)]
            with subprocess.Popen(args, pass_fds=(reader,), stdout=subprocess.PIPE, text=True) as server:
                try:
                    with selectors.DefaultSelector() as selector:
                        selector.register(server.stdout, selectors.EVENT_READ)
                        self.assertTrue(selector.select(timeout=10))
                    self.assertIn("Serving http://127.0.0.1:", server.stdout.readline())
                    launcher.close()
                    self.assertEqual(server.wait(timeout=3), 1)
                finally:
                    if server.poll() is None:
                        server.kill()

    def test_supervisor_death_interrupts_a_blocked_handler(self):
        with self.serving(workers=1, expect_exit=True) as server, ThreadPoolExecutor(1) as clients:
            other = clients.submit(self.request, "/hold")
            with os.fdopen(self.hold_open(), "wb", buffering=0) as gate:
                server.kill()
                server.wait(timeout=3)
                with self.assertRaises((ConnectionError, OSError)):
                    other.result(timeout=3)
                # A reader surviving its parent would keep the FIFO open.
                for _ in range(300):
                    try:
                        os.write(gate.fileno(), b"x")
                    except BrokenPipeError:
                        break
                    time.sleep(.01)
                else:
                    self.fail("Blocked application process survived the HTTP supervisor")

    def test_large_multiline_reply_and_worker_reuse(self):
        page = "São Miguel\nPorto Pim\r\n".encode() * 65536
        Path(f"{self.database}.page").write_bytes(page)
        with self.serving(workers=1):
            self.assertEqual(self.request("/large"), (200, page))
            self.assertEqual(self.request("/api/notes")[0], 200)

    def test_http2_sibling_stream_survives_crash(self):
        # Use a single HTTP/2 socket so an HTTP client cannot serialize
        # the two streams or retry either operation on another connection.
        def frame(kind, flags, stream, payload=b""):
            return (len(payload).to_bytes(3, "big") + bytes((kind, flags))
                    + stream.to_bytes(4, "big") + payload)

        def request(stream, path):
            # HPACK indexed GET and http, literal :authority and :path.
            block = b"\x82\x86\x01\x09localhost\x04" + bytes([len(path)]) + path
            return frame(1, 5, stream, block)  # HEADERS, END_HEADERS | END_STREAM

        def response(stream, status):
            body = bytearray()
            received = None
            while True:
                head = reader.read(9)
                self.assertEqual(len(head), 9)
                size = int.from_bytes(head[:3], "big")
                data = reader.read(size)
                self.assertEqual(len(data), size)
                kind, flags = head[3:5]
                if kind == 4 and not flags:
                    sock.sendall(frame(4, 1, 0))  # SETTINGS ACK
                self.assertNotIn(kind, (3, 7), data)  # RST_STREAM, GOAWAY
                if kind not in (0, 1):
                    continue
                self.assertEqual(int.from_bytes(head[5:], "big"), stream)
                if kind == 1:
                    # The server indexes :status in the HPACK static table.
                    received = {0x88: 200, 0x8e: 500}.get(data[0])
                else:
                    body.extend(data)
                if flags & 1:
                    self.assertEqual(received, status)
                    return bytes(body)

        with self.serving(), socket.create_connection(("127.0.0.1", self.port), timeout=5) as sock:
            with sock.makefile("rb") as reader:
                sock.sendall(b"PRI * HTTP/2.0\r\n\r\nSM\r\n\r\n" + frame(4, 0, 0) + request(1, b"/hold"))
                with os.fdopen(self.hold_open(), "wb") as gate:
                    sock.sendall(request(3, b"/commit"))
                    self.assertIn(b"Handler failed", response(3, 500))
                    gate.write(b"survived")
                self.assertEqual(response(1, 200), b"survived")

    def test_parallel_upstreams_and_request_scope(self):
        both = threading.Barrier(2, timeout=2)

        class Upstream(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_GET(self):
                try:
                    both.wait()
                except threading.BrokenBarrierError:
                    self.send_error(503)
                    return
                self.send_response(200)
                self.end_headers()
                self.wfile.write(self.path.encode())

        with ThreadingHTTPServer(("127.0.0.1", 0), Upstream) as provider, self.serving(workers=1):
            Path(f"{self.database}.origin").write_text(f"http://127.0.0.1:{provider.server_port}")
            listener = threading.Thread(target=provider.serve_forever)
            listener.start()
            try:
                self.assertEqual(self.request("/pair"), (200, b"/one/two"))
                # The handler leaks all 32 sessions. They must be collected
                # at the end of the invocation, even inside a reused process.
                for _ in range(3):
                    self.assertEqual(self.request("/sessions"), (200, b"ok"))
            finally:
                provider.shutdown()
                listener.join()

    def test_shutdown_drains_active_handler(self):
        for sig in (signal.SIGTERM, signal.SIGINT):
            with self.subTest(sig=sig), self.serving(workers=1, expect_exit=True) as server, \
                    ThreadPoolExecutor(1) as clients:
                other = clients.submit(self.request, "/hold")
                with os.fdopen(self.hold_open(), "wb") as gate:
                    os.killpg(server.pid, sig)
                    gate.write(b"drained")
                self.assertEqual(other.result(), (200, b"drained"))
                self.assertEqual(server.wait(timeout=5), 0)

    def test_timeout_does_not_repeat_write(self):
        with self.serving(workers=1, deadline=500):
            before = self.writes("/stall")
            self.assertEqual(self.request("/stall")[0], 504)
            self.assertEqual(self.request("/api/notes")[0], 200)
            self.assertEqual(self.writes("/stall"), before + 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
