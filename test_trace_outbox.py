"""Durable OTLP trace outbox: leases, backoff, timeouts, failed replay and the compiled writer."""

from argparse import Namespace
from contextlib import redirect_stdout
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, HTTPServer
import io
import json
import os
from pathlib import Path
from queue import Queue
import shutil
import tempfile
from threading import Thread
import time
import unittest
from unittest.mock import patch

from build import HERE, SCRATCH, compile_app
from checks import request
from transport import local_server
import trace_outbox

BATCH = b'{"resourceSpans":[{"scopeSpans":[{"spans":[]}]}]}'


def ident(n):
    return f"{100 + n}-{n:032x}"


class Collector(BaseHTTPRequestHandler):
    def do_POST(self):
        message = self.rfile.read(int(self.headers["Content-Length"]))
        self.server.arrivals.put((self.headers, message))
        self.send_response(self.server.status)
        body = self.server.body
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def collector(test, status=200):
    server = HTTPServer(("127.0.0.1", 0), Collector)
    server.arrivals, server.status, server.body = Queue(), status, b"{}"
    thread = Thread(target=server.serve_forever)
    thread.start()
    test.addCleanup(server.server_close)
    test.addCleanup(thread.join)
    test.addCleanup(server.shutdown)
    return server


class Sender:
    def __init__(self, *replies):
        self.replies, self.calls = list(replies), []

    def __call__(self, data, timeout):
        self.calls.append((data, timeout))
        reply = self.replies.pop(0)
        if isinstance(reply, BaseException):
            raise reply
        return reply


class Outbox(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="outbox-")
        self.addCleanup(tmp.cleanup)
        self.box = trace_outbox.Outbox(Path(tmp.name) / "traces")
        self.clock = [1000]

    def put(self, n, data=BATCH):
        path = self.box.root / "pending" / f"{ident(n)}.0.0.json"
        path.write_bytes(data)
        return path

    def names(self, part):
        return sorted(path.name for path in (self.box.root / part).iterdir())

    def forward(self, send, **options):
        return trace_outbox.forward(self.box, send, now=lambda: self.clock[0], **options)

    def test_clean_only_stale_trace_files(self):
        staging = self.box.root / "tmp"
        progress = staging / f"{ident(1)}.0.0.json"
        other = staging / "notes.txt"
        progress.write_bytes(b"partial")
        other.write_bytes(b"keep")
        self.box.clean(0)
        self.assertTrue(progress.exists())
        self.box.clean(trace_outbox.clock() + 2 * trace_outbox.STALE_MS)
        self.assertFalse(progress.exists())
        self.assertEqual(other.read_bytes(), b"keep")

    def test_linked_directory_is_rejected(self):
        staging = self.box.root / "tmp"
        staging.rmdir()
        staging.symlink_to(self.box.root / "pending", target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "symbolic"):
            trace_outbox.Outbox(self.box.root)

    def test_expired_delivery_does_not_count_twice(self):
        self.put(1)

        def delayed(data, timeout):
            self.clock[0] += 20000
            self.assertEqual(self.forward(Sender())["reclaimed"], 1)
            return 200

        self.assertEqual(self.forward(delayed)["sent"], 0)
        self.assertEqual(len(self.names("pending")), 1)

    def test_backoff_exhaustion_and_replay(self):
        self.put(1)
        send = Sender(503, 502, 200)
        self.assertEqual(self.forward(send, attempts=2)["retried"], 1)
        self.assertEqual(self.names("pending"), [f"{ident(1)}.1.2000.json"])
        self.clock[0] = 1999
        self.assertEqual(self.forward(send, attempts=2)["sent"], 0)
        self.assertEqual(len(send.calls), 1)
        self.clock[0] = 2000
        self.assertEqual(self.forward(send, attempts=2)["failed"], 1)
        self.assertEqual(self.names("failed"), [f"{ident(1)}.2.0.json"])
        self.assertEqual(trace_outbox.replay(self.box, now=5000), 1)
        self.assertEqual(self.names("pending"), [f"{ident(1)}.0.5000.json"])
        self.clock[0] = 5000
        self.assertEqual(self.forward(send)["sent"], 1)
        self.assertEqual([self.names(p) for p in ("pending", "leased", "failed")], [[], [], []])
        self.assertEqual([data for data, _ in send.calls], [BATCH] * 3)

    def test_backoff_doubles_to_cap(self):
        self.put(1)
        send = Sender(*[503] * 4)
        for tries, due in enumerate((2000, 4000, 8000, 13000), 1):
            self.forward(send, backoff_ms=1000, max_backoff_ms=5000)
            self.assertEqual(self.names("pending"), [f"{ident(1)}.{tries}.{due}.json"])
            self.clock[0] = due

    def test_permanent_rejections_and_invalid_files(self):
        self.put(1)
        self.put(2, b"not json")
        self.put(3, b'{"other":[]}')
        self.put(4)
        send = Sender(400, 429)
        summary = self.forward(send)
        self.assertEqual((summary["failed"], summary["retried"]), (3, 1))
        self.assertEqual(len(send.calls), 2)
        self.assertEqual(self.names("failed"), [f"{ident(n)}.1.0.json" for n in (1, 2, 3)])
        self.assertEqual(self.names("pending"), [f"{ident(4)}.1.2000.json"])

    def test_timeout_is_bounded_and_retried(self):
        self.put(1)
        send = Sender(TimeoutError("timed out"))
        self.assertEqual(self.forward(send, timeout_ms=250)["retried"], 1)
        self.assertEqual(send.calls[0][1], 0.25)
        self.assertEqual(self.names("leased"), [])

    def test_leases_are_exclusive_and_reclaimed_after_expiry(self):
        held = self.box.root / "leased" / f"{ident(1)}.1.3000.json"
        held.write_bytes(BATCH)
        expired = self.box.root / "leased" / f"{ident(2)}.3.900.json"
        expired.write_bytes(BATCH)
        send = Sender()
        summary = self.forward(send, attempts=8)
        self.assertEqual(summary["reclaimed"], 1)
        self.assertEqual(send.calls, [])
        self.assertTrue(held.exists())
        self.assertEqual(self.names("pending"), [f"{ident(2)}.3.5000.json"])
        self.clock[0] = 3000
        self.assertEqual(self.forward(Sender(), attempts=1)["failed"], 1)
        self.assertEqual(self.names("failed"), [f"{ident(1)}.1.0.json"])

    def test_lease_names_expiry_during_delivery(self):
        self.put(1)
        seen = []

        def send(data, timeout):
            seen.extend(self.names("leased"))
            return 204

        self.forward(send, timeout_ms=1000)
        self.assertEqual(seen, [f"{ident(1)}.1.4000.json"])

    def test_limit_takes_oldest_first(self):
        for n in (3, 1, 2):
            self.put(n, BATCH.replace(b"[]", f"[{n}]".encode()))
        send = Sender(200, 200)
        self.assertEqual(self.forward(send, limit=2)["sent"], 2)
        self.assertEqual([json.loads(data)["resourceSpans"][0]["scopeSpans"][0]["spans"] for data, _ in send.calls],
                         [[1], [2]])
        self.assertEqual(self.names("pending"), [f"{ident(3)}.0.0.json"])

    def test_unrecognized_and_symlinked_entries_are_ignored(self):
        (self.box.root / "pending" / "notes.txt").write_text("x")
        (self.box.root / "target").write_bytes(BATCH)
        os.symlink(self.box.root / "target", self.box.root / "pending" / f"{ident(1)}.0.0.json")
        self.assertEqual(self.forward(Sender())["sent"], 0)
        self.assertEqual(trace_outbox.status(self.box, now=1000)["pending"], 0)

    def test_status_counts(self):
        self.put(1)
        (self.box.root / "pending" / f"{ident(2)}.1.9000.json").write_bytes(BATCH)
        (self.box.root / "failed" / f"{ident(3)}.8.0.json").write_bytes(BATCH)
        self.assertEqual(trace_outbox.status(self.box, now=1000),
                         {"pending": 2, "due": 1, "leased": 0, "failed": 1})

    def test_configuration_is_validated(self):
        with self.assertRaises(ValueError):
            trace_outbox.Outbox(Path("relative"))
        for path in (Path("relative"), self.box.root / "..", Path("/" + "t" * 900)):
            with self.assertRaisesRegex(ValueError, "absolute"):
                trace_outbox.dispatch(Namespace(command="traces:status", outbox=path))
        for endpoint in ("http://example.com/v1/traces", "https://user:pw@host/v1/traces", "ftp://h/x",
                         "http://127.0.0.1:65536/v1/traces", "https://host:0/v1/traces"):
            with self.assertRaises(ValueError):
                trace_outbox.endpoint(endpoint)
        self.assertEqual(trace_outbox.headers("authorization=Bearer abc, x-tenant = t1"),
                         {"authorization": "Bearer abc", "x-tenant": "t1"})
        for bad in ("novalue", "a b=c", "x=line\r\nbreak", "x=☃", "Host=other", "content-length=100"):
            with self.assertRaises(ValueError) as caught:
                trace_outbox.headers(bad)
            self.assertNotIn("line", str(caught.exception))

    def test_bad_configuration_does_not_consume_attempts(self):
        path = self.put(1)
        args = Namespace(command="traces:forward", outbox=self.box.root, endpoint="https://host:99999/v1/traces")
        with self.assertRaises(ValueError):
            trace_outbox.dispatch(args)
        args.endpoint = "https://host/v1/traces"
        with patch.dict(os.environ, {"VELA_TRACES_HEADERS": "token=☃"}), self.assertRaises(ValueError):
            trace_outbox.dispatch(args)
        self.assertTrue(path.exists())
        self.assertFalse(self.names("leased"))

    def test_partial_rejections_are_retained_without_automatic_retry(self):
        server = collector(self)
        send = trace_outbox.sender(f"http://127.0.0.1:{server.server_port}/v1/traces", {})
        for n, body in enumerate((b'{"partialSuccess":{"rejectedSpans":"1"}}',
                                  b'{"partialSuccess":{"rejectedSpans":2}}', b'not JSON',
                                  b'{}' + b' ' * trace_outbox.MAX_REPLY), 1):
            server.body = body
            self.put(n)
            self.assertEqual(self.forward(send)["failed"], 1)
            self.assertEqual((self.box.root / "failed" / f"{ident(n)}.1.0.json").read_bytes(), BATCH)
        server.body = b'{"partialSuccess":{"rejectedSpans":"0","errorMessage":"warning"}}'
        self.put(5)
        self.assertEqual(self.forward(send)["sent"], 1)
        self.assertEqual(self.names("pending"), [])
        self.assertEqual(server.arrivals.qsize(), 5)

    def test_only_transient_http_errors_are_retried(self):
        for n in range(7):
            self.put(n)
        summary = self.forward(Sender(408, 429, 502, 503, 504, 500, 501))
        self.assertEqual((summary["retried"], summary["failed"]), (5, 2))

    def test_cli_forward_keeps_headers_out_of_output(self):
        server = collector(self)
        self.put(1)
        args = Namespace(command="traces:forward", outbox=self.box.root, limit=10, max_attempts=3,
                         timeout_ms=2000, backoff_ms=1000, max_backoff_ms=60000,
                         endpoint=f"http://127.0.0.1:{server.server_port}/v1/traces")
        out = io.StringIO()
        with patch.dict(os.environ, {"VELA_TRACES_HEADERS": "authorization=Bearer private-collector-key"}), \
                redirect_stdout(out):
            self.assertTrue(trace_outbox.dispatch(args))
        headers, message = server.arrivals.get(timeout=5)
        self.assertEqual((headers["authorization"], headers["Content-Type"]),
                         ("Bearer private-collector-key", "application/json"))
        self.assertEqual(message, BATCH)
        self.assertNotIn("private", out.getvalue())
        self.assertNotIn("127.0.0.1", out.getvalue())
        self.assertEqual(json.loads(out.getvalue())["sent"], 1)
        self.assertFalse(trace_outbox.dispatch(Namespace(command="routes")))

    def test_cli_redirect_is_a_permanent_failure(self):
        server = collector(self, status=307)
        self.put(1)
        send = trace_outbox.sender(f"http://127.0.0.1:{server.server_port}/v1/traces", {})
        self.assertEqual(self.forward(send)["failed"], 1)


class CompiledOutbox(unittest.TestCase):
    def test_server_persists_spans_without_request_data(self):
        SCRATCH.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(prefix="trace-outbox-", dir=SCRATCH)
        self.addCleanup(tmp.cleanup)
        app = Path(tmp.name)
        for file in (HERE / "starter").glob("*.vel"):
            shutil.copyfile(file, app / file.name)
        (app / "main.vel").write_text('''import context
import web
fn main() {
    context.recordEvent("note.read")
    web.send(web.html(200, web.traceId()))
}
''')
        compile_app(app, app / "server")
        outbox = app / "traces"
        env = {k: v for k, v in os.environ.items() if not k.startswith("VELA_")}
        env.update(VELA_WORKERS="1", VELA_TRACES_OUTBOX=str(outbox),
                   VELA_TRACES_ENDPOINT="http://127.0.0.1:9/unused")
        with patch.dict(os.environ, env, clear=True), local_server(app, app / "server", app / "db") as host:
            headers = {"Authorization": "Bearer private-key", "Cookie": "session=private-cookie",
                       "traceparent": f"00-{'3' * 32}-{'4' * 16}-01"}
            reply, text = request(host, SimpleCookie(), "GET", "/private-path?q=private", headers=headers)
            self.assertEqual((reply.status, text), (200, "3" * 32))
            deadline = time.monotonic() + 5
            while not list((outbox / "pending").glob("*.json")) and time.monotonic() < deadline:
                time.sleep(0.02)
        (file,) = (outbox / "pending").glob("*.json")
        self.assertEqual(os.stat(outbox).st_mode & 0o777, 0o700)
        self.assertRegex(file.name, trace_outbox.NAME.pattern)
        self.assertEqual(file.stat().st_mode & 0o777, 0o600)
        self.assertEqual(list((outbox / "tmp").iterdir()), [])
        data = file.read_bytes()
        for secret in (b"private", b"Bearer", b"session", b"Authorization"):
            self.assertNotIn(secret, data)
        span = json.loads(data)["resourceSpans"][0]["scopeSpans"][0]["spans"][0]
        self.assertEqual((span["traceId"], span["parentSpanId"]), ("3" * 32, "4" * 16))
        self.assertEqual(span["events"][0]["name"], "note.read")

        server = collector(self)
        box = trace_outbox.Outbox(outbox)
        send = trace_outbox.sender(f"http://127.0.0.1:{server.server_port}/v1/traces", {})
        self.assertEqual(trace_outbox.forward(box, send)["sent"], 1)
        self.assertEqual(server.arrivals.get(timeout=5)[1], data)
        self.assertEqual(trace_outbox.status(box), {"pending": 0, "due": 0, "leased": 0, "failed": 0})

        env.update(VELA_TRACES_OUTBOX="", VELA_TRACES_ENDPOINT=f"http://127.0.0.1:{server.server_port}/v1/traces")
        with patch.dict(os.environ, env, clear=True), local_server(app, app / "server", app / "db") as host:
            request(host, SimpleCookie(), "GET", "/", headers=headers)
            direct = json.loads(server.arrivals.get(timeout=5)[1])
            self.assertEqual(direct["resourceSpans"][0]["scopeSpans"][0]["spans"][0]["traceId"], "3" * 32)


if __name__ == "__main__":
    unittest.main()
