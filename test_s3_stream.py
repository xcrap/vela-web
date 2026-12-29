"""Private-file exports and version-pinned S3 visitors over synthetic loopback TLS."""

from http.server import ThreadingHTTPServer
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
from threading import Thread
import unittest

from build import HERE, SCRATCH, compile_app
from test_cloud import CONFIG, Fixture, verify
from test_services_production import certificates

PROGRAM = r'''import cloud

fn main() {
    op = arg(1)
    if op == "send" {
        print(cloud.uploadFrom(arg(2), arg(3), arg(4), arg(5), 10485760)?)
        return
    }
    limit = 10485760
    if op == "oversize" { limit = 1 }
    count = cloud.visit(arg(5), limit, 1048576, fn[op](offset, data) {
        print(offset)
        print(data.len)
        if data[0] != 0 || data[data.len - 1] != 255 { return failure("Bad chunk") }
        if op == "failure" { return failure("Stop visitor") }
        return success(op != "stop")
    })?
    print(count)
}
'''

TAG = '"signed-version"'
MIB = 1 << 20


class Endpoint(Fixture):
    def ranges(self):
        try:
            verify(self, b"")
            self.server.paths.append(self.path)
            total = 0 if self.path.endswith("/empty") else 2 * MIB + 256
            tag = TAG
            size = total
            if self.command == "GET":
                signed = self.headers["authorization"].split("SignedHeaders=")[1].split(",")[0].split(";")
                if not {"if-match", "range"} <= set(signed) or self.headers["if-match"] != TAG:
                    raise ValueError("Unsigned version or range")
                match = re.fullmatch(r"bytes=(\d+)-(\d+)", self.headers["range"])
                first, last = map(int, match.groups())
                if first > last or last >= total:
                    raise ValueError("Invalid byte range")
                size = last - first + 1
                self.server.ranges.append((first, last))
                if self.path.endswith("/changed") and first:
                    tag = '"replaced"'
                if self.path.endswith("/ignored"):
                    self.send_response(200)
                else:
                    if self.path.endswith("/resized"):
                        total += 1
                    self.send_response(206)
                    self.send_header("Content-Range", f"bytes {first}-{last}/{total}")
            else:
                self.send_response(200)
            self.send_header("Content-Length", str(size))
            if not self.path.endswith("/untagged"):
                self.send_header("ETag", tag)
            self.end_headers()
            if self.command == "GET":
                self.wfile.write(bytes(range(256)) * (size // 256))
        except Exception as exc:
            self.server.errors.append(repr(exc))
            self.send_error(403)

    do_GET = do_HEAD = ranges


class StreamTransfer(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        SCRATCH.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(prefix="s3-private-", dir=SCRATCH)
        cls.addClassCleanup(tmp.cleanup)
        cls.base = Path(tmp.name)
        cls.exe = cls.base / "fixture"
        for name in ("web", "accept", "input", "strings", "support", "cloud", "validate"):
            shutil.copyfile(HERE / "starter" / (name + ".vel"), cls.base / (name + ".vel"))
        (cls.base / "main.vel").write_text(PROGRAM)
        compile_app(cls.base, cls.exe)
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Endpoint)
        cls.addClassCleanup(cls.server.server_close)
        cls.server.socket = certificates(cls.base).wrap_socket(cls.server.socket, server_side=True)
        Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.addClassCleanup(cls.server.shutdown)
        cls.env = dict(CONFIG, VELA_S3_ENDPOINT=f"https://127.0.0.1:{cls.server.server_port}",
                       VELA_S3_CA=str(cls.base / "ca.pem"), HOME=tmp.name, TMPDIR=tmp.name,
                       PATH=os.environ["PATH"], VELA_S3_SSE="AES256")

    def setUp(self):
        self.home = self.base / self._testMethodName
        self.source = self.home / "uploads/member" / ("a" * 36)
        self.source.parent.mkdir(parents=True)
        self.server.objects = {}
        self.server.paths = []
        self.server.errors = []
        self.server.transfers = []
        self.server.encryption = []
        self.server.ranges = []

    def invoke(self, op, key="report", *, owner="member", ok=True):
        result = subprocess.run([self.exe, op, self.home / "db.sqlite", owner, self.source.name, key],
                                env=self.env, cwd=self.base, capture_output=True, timeout=30, text=True)
        self.assertEqual(self.server.errors, [])
        self.assertEqual(result.returncode, 0 if ok else 1, result.stderr)
        self.assertNotIn(CONFIG["VELA_S3_SECRET_KEY"], result.stderr)
        return result.stdout.strip() if ok else result.stderr

    def test_signed_multipart_upload_from_file(self):
        contents = bytes(range(256)) * 32769
        self.source.write_bytes(contents)
        self.assertEqual(self.invoke("send"), "report")
        self.assertEqual(self.server.objects["/fixture/report"], contents)
        self.assertEqual([len(x[3]) for x in self.server.transfers if x[0] == "PUT"], [8 * MIB, 256])
        self.assertEqual([bool(x[2]) for x in self.server.encryption], [True, False, False, False])

    def test_empty_and_small_use_one_put(self):
        for contents in (b"", b"binary\x00\xff"):
            self.source.write_bytes(contents)
            self.invoke("send")
            self.assertEqual(self.server.objects["/fixture/report"], contents)
        self.assertEqual(self.server.paths, ["/fixture/report"] * 2)

    def test_invalid_source_never_sent(self):
        self.source.write_bytes(b"oversize")
        self.invoke("send", owner="../member", ok=False)
        self.invoke("send", "../key", ok=False)
        with self.source.open("r+b") as output:
            output.truncate(10 * MIB + 1)
        self.invoke("send", ok=False)
        self.source.unlink()
        outside = self.home / "elsewhere"
        outside.write_bytes(b"private")
        self.source.symlink_to(outside)
        self.invoke("send", ok=False)
        self.source.unlink()
        os.link(outside, self.source)
        self.invoke("send", ok=False)
        self.assertEqual(self.server.paths, [])

    def test_failed_part_aborts_its_upload(self):
        self.source.write_bytes(b"a" * (2 * MIB + 1))
        self.invoke("send", "missing", ok=False)
        self.assertEqual([x[0] for x in self.server.transfers], ["POST", "PUT", "DELETE"])
        self.assertTrue(self.source.exists())

    def test_signed_ranges_and_short_final_chunk(self):
        self.assertEqual(self.invoke("read"), "0\n1048576\n1048576\n1048576\n2097152\n256\n2097408")
        self.assertEqual(self.server.ranges, [(0, MIB-1), (MIB, 2*MIB-1), (2*MIB, 2*MIB+255)])

    def test_stopped_or_failed_callback_stops_transfers(self):
        self.assertEqual(self.invoke("stop"), "0\n1048576\n1048576")
        self.assertIn("Stop visitor", self.invoke("failure", ok=False))
        self.assertEqual(self.server.ranges, [(0, MIB-1)] * 2)

    def test_read_requires_matching_version(self):
        self.assertIn("Object changed", self.invoke("read", "changed", ok=False))
        self.assertEqual(len(self.server.ranges), 2)

    def test_matching_etag_still_requires_head_size_and_exact_range(self):
        for key in ("resized", "ignored"):
            with self.subTest(key=key):
                self.assertIn("Object changed", self.invoke("read", key, ok=False))
        self.assertEqual(self.server.ranges, [(0, MIB-1)] * 2)

    def test_empty_missing_etag_and_limit_checked_before_get(self):
        self.assertEqual(self.invoke("read", "empty"), "0")
        self.invoke("read", "untagged", ok=False)
        self.invoke("oversize", ok=False)
        self.assertEqual(self.server.ranges, [])
