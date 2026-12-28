"""Correlate a handled request, a fatal worker exit and the replacement worker."""

from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
from queue import Queue
import shutil
import tempfile
from threading import Thread
import unittest
from unittest.mock import patch

from build import HERE, SCRATCH, compile_app
from checks import request
from transport import local_server


class Collector(BaseHTTPRequestHandler):
    def do_POST(self):
        message = self.rfile.read(int(self.headers["Content-Length"]))
        self.server.arrivals.put((self.path, self.headers["Content-Type"], message))
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"{}")

    def log_message(self, *args):
        pass


class Tracing(unittest.TestCase):
    def test_otlp_and_worker_recovery(self):
        SCRATCH.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(prefix="tracing-", dir=SCRATCH)
        self.addCleanup(tmp.cleanup)
        app = Path(tmp.name)
        for file in (HERE / "starter").glob("*.vel"):
            shutil.copyfile(file, app / file.name)
        (app / "main.vel").write_text('''import context
import web
fn main() {
    r = web.request()
    if r.path == "/fatal" { fail("private-failure") }
    context.recordEvent("note.read")
    web.send(web.html(200, web.traceId() + " " + web.header("traceparent")))
}
''')
        compile_app(app, app / "server")
        server = HTTPServer(("127.0.0.1", 0), Collector)
        self.addCleanup(server.server_close)
        server.arrivals = Queue()
        thread = Thread(target=server.serve_forever)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)

        def arrival(reply):
            path, media, message = server.arrivals.get(timeout=5)
            self.assertEqual((path, media), ("/v1/traces", "application/json"))
            self.assertNotIn(b"private", message)
            span = json.loads(message)["resourceSpans"][0]["scopeSpans"][0]["spans"][0]
            self.assertEqual(span["attributes"][2]["value"]["stringValue"], reply.headers["X-Request-ID"])
            self.assertLessEqual(int(span["startTimeUnixNano"]), int(span["endTimeUnixNano"]))
            return span

        env = {k: v for k, v in os.environ.items() if not k.startswith("VELA_")}
        env.update(VELA_WORKERS="1", VELA_TRACES_ENDPOINT=f"http://127.0.0.1:{server.server_port}/v1/traces")
        with patch.dict(os.environ, env, clear=True), local_server(app, app / "server", app / "db") as host:
            trace, parent = "1" * 32, "2" * 16
            headers = {"traceparent": f"00-{trace}-{parent}-01", "Authorization": "Bearer private-key"}
            reply, text = request(host, SimpleCookie(), "GET", "/private-path?q=private", headers=headers)
            span = arrival(reply)
            self.assertEqual((span["traceId"], span["parentSpanId"]), (trace, parent))
            self.assertNotEqual(parent, span["spanId"])
            self.assertEqual(text, f"{trace} 00-{trace}-{span['spanId']}-01")
            self.assertEqual(span["events"][0]["name"], "note.read")
            headers["traceparent"] = f"00-{trace}-{parent}-00"
            reply, text = request(host, SimpleCookie(), "GET", "/unsampled", headers=headers)
            self.assertTrue(text.endswith("-00"))
            headers["traceparent"] = f"00-{trace}-{'0' * 16}-01"
            reply, _ = request(host, SimpleCookie(), "GET", "/fatal", headers=headers)
            self.assertEqual(reply.status, 500)
            error = arrival(reply)
            self.assertNotIn("parentSpanId", error)
            self.assertNotEqual(error["traceId"], trace)
            self.assertEqual(error["status"]["code"], 2)
            reply, _ = request(host, SimpleCookie(), "GET", "/recovered")
            self.assertEqual(arrival(reply)["status"]["code"], 0)
