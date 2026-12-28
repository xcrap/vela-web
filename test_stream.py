"""Cross-process HTTP streaming and failures before and after commitment."""

from contextlib import closing
from http.client import HTTPConnection, IncompleteRead
import json
from pathlib import Path
import shutil
import sqlite3
import tempfile
import unittest

from build import HERE, SCRATCH, compile_app
from migrations import migrate
from transport import local_server

PROGRAM = r'''import web
import stream

fn main() {
    r = web.request()
    if r.path == "/before" { fail("private") }
    web.setHeader("X-Example", "early")
    if r.path == "/events" {
        stream.open("events")?
        stream.event("note", "first\r\nsecond\nthird", "n.3")?
    } else if r.path == "/binary" {
        stream.open("bytes")?
        bytes = [0, 1, 255]
        stream.streamBytes(bytes)?
    } else if r.path == "/json" {
        stream.open("json")?
        stream.item("1")?
        stream.item("{\"name\":\"São Miguel\"}")?
    } else {
        stream.open("text")?
        stream.chunk("first")?
        if r.path == "/after" { fail("private") }
        web.setHeader("X-Example", "late")
        stream.chunk("second")?
    }
    web.send(stream.finish())
}
'''


class Streams(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        SCRATCH.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(dir=SCRATCH, prefix="stream-")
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

    def test_streams(self):
        reply = self.visit("/text")
        self.assertEqual(reply.headers["X-Example"], "early")
        self.assertEqual(reply.headers["Transfer-Encoding"], "chunked")
        self.assertIsNone(reply.headers["Content-Length"])
        self.assertEqual(reply.read1(), b"first")
        self.assertEqual(reply.read1(), b"second")
        self.assertEqual(reply.read(), b"")
        self.assertEqual(self.visit("/text", "HEAD").read(), b"")
        self.assertEqual(self.visit("/binary").read(), b"\x00\x01\xff")
        self.assertEqual(json.loads(self.visit("/json").read()), [1, {"name": "São Miguel"}])
        reply = self.visit("/events")
        self.assertEqual(reply.headers.get_content_type(), "text/event-stream")
        self.assertEqual(reply.read(), b"event: note\nid: n.3\ndata: first\ndata: second\ndata: third\n\n")

    def test_fatal_after_commit_closes_incomplete_response(self):
        self.assertEqual(self.visit("/before").status, 500)
        response = self.visit("/after")
        self.assertEqual(response.status, 200)
        with self.assertRaises(IncompleteRead) as caught:
            response.read()
        self.assertEqual(caught.exception.partial, b"first")
        self.assertEqual(self.visit("/text").read(), b"firstsecond")

    def test_batched_export(self):
        database = self.app / "export.db"
        migrate(HERE / "starter", database)
        with closing(sqlite3.connect(database)) as db, db:
            db.executemany("INSERT INTO notes(title) VALUES(?)", [(str(i),) for i in range(107)])
        exe = self.app / "notebook"
        compile_app(HERE / "starter", exe)
        with local_server(HERE / "starter", exe, database, isolated=True) as addr:
            with closing(HTTPConnection(*addr, timeout=5)) as client:
                client.request("GET", "/api/notes/export")
                reply = client.getresponse()
                self.assertEqual(reply.status, 200)
                rows = json.loads(reply.read())
                self.assertEqual([r["id"] for r in rows], list(range(1, 110)))
