"""One application worker plus isolated, cancellable response handlers."""

from concurrent.futures import ThreadPoolExecutor
from http.cookies import SimpleCookie
import json
import os
from pathlib import Path
import shutil
import signal
import socket
import sqlite3
import struct
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

from build import NATIVE, SCRATCH, compile_app
from checks import request
from cli import scaffold
from migrations import migrate
from transport import local_server


ROUTES = r'''
    if request.path == "/ticket" {
        t = tasks.ticket()
        if !t.ok { return web.error(503, "No tickets") }
        return web.data(201, json.quote(t.value))
    }
    ticket = json.getString(request.body, "ticket")
    key = ""
    if ticket.ok { key = ticket.value }
    if request.path == "/cancel" {
        cancelled = tasks.cancel(key)
        if !cancelled.ok { return web.error(422, "Invalid ticket") }
        return web.data(200, cancelled.value)
    }
    if request.path == "/wait" { return tasks.respond("wait", request.body, key, 7000) }
    if request.path == "/timeout" { return tasks.respond("wait", request.body, "", 200) }
    if request.path == "/preview" { return tasks.respond("preview", request.body, key, 3000) }
    if request.path == "/custom" { return tasks.respond("custom", request.body, key, 3000) }
    if request.path == "/missing" { return tasks.respond("unknown", "{}", "", 3000) }
    if request.path == "/invalid" { return tasks.respond("custom", "{", "", 3000) }
'''

CUSTOM = r'''
    if name == "wait" {
        gate = json.getString(input, "gate")?
        if gate == "reset" {
            orm.begin(database)?
            orm.insert(database, "notes", "{\"title\":\"unfinished\"}")?
        } else if gate != "left" && gate != "right" { return failure("invalid gate") }
        writeFile(gate + ".started", "1")?
        readFile(gate)?
        return success(web.data(202, "{\"done\":true}"))
    }
    if name == "custom" {
        op = json.getString(input, "op")?
        if op == "scan" || op == "scan-crash" || op == "scan-wait" {
            notes = orm.where(orm.table(database, "notes"), "title", "target")
            visited = ormAsync.lazyById(notes, 1, fn[op](path, row) {
                if op == "scan" { return success(false) }
                orm.begin(path)?
                target = orm.where(orm.table(path, "notes"), "id", json.get(row, "id")?)
                orm.update(target, "{\"title\":\"unfinished\"}")?
                if op == "scan-crash" { fail("private details") }
                writeFile("scan.started", "1")?
                readFile("scan")?
                orm.commit(path)?
                return success(true)
            }, 2500)?
            if db.pending() != 0 { return failure("Leaked a scan ticket") }
            return success(web.data(200, visited))
        }
        if op == "model" {
            notes = orm.table(database, "notes")
            id = json.getString(input, "id")?
            row = ormAsync.firstOrFail(orm.where(notes, "id", id), 2000)?
            count = ormAsync.count(notes, 2000)
            if !count.ok {
                db.cancel(row)?
                return failure(count.error)
            }
            pair = db.both(row, count.value)
            if db.pending() != 0 { return failure("Leaked a model ticket") }
            if !pair.ok {
                if pair.error == "Model not found" { return success(web.error(404, "Missing note")) }
                return failure(pair.error)
            }
            values = pair.value
            return success(web.data(200, "[" + values.left + "," + values.right + "]"))
        }
        if op == "model-crash" {
            db.await(ormAsync.insert(database, "notes", "{\"title\":\"saved once\"}", 2000)?)?
            fail("private details")
        }
        if op == "empty" { return success(web.noContent()) }
        if op == "nested" {
            blocked = tasks.run(tasks.process("echo", "nested"), 1000)
            if blocked.ok { return failure("escaped cancellation") }
            return success(web.noContent())
        }
        if op == "redirect" { return success(web.redirect("/ready")) }
        if op == "bad" { return success(web.redirect("//host")) }
        if op == "socket" { return success(web.socket("private")) }
        if op == "crash" {
            sqlite.exec(database, "INSERT INTO notes(title) VALUES ('once')")?
            fail("private details")
        }
        if op == "print" { print("private details") }
        return success(web.data(201, json.quote(web.header("Authorization"))))
    }
'''


class LaunchGuard(unittest.TestCase):
    def test_expiry_and_cancellation_during_pipe_setup(self):
        # A synthetic clock advances when the first pipe opens. A real spawn
        # would race the test, so count attempts and fail them synchronously.
        SCRATCH.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=SCRATCH) as tmp:
            app = Path(tmp)
            native = app / "native"
            shutil.copytree(NATIVE, native)
            source = native / "process.m"
            source.write_text(r'''
#import "transport.h"
#include "web_spawn.h"
#include <time.h>
static int ready, attempts;
#define pipe(p) (ready++, pipe(p))
#define clock_gettime_nsec_np(id) (ready ? 2ULL : 1ULL)
#define posix_spawn(...) (++attempts ? EAGAIN : posix_spawn(__VA_ARGS__))
''' + source.read_text() + r'''
uint64_t vx_ext_probeLaunch(uint64_t timeout) {
    ready = attempts = 0;
    NSDictionary *task = @{@"kind":@"handler", @"name":@"probe"};
    NSDictionary *result = VWRunDeferredTask(task, @"db", timeout ? 2 : 3, ^BOOL{
        return !timeout && ready;
    });
    return ready && !attempts && (timeout ? [result[@"timeout"] boolValue] : result == nil);
}
''')
            (app / "main.vel").write_text('''extern fn probeLaunch(timeout: u64) -> u64
fn main() {
    print(text(probeLaunch(1)))
    print(text(probeLaunch(0)))
}
''')
            with patch("build.NATIVE", native):
                compile_app(app, app / "probe")
            output = subprocess.check_output([app / "probe"], cwd=app, text=True, timeout=5)
            self.assertEqual(output.splitlines(), ["1", "1"])


class AsyncHandlers(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        SCRATCH.mkdir(exist_ok=True)
        temp = tempfile.TemporaryDirectory(dir=SCRATCH)
        cls.addClassCleanup(temp.cleanup)
        cls.app = Path(temp.name) / "app"
        scaffold(cls.app, quiet=True)
        (cls.app / "config/processes.json").write_text(json.dumps({"echo": ["/bin/cat"]}))
        main = cls.app / "main.vel"
        marker = "    r = router.start(request)"
        main.write_text("import tasks\n" + main.read_text().replace(marker, marker + ROUTES, 1))
        handlers = cls.app / "handlers.vel"
        source = handlers.read_text()
        marker = '    if name == "preview"'
        imports = "import sqlite\nimport tasks\nimport orm\nimport db\nimport ormAsync\n"
        handlers.write_text(imports + source.replace(marker, CUSTOM + marker, 1))
        cls.program = cls.app / "server"
        compile_app(cls.app, cls.program)

    def setUp(self):
        self.db = self.app / "storage" / (self._testMethodName + ".sqlite3")
        migrate(self.app, self.db)
        env = {k: v for k, v in os.environ.items() if not k.startswith("VELA_")}
        env["VELA_WORKERS"] = "1"
        with patch.dict(os.environ, env, clear=True):
            server = local_server(self.app, self.program, self.db)
            self.host = server.__enter__()
            self.addCleanup(server.__exit__, None, None, None)

    def post(self, path, status=200, **payload):
        response, data = request(self.host, SimpleCookie(), "POST", path, payload, {"Authorization": "Bearer synthetic"})
        self.assertEqual(response.status, status, data[:140])
        self.assertNotIn("private details", data)
        return response, data

    def ticket(self):
        return json.loads(self.post("/ticket", 201)[1])

    def test_handler_model_futures_and_committed_write_after_fatal_exit(self):
        self.post("/custom", 500, op="model-crash")
        missing = self.post("/custom", 404, op="model", id="999")[1]
        self.assertEqual(json.loads(missing), {"error": "Missing note"})
        db = sqlite3.connect(self.db)
        self.addCleanup(db.close)
        saved = db.execute("SELECT id FROM notes WHERE title='saved once'").fetchall()
        self.assertEqual(len(saved), 1)
        note, count = json.loads(self.post("/custom", op="model", id=str(saved[0][0]))[1])
        self.assertEqual((note["id"], note["title"]), (saved[0][0], "saved once"))
        self.assertEqual(count, db.execute("SELECT COUNT(*) FROM notes").fetchone()[0])

    def test_scan_visitor_cancellation_and_fatal_exit_release_transaction(self):
        db = sqlite3.connect(self.db, isolation_level=None, timeout=0)
        self.addCleanup(db.close)
        db.execute("INSERT INTO notes(title) VALUES ('target'),('target')")
        gate, started = self.app / "scan", self.app / "scan.started"
        os.mkfifo(gate)
        self.addCleanup(gate.unlink)
        self.addCleanup(started.unlink, missing_ok=True)
        ticket = self.ticket()
        with ThreadPoolExecutor(1) as pool:
            waiting = pool.submit(self.post, "/custom", 409, op="scan-wait", ticket=ticket)
            deadline = time.monotonic() + 2
            while not started.exists() and not waiting.done() and time.monotonic() < deadline:
                time.sleep(.01)
            self.assertTrue(started.exists())
            with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                db.execute("BEGIN IMMEDIATE")
            self.assertEqual(self.post("/cancel", ticket=ticket)[1], "true")
            waiting.result(timeout=3)
        db.execute("PRAGMA busy_timeout=2000")

        def verify_recovery():
            db.execute("BEGIN IMMEDIATE")
            self.assertEqual(db.execute("SELECT COUNT(*) FROM notes WHERE title='target'").fetchone()[0], 2)
            db.rollback()
            self.assertEqual(json.loads(self.post("/custom", op="scan")[1]), 1)

        verify_recovery()
        self.post("/custom", 500, op="scan-crash")
        verify_recovery()

    def test_typed_responses(self):
        response, output = self.post("/preview", title="Pico & <script>")
        self.assertEqual(output, "<h1>Pico &amp; &lt;script&gt;</h1>")
        self.assertTrue(response.getheader("Content-Type").startswith("text/html"))
        self.assertEqual(response.getheader("Referrer-Policy"), "same-origin")
        self.assertEqual(self.post("/custom", 201, op="headers")[1], '""')
        self.assertEqual(self.post("/custom", 204, op="empty")[1], "")
        self.post("/custom", 204, op="nested")
        self.assertEqual(self.post("/custom", 303, op="redirect")[0].getheader("Location"), "/ready")
        for op in ("bad", "socket", "print"):
            self.post("/custom", 500, op=op)
        self.post("/missing", 500)
        self.post("/invalid", 500)

    def test_cancellation_is_scoped(self):
        left, right = self.ticket(), self.ticket()
        self.assertNotEqual(left, right)
        with ThreadPoolExecutor(2) as pool:
            def blocked(gate, ticket, status):
                path = self.app / gate
                os.mkfifo(path)
                self.addCleanup(path.unlink)
                task = pool.submit(self.post, "/wait", status, gate=gate, ticket=ticket)
                started = self.app / (gate + ".started")
                end = time.monotonic() + 5
                while not started.exists() and not task.done() and time.monotonic() < end:
                    time.sleep(.02)
                self.assertTrue(started.exists())
                self.addCleanup(started.unlink)
                return task
            first = blocked("left", left, 409)
            other = blocked("right", right, 202)
            self.post("/custom", 409, op="empty", ticket=left)
            self.assertEqual(self.post("/cancel", ticket=left)[1], "true")
            first.result(timeout=3)
            self.assertFalse(other.done())
            self.assertEqual(self.post("/cancel", ticket=left)[1], "false")
            self.post("/custom", 409, op="empty", ticket=left)
            with self.assertRaises(OSError):
                os.close(os.open(self.app / "left", os.O_WRONLY | os.O_NONBLOCK))
            os.close(os.open(self.app / "right", os.O_WRONLY | os.O_NONBLOCK))
            self.assertEqual(json.loads(other.result(timeout=3)[1]), {"done": True})
        self.assertEqual(self.post("/cancel", ticket=right)[1], "false")
        self.post("/custom", 409, op="empty", ticket=right)

    def test_cancel_before_start_and_reject_unissued_ticket(self):
        key = self.ticket()
        self.assertEqual(self.post("/cancel", ticket=key)[1], "true")
        self.post("/custom", 409, op="empty", ticket=key)
        self.post("/custom", 409, op="empty", ticket="5e5192f7-fc26-47fa-8f00-bc9314379a57")
        self.post("/cancel", 422, ticket="")

    def test_half_closed_request_can_still_get_a_response(self):
        body = json.dumps({"op": "headers"})
        with socket.create_connection(self.host, timeout=5) as conn, conn.makefile("rb") as stream:
            conn.sendall((f"POST /custom HTTP/1.1\r\nHost: 127.0.0.1:{self.host[1]}\r\n"
                          f"Content-Type: application/json\r\nContent-Length: {len(body)}\r\n\r\n{body}").encode())
            conn.shutdown(socket.SHUT_WR)
            self.assertIn(b"201", stream.readline())
            self.assertTrue(stream.read().endswith(b'""'))

    def test_reset_cancels_handler_and_releases_transaction(self):
        path = self.app / "reset"
        started = self.app / "reset.started"
        os.mkfifo(path)
        self.addCleanup(path.unlink)
        self.addCleanup(started.unlink, missing_ok=True)
        body = json.dumps({"gate": "reset"})
        with socket.create_connection(self.host, timeout=5) as conn:
            conn.sendall((f"POST /wait HTTP/1.1\r\nHost: 127.0.0.1:{self.host[1]}\r\n"
                          f"Content-Type: application/json\r\nContent-Length: {len(body)}\r\n\r\n{body}").encode())
            deadline = time.monotonic() + 4
            while not started.exists() and time.monotonic() < deadline:
                time.sleep(.02)
            self.assertTrue(started.exists())
            db = sqlite3.connect(self.db, timeout=0)
            self.addCleanup(db.close)
            with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                db.execute("BEGIN IMMEDIATE")
            conn.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
        db.execute("PRAGMA busy_timeout=2000")
        db.execute("BEGIN IMMEDIATE")
        self.assertEqual(db.execute("SELECT COUNT(*) FROM notes WHERE title='unfinished'").fetchone()[0], 0)

    def test_handler_watchdog_unblocks_inherited_alarm(self):
        gate = self.app / "left"
        started = self.app / "left.started"
        os.mkfifo(gate)
        self.addCleanup(gate.unlink)
        self.addCleanup(started.unlink, missing_ok=True)
        # Launch directly so there is no supervisor to kill a stuck child.
        old = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGALRM})
        try:
            proc = subprocess.Popen([self.program, "--handler-stdin", "wait", "1", self.db],
                                    cwd=self.app, stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        finally:
            signal.pthread_sigmask(signal.SIG_SETMASK, old)
        with proc:
            try:
                proc.communicate(b'{"gate":"left"}', timeout=4)
            finally:
                if proc.poll() is None:
                    proc.kill()
            self.assertTrue(started.exists())
            self.assertEqual(proc.returncode, -signal.SIGALRM)

    def test_timeout_and_fatal_write(self):
        path = self.app / "left"
        os.mkfifo(path)
        self.addCleanup(path.unlink)
        self.addCleanup((self.app / "left.started").unlink, missing_ok=True)
        self.post("/timeout", 504, gate="left")
        self.post("/custom", 500, op="crash")
        self.post("/custom", 204, op="empty")
        db = sqlite3.connect(self.db)
        self.addCleanup(db.close)
        self.assertEqual(db.execute("SELECT COUNT(*) FROM notes WHERE title='once'").fetchone()[0], 1)
