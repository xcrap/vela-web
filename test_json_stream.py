"""Streamed JSON arrays from Vela: status before commit, cancellation and failures after it."""

from http.client import HTTPConnection, IncompleteRead
import json
from pathlib import Path
import shutil
import tempfile
import unittest

from build import HERE, SCRATCH, compile_app
from transport import local_server

PROGRAM = r'''import web
import jsonStream

fn row(i: u64) -> string {
    return "{\"i\":" + text(i) + ",\"name\":\"São Miguel\"}"
}

fn rows(w: jsonStream.Writer, count: u64) -> Result<jsonStream.Writer> {
    at = w
    for i in 0..count {
        at = jsonStream.item(at, row(i))?
    }
    return success(at)
}

fn main() {
    r = web.request()
    web.setHeader("X-Example", "early")
    w = jsonStream.start(0)
    if r.path == "/missing" {
        web.send(jsonStream.stop(w, 404, "No such export"))
    } else if r.path == "/invalid" {
        bad = jsonStream.item(w, "{\"i\":")
        if bad.ok { fail("accepted invalid JSON") }
        if jsonStream.committed(w) { fail("committed early") }
        web.send(jsonStream.stop(w, 422, "Invalid first row"))
    } else if r.path == "/empty" {
        web.send(jsonStream.finish(w))
    } else if r.path == "/limit" {
        capped = rows(jsonStream.start(2), 5)?
        if !jsonStream.cancelled(capped) { fail("limit ignored") }
        web.send(jsonStream.finish(capped))
    } else if r.path == "/cancel" {
        first = rows(w, 1)?
        stopped = jsonStream.cancel(first, "{\"cancelled\":true}")?
        after = rows(stopped, 3)?
        web.send(jsonStream.finish(after))
    } else if r.path == "/quiet" {
        quiet = jsonStream.cancel(w, "")?
        dropped = rows(quiet, 3)?
        web.send(jsonStream.finish(dropped))
    } else if r.path == "/abort" {
        sent = rows(w, 2)?
        web.send(jsonStream.stop(sent, 503, "Upstream failed"))
    } else if r.path == "/fatal" {
        sent = rows(w, 1)?
        if jsonStream.committed(sent) { fail("private") }
        web.send(jsonStream.finish(sent))
    } else if r.path == "/propagate" {
        sent = rows(w, 1)?
        jsonStream.item(sent, "not json")?
        web.send(jsonStream.finish(sent))
    } else {
        sent = rows(w, 3)?
        if !jsonStream.committed(sent) { fail("not committed") }
        web.send(jsonStream.finish(sent))
    }
}
'''


def row(i):
    return {"i": i, "name": "São Miguel"}


class JsonStreams(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        SCRATCH.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(dir=SCRATCH, prefix="json-stream-")
        cls.addClassCleanup(tmp.cleanup)
        cls.app = Path(tmp.name)
        for file in (HERE / "starter").glob("*.vel"):
            shutil.copyfile(file, cls.app / file.name)
        (cls.app / "main.vel").write_text(PROGRAM)
        exe = cls.app / "server"
        compile_app(cls.app, exe)
        host = local_server(cls.app, exe, cls.app / "data.sqlite3", isolated=True)
        cls.address = host.__enter__()
        cls.addClassCleanup(host.__exit__, None, None, None)

    def visit(self, path, method="GET"):
        client = HTTPConnection(*self.address, timeout=5)
        self.addCleanup(client.close)
        client.request(method, path)
        reply = client.getresponse()
        self.addCleanup(reply.close)
        return reply

    def incomplete(self, path):
        reply = self.visit(path)
        self.assertEqual(reply.status, 200)
        with self.assertRaises(IncompleteRead) as caught:
            reply.read()
        return caught.exception.partial

    def test_streams_array_in_chunks(self):
        reply = self.visit("/items")
        self.assertEqual(reply.status, 200)
        self.assertEqual(reply.headers.get_content_type(), "application/json")
        self.assertEqual(reply.headers["Transfer-Encoding"], "chunked")
        self.assertIsNone(reply.headers["Content-Length"])
        self.assertEqual(reply.headers["X-Example"], "early")
        self.assertEqual(json.loads(reply.read()), [row(0), row(1), row(2)])
        self.assertEqual(json.loads(self.visit("/empty").read()), [])
        head = self.visit("/items", "HEAD")
        self.assertEqual((head.status, head.read()), (200, b""))

    def test_status_before_commit(self):
        for path, status in (("/missing", 404), ("/invalid", 422)):
            reply = self.visit(path)
            self.assertEqual(reply.status, status)
            self.assertIsNone(reply.headers["Transfer-Encoding"])
            self.assertIn("error", json.loads(reply.read()))

    def test_opt_in_cancellation_keeps_valid_json(self):
        self.assertEqual(json.loads(self.visit("/limit").read()), [row(0), row(1)])
        self.assertEqual(json.loads(self.visit("/cancel").read()), [row(0), {"cancelled": True}])
        self.assertEqual(json.loads(self.visit("/quiet").read()), [])

    def test_failure_after_commit_is_incomplete(self):
        first = json.dumps(row(0), ensure_ascii=False, separators=(",", ":")).encode()
        second = json.dumps(row(1), ensure_ascii=False, separators=(",", ":")).encode()
        self.assertEqual(self.incomplete("/abort"), b"[" + first + b"," + second)
        self.assertEqual(self.incomplete("/propagate"), b"[" + first)
        self.assertEqual(self.incomplete("/fatal"), b"[" + first)
        # A crashed worker never takes the next request with it.
        self.assertEqual(json.loads(self.visit("/items").read()), [row(0), row(1), row(2)])


if __name__ == "__main__":
    unittest.main()
