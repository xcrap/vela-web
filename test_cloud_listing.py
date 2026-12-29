"""Paginated listing, server-side copy and ranged streaming against a signing TLS fixture."""

import base64
import calendar
from contextlib import closing
from http.client import HTTPConnection, IncompleteRead
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import tempfile
from threading import Thread
import unittest
from unittest.mock import patch
from urllib.parse import parse_qsl, unquote, urlsplit
from xml.sax.saxutils import escape

from build import HERE, SCRATCH, compile_app
from test_cloud import CONFIG, NS, verify
from test_services_production import certificates
from transport import local_server


PROGRAM = '''import cloud
import json
import scan
import web

fn reject(outcome: Result) {
    if outcome.ok { fail("Unexpected successful storage request") }
}

fn pages(prefix: string, tree: bool) -> Result {
    token = ""
    more = true
    while more {
        page = ""
        if tree {
            page = cloud.listAll(prefix, token, 2)?
        } else {
            page = cloud.list(prefix, token, 2)?
        }
        print(page)
        token = json.getString(page, "next")?
        more = token != ""
    }
    return success("")
}

fn main() {
    r = web.request()
    if r.method == "GET" || r.method == "HEAD" {
        key = web.query("key")
        if web.query("mode") == "range" {
            web.send(cloud.streamRange(key, 70000, 140000))
            return
        }
        web.send(cloud.stream(key))
        return
    }
    mode = arg(1)
    if mode == "--pages" {
        pages(arg(2), arg(3) == "tree")?
        return
    }
    if mode == "--page" {
        print(cloud.listAll(arg(2), "", 1000)?)
        return
    }
    if mode == "--level" {
        print(cloud.list(arg(2), "", 1000)?)
        return
    }
    if mode == "--copy" {
        print(cloud.copyFile(arg(2), arg(3))?)
        return
    }
    if mode == "--move" {
        print(cloud.moveFile(arg(2), arg(3))?)
        return
    }
    if mode == "--range" {
        at = scan.integer(arg(3), 0)
        out = bytes(5)
        print(cloud.fetchRange(arg(2), u64(at.value), mut out)?)
        line = ""
        for b in out { line = line + text(u64(b)) + "," }
        print(line)
        return
    }
    empty = bytes(0)
    small = bytes(1)
    large = heap(8388609)
    reject(cloud.list("../up", "", 2))
    reject(cloud.list("a//b", "", 2))
    reject(cloud.list("a", "", 0))
    reject(cloud.list("a", "", 1001))
    reject(cloud.listAll("a", "bad token", 2))
    reject(cloud.copyFile("same", "same"))
    reject(cloud.copyFile("../a", "b"))
    reject(cloud.moveFile("a", "b/../c"))
    reject(cloud.fetchRange("a", 0, mut empty))
    reject(cloud.fetchRange("a", 0, mut large))
    reject(cloud.fetchRange("a", 18446744073709551615, mut small))
    print("rejected")
}
'''

BIG = bytes(range(251)) * 1200
STAMP = "2024-05-06T07:08:09.000Z"
TREE = ["photos/2024/c.jpg", "photos/2024/d.jpg", "photos/a.jpg", "photos/b.jpg", "photos/r&d.txt",
        "photos/z/e.jpg", "photos/ü.jpg"]
BAD = {"unsorted/": "Inconsistent", "outside/": "Inconsistent", "missing-token/": "Inconsistent",
       "wrong-bucket/": "Inconsistent", "error/": "Invalid object listing", "doctype/": "Invalid object listing"}


def token_for(name):
    return "v1+" + base64.b64encode(name.encode()).decode() + "/="


def page_xml(prefix, delimiter, token, files, dirs, next_token, bucket="fixture", truncated=None):
    out = [f'<?xml version="1.0" encoding="UTF-8"?>\n<ListBucketResult {NS}>', f"<Name>{bucket}</Name>",
           f"<Prefix>{escape(prefix)}</Prefix>", f"<KeyCount>{len(files) + len(dirs)}</KeyCount>",
           "<MaxKeys>1000</MaxKeys>"]
    if delimiter:
        out.append(f"<Delimiter>{delimiter}</Delimiter>")
    if token:
        out.append(f"<ContinuationToken>{escape(token)}</ContinuationToken>")
    more = bool(next_token) if truncated is None else truncated
    out.append(f"<IsTruncated>{'true' if more else 'false'}</IsTruncated>")
    if next_token:
        out.append(f"<NextContinuationToken>{escape(next_token)}</NextContinuationToken>")
    for key, size in files:
        out.append(f"<Contents><Key>{escape(key)}</Key><LastModified>{STAMP}</LastModified>"
                   f"<ETag>&quot;e-{size}&quot;</ETag><ChecksumAlgorithm>CRC32</ChecksumAlgorithm>"
                   f"<ChecksumAlgorithm>CRC32C</ChecksumAlgorithm><Size>{size}</Size>"
                   "<Owner><ID>owner</ID></Owner><StorageClass>STANDARD</StorageClass></Contents>")
    for name in dirs:
        out.append(f"<CommonPrefixes>\n  <Prefix>{escape(name)}</Prefix>\n</CommonPrefixes>")
    out.append("</ListBucketResult>")
    return "\n".join(out).encode()


class Endpoint(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_):
        pass

    def check(self, body):
        try:
            verify(self, body)
            signed = re.search(r"SignedHeaders=([^,]+)", self.headers["authorization"])[1].split(";")
            for name in ("range", "x-amz-copy-source"):
                if self.headers[name] is not None and name not in signed:
                    raise ValueError("Unsigned " + name)
        except Exception as error:
            self.server.errors.append(str(error))
            self.reply(403, b"")
            return False
        return True

    def reply(self, status, body, **headers):
        self.send_response(status)
        for name, value in headers.items():
            self.send_header(name.replace("_", "-"), value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def key(self):
        return unquote(urlsplit(self.path).path[len("/fixture/"):])

    def do_HEAD(self):
        if self.check(b""):
            self.server.log.append(("HEAD", self.key(), None))
            data = self.server.objects.get(self.key())
            self.reply(404 if data is None else 200, b"" if data is None else data)

    def do_GET(self):
        if not self.check(b""):
            return
        parts = urlsplit(self.path)
        if parts.path == "/fixture":
            return self.listing(dict(parse_qsl(parts.query, keep_blank_values=True)))
        key, wanted = self.key(), self.headers["range"]
        self.server.log.append(("GET", key, wanted))
        data = self.server.objects.get(key)
        if data is None:
            return self.reply(404, b"<Error><Code>NoSuchKey</Code></Error>")
        if key == "truncated-stream":
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data[:len(data) // 2])
            self.close_connection = True
            return
        if wanted is None or key in ("ignores-range", "ignores-empty", "ignores-oversize"):
            return self.reply(200, data)
        start, end = map(int, re.fullmatch(r"bytes=(\d+)-(\d+)", wanted).groups())
        if start >= len(data):
            return self.reply(416, b"<Error><Code>InvalidRange</Code></Error>")
        last = min(end, len(data) - 1)
        first = start + 1 if key == "wrong-range" else start
        if key in ("short-range", "short-unknown"):
            last -= 1
        total = "*" if key in ("unknown-total", "short-unknown") else len(data)
        if key == "past-total":
            total = last
        self.reply(206, data[start:last + 1], Content_Range=f"bytes {first}-{last}/{total}")

    def do_PUT(self):
        body = self.rfile.read(int(self.headers["content-length"] or 0))
        if not self.check(body):
            return
        source, key = self.headers["x-amz-copy-source"], self.key()
        self.server.copy_sse = self.headers["x-amz-server-side-encryption"]
        self.server.log.append(("COPY", key, source, self.headers["content-length"], self.headers["content-type"]))
        data = self.server.objects.get((source or "")[len("/fixture/"):])
        if data is None:
            return self.reply(404, b"<Error><Code>NoSuchKey</Code></Error>")
        if key == "copy-error":
            return self.reply(200, b"<Error><Code>InternalError</Code></Error>")
        self.server.objects[key] = data
        self.reply(200, f'<CopyObjectResult {NS}><LastModified>{STAMP}</LastModified>'
                        f'<ETag>"c-{len(data)}"</ETag></CopyObjectResult>'.encode())

    def do_DELETE(self):
        if self.check(b""):
            key = self.key()
            self.server.log.append(("DELETE", key, None))
            if key.startswith("stuck/"):
                return self.reply(500, b"<Error><Code>InternalError</Code></Error>")
            self.server.objects.pop(key, None)
            self.reply(204, b"")

    def listing(self, query):
        prefix, delimiter = query.get("prefix", ""), query.get("delimiter", "")
        token, limit = query.get("continuation-token"), int(query["max-keys"])
        self.server.log.append(("LIST", prefix, delimiter, token, limit))
        if query["list-type"] != "2":
            return self.reply(400, b"")
        if prefix == "over-limit/":
            return self.reply(200, page_xml(prefix, delimiter, token, [(prefix + "a", 1), (prefix + "b", 2)],
                                            [prefix + "c/"], None))
        if prefix == "wrong-count/":
            page = page_xml(prefix, delimiter, token, [(prefix + "a", 1)], [], None)
            return self.reply(200, page.replace(b"<KeyCount>1", b"<KeyCount>2"))
        if prefix in BAD or prefix in ("loop/", "deep/"):
            return self.reply(200, self.broken(prefix, delimiter, token))
        entries, seen = [], set()
        for key in sorted((k for k in self.server.objects if k.startswith(prefix)), key=str.encode):
            rest = key[len(prefix):]
            if delimiter and delimiter in rest:
                name = prefix + rest[:rest.index(delimiter) + 1]
                if name not in seen:
                    seen.add(name)
                    entries.append((name, True))
            else:
                entries.append((key, False))
        if token:
            after = base64.b64decode(token[3:-2]).decode()
            entries = [e for e in entries if e[0].encode() > after.encode()]
        page, more = entries[:limit], len(entries) > limit
        files = [(name, len(self.server.objects[name])) for name, folder in page if not folder]
        dirs = [name for name, folder in page if folder]
        self.reply(200, page_xml(prefix, delimiter, token, files, dirs, token_for(page[-1][0]) if more else None))

    def broken(self, prefix, delimiter, token):
        if prefix == "error/":
            return b"<Error><Code>InternalError</Code></Error>"
        if prefix == "doctype/":
            return b'<!DOCTYPE x [<!ENTITY e "x">]>' + page_xml(prefix, delimiter, token, [], [], None)[38:]
        files = {"unsorted/": [("unsorted/b", 1), ("unsorted/a", 1)], "outside/": [("elsewhere/x", 1)],
                 "deep/": [("deep/a/b", 1)]}.get(prefix, [(prefix + "a", 1)])
        if prefix == "loop/":
            return page_xml(prefix, delimiter, token, files, [], "same-token")
        if prefix == "missing-token/":
            return page_xml(prefix, delimiter, token, files, [], None, truncated=True)
        return page_xml(prefix, delimiter, token, files, [], None,
                        bucket="other" if prefix == "wrong-bucket/" else "fixture")


class CloudListing(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        SCRATCH.mkdir(exist_ok=True)
        work = tempfile.TemporaryDirectory(prefix="s3-list-", dir=SCRATCH)
        cls.addClassCleanup(work.cleanup)
        cls.app = Path(work.name)
        cls.exe = cls.app / "server"
        for name in ("web.vel", "accept.vel", "input.vel", "strings.vel", "support.vel", "cloud.vel", "validate.vel"):
            shutil.copyfile(HERE / "starter" / name, cls.app / name)
        (cls.app / "main.vel").write_text(PROGRAM)
        compile_app(cls.app, cls.exe)
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Endpoint)
        cls.addClassCleanup(cls.server.server_close)
        cls.server.socket = certificates(cls.app).wrap_socket(cls.server.socket, server_side=True)
        Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.addClassCleanup(cls.server.shutdown)
        cls.db = cls.app / "db.sqlite"
        cls.env = dict(CONFIG, VELA_S3_ENDPOINT=f"https://127.0.0.1:{cls.server.server_port}",
                       VELA_S3_CA=str(cls.app / "ca.pem"), HOME=str(cls.app), TMPDIR=str(cls.app),
                       PATH=os.environ["PATH"])

    def setUp(self):
        self.server.errors, self.server.log = [], []
        self.server.objects = {name: bytes([i]) * (i + 1) for i, name in enumerate(TREE)}
        self.server.objects.update({"notes.txt": b"note", "bin": bytes(range(10)), "ignores-range": b"\1\2\3\4",
                                    "wrong-range": bytes(10), "big": BIG, "truncated-stream": BIG,
                                    "docs/a": b"alpha", "stuck/a": b"held"})

    def run_app(self, *args, ok=True):
        process = subprocess.run([self.exe, *args], cwd=self.app, env=self.env, capture_output=True,
                                 timeout=15, encoding="utf-8")
        self.assertEqual(self.server.errors, [])
        self.assertEqual(process.returncode, 0 if ok else 1, process.stderr)
        self.assertNotIn(CONFIG["VELA_S3_SECRET_KEY"], process.stderr)
        return process.stdout.splitlines() if ok else process.stderr

    def pages(self, prefix, mode):
        return [json.loads(line) for line in self.run_app("--pages", prefix, mode)]

    def test_paginated_tree_returns_every_key_once(self):
        pages = self.pages("photos/", "tree")
        self.assertEqual(len(pages), 4)
        self.assertTrue(all(len(p["files"]) <= 2 and p["directories"] == [] for p in pages))
        self.assertEqual([f["key"] for p in pages for f in p["files"]], TREE)
        self.assertEqual([p["next"] == "" for p in pages], [False, False, False, True])
        sent = [entry[3] for entry in self.server.log]
        self.assertEqual(sent, [None] + [p["next"] for p in pages[:-1]])
        self.assertTrue(all("+" in token and "/" in token for token in sent[1:]))
        first = pages[0]["files"][0]
        self.assertEqual(first, {"key": TREE[0], "size": 1, "etag": '"e-1"',
                                 "last_modified": calendar.timegm((2024, 5, 6, 7, 8, 9))})

    def test_paginated_level_groups_directories(self):
        pages = self.pages("photos/", "level")
        self.assertEqual(len(pages), 3)
        self.assertEqual([d for p in pages for d in p["directories"]], ["photos/2024/", "photos/z/"])
        self.assertEqual([f["key"] for p in pages for f in p["files"]],
                         ["photos/a.jpg", "photos/b.jpg", "photos/r&d.txt", "photos/ü.jpg"])
        self.assertTrue(all(entry[2] == "/" for entry in self.server.log))
        root, = self.run_app("--level", "")
        self.assertEqual(json.loads(root)["directories"], ["docs/", "photos/", "stuck/"])
        self.assertIn("notes.txt", [f["key"] for f in json.loads(root)["files"]])

    def test_inconsistent_pages_fail(self):
        for prefix, message in BAD.items():
            with self.subTest(prefix=prefix):
                self.assertIn(message, self.run_app("--page", prefix, ok=False))
        error = self.run_app("--pages", "loop/", "tree", ok=False)
        self.assertIn("Inconsistent", error)
        self.assertEqual([e[3] for e in self.server.log if e[1] == "loop/"], [None, "same-token"])
        self.assertIn("Inconsistent", self.run_app("--level", "deep/", ok=False))
        self.assertEqual(json.loads(self.run_app("--page", "deep/")[0])["files"][0]["key"], "deep/a/b")

    def test_listing_checks_counts_and_combined_limit(self):
        for prefix in ("wrong-count/", "over-limit/"):
            with self.subTest(prefix=prefix):
                self.assertIn("Inconsistent", self.run_app("--pages", prefix, "level", ok=False))
        self.assertEqual(self.pages("empty/", "level"), [{"files": [], "directories": [], "next": ""}])

    def test_invalid_arguments_send_nothing(self):
        self.assertEqual(self.run_app(), ["rejected"])
        self.assertEqual(self.server.log, [])

    def test_copy_sets_destination_encryption(self):
        self.env = dict(self.env, VELA_S3_SSE="aws:kms:dsse")
        self.assertEqual(self.run_app("--copy", "docs/a", "docs/b"), ["docs/b"])
        self.assertEqual(self.server.copy_sse, "aws:kms:dsse")

    def test_copy_and_move_inside_the_bucket(self):
        self.assertEqual(self.run_app("--copy", "docs/a", "docs/b"), ["docs/b"])
        self.assertEqual(self.server.log, [("COPY", "docs/b", "/fixture/docs/a", "0", None)])
        self.assertEqual(self.run_app("--move", "docs/b", "docs/c"), ["docs/c"])
        objects = self.server.objects
        self.assertEqual((objects["docs/a"], objects["docs/c"], "docs/b" in objects), (b"alpha", b"alpha", False))
        self.assertIn("Object not found", self.run_app("--copy", "docs/missing", "docs/d", ok=False))
        self.assertIn("Object copy failed", self.run_app("--move", "docs/a", "copy-error", ok=False))
        self.assertIn("docs/a", objects)
        self.assertIn("Copied without deleting", self.run_app("--move", "stuck/a", "stuck/b", ok=False))
        self.assertEqual((objects["stuck/a"], objects["stuck/b"]), (b"held", b"held"))

    def test_ranged_reads_into_a_buffer(self):
        self.assertEqual(self.run_app("--range", "bin", "3"), ["5", "3,4,5,6,7,"])
        self.assertEqual(self.run_app("--range", "bin", "7"), ["3", "7,8,9,0,0,"])
        self.assertEqual(self.server.log, [("GET", "bin", "bytes=3-7"), ("GET", "bin", "bytes=7-11")])
        self.assertIn("Range not satisfiable", self.run_app("--range", "bin", "10", ok=False))
        self.assertEqual(self.run_app("--range", "ignores-range", "0"), ["4", "1,2,3,4,0,"])
        self.assertIn("Object transfer failed", self.run_app("--range", "ignores-range", "1", ok=False))
        self.assertIn("Object transfer failed", self.run_app("--range", "wrong-range", "2", ok=False))
        self.assertIn("Object not found", self.run_app("--range", "missing", "0", ok=False))

    def test_range_requires_a_complete_interval_or_declared_end(self):
        bad = ("short-range", "past-total", "short-unknown", "ignores-oversize")
        self.server.objects.update({key: bytes(range(10)) for key in (*bad, "unknown-total")})
        self.server.objects["ignores-empty"] = b""
        for key in bad:
            with self.subTest(key=key):
                self.assertIn("Object transfer failed", self.run_app("--range", key, "0", ok=False))
        self.assertEqual(self.run_app("--range", "unknown-total", "0"), ["5", "0,1,2,3,4,"])
        self.assertIn("Range not satisfiable", self.run_app("--range", "ignores-empty", "0", ok=False))

    def test_range_head_checks_the_offset_without_downloading(self):
        with patch.dict(os.environ, self.env, clear=True), local_server(self.app, self.exe, self.db) as address:
            for key, status in (("big", 200), ("bin", 422), ("missing", 404)):
                with closing(HTTPConnection(*address, timeout=8)) as client:
                    client.request("HEAD", f"/?mode=range&key={key}")
                    reply = client.getresponse()
                    self.assertEqual(reply.status, status)
                    self.assertEqual(reply.read(), b"")
            self.assertEqual(self.server.log, [("HEAD", key, None) for key in ("big", "bin", "missing")])

    def test_streamed_responses(self):
        with patch.dict(os.environ, self.env, clear=True), local_server(self.app, self.exe, self.db) as address:
            with closing(socket.create_connection(address, timeout=8)) as raw:
                raw.sendall(b"GET /?key=big HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n")
                response = b""
                while chunk := raw.recv(65536):
                    response += chunk
            head, _, body = response.partition(b"\r\n\r\n")
            self.assertTrue(head.startswith(b"HTTP/1.1 200"), head)
            pieces = []
            while body:
                size, _, body = body.partition(b"\r\n")
                pieces.append(body[:int(size, 16)])
                body = body[int(size, 16) + 2:]
            self.assertTrue(all(len(p) <= 65536 for p in pieces))
            self.assertEqual(b"".join(pieces), BIG)
            for path, status, expected in (("/?mode=range&key=big", 200, BIG[70000:210000]),
                                           ("/?key=missing", 404, None)):
                with closing(HTTPConnection(*address, timeout=8)) as client:
                    client.request("GET", path)
                    reply = client.getresponse()
                    data = reply.read()
                    self.assertEqual(reply.status, status)
                    if expected is not None:
                        self.assertEqual(data, expected)
            self.assertIn(("GET", "big", "bytes=70000-209999"), self.server.log)
            with closing(HTTPConnection(*address, timeout=8)) as client:
                client.request("GET", "/?key=truncated-stream")
                reply = client.getresponse()
                with self.assertRaises((IncompleteRead, OSError)):
                    reply.read()
            self.server.log.clear()
            with closing(HTTPConnection(*address, timeout=8)) as client:
                client.request("HEAD", "/?key=big")
                self.assertEqual(client.getresponse().status, 200)
            self.assertEqual(self.server.log, [("HEAD", "big", None)])


if __name__ == "__main__":
    unittest.main()
