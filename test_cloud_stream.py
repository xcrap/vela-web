"""Large private S3 transfers against an independently signing TLS fixture."""

from contextlib import closing
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
from pathlib import Path
import shutil
import stat
import subprocess
import tempfile
from threading import Event, Thread
import unittest
from unittest.mock import patch

from build import HERE, SCRATCH, compile_app
from test_cloud import CONFIG, verify
from test_services_production import certificates
from transport import local_server


PROGRAM = '''import cloud
import web

fn main() {
    r = web.request()
    if r.method == "GET" {
        web.send(cloud.streamFile("member", web.query("file")))
        return
    }
    limit = 3145728
    if arg(3) == "zero" { limit = 0 }
    print(cloud.downloadTo(arg(2), arg(3), arg(1), limit)?)
}
'''

CHUNK = bytes(range(256)) * 256
SIZE = 48 * len(CHUNK)


class Endpoint(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_GET(self):
        try:
            verify(self, b"")
        except Exception as error:
            self.server.errors.append(str(error))
            self.send_error(403)
            return
        self.server.paths.append(self.path)
        name = self.path.rsplit("/", 1)[-1]
        status = {"redirect": 307, "missing": 404, "partial": 206}.get(name, 200)
        self.send_response(status)
        if name == "redirect":
            self.send_header("Location", "/fixture/escaped")
        size = {"zero": 0, "oversize": SIZE + 1, "truncated": SIZE - 1}.get(name, SIZE)
        if name != "unframed":
            self.send_header("Content-Length", str(size))
        self.end_headers()
        if name == "zero":
            return
        try:
            self.wfile.write(CHUNK)
            if name == "slow":
                self.server.started.set()
                if not self.server.resume.wait(timeout=12):
                    return
            if name not in ("truncated", "oversize"):
                for _ in range(47):
                    self.wfile.write(CHUNK)
        except (BrokenPipeError, ConnectionResetError):
            pass


class StreamedStorage(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        SCRATCH.mkdir(exist_ok=True)
        work = tempfile.TemporaryDirectory(prefix="s3-stream-", dir=SCRATCH)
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
        cls.env = dict(CONFIG, VELA_S3_ENDPOINT=f"https://127.0.0.1:{cls.server.server_port}",
                       VELA_S3_CA=str(cls.app / "ca.pem"), HOME=str(cls.app), TMPDIR=str(cls.app),
                       PATH=os.environ["PATH"])

    def setUp(self):
        self.home = self.app / self._testMethodName
        self.home.mkdir()
        self.db = self.home / "db.sqlite"
        self.owner = self.home / "uploads/member"
        self.incoming = self.owner / ".incoming"
        self.server.errors = []
        self.server.paths = []
        self.server.started = Event()
        self.server.resume = Event()
        self.addCleanup(self.server.resume.set)

    def transfer(self, key, *, owner="member", ok=True, **options):
        process = subprocess.run([self.exe, key, self.db, owner], cwd=self.app, env=dict(self.env, **options),
                                 capture_output=True, timeout=15, text=True)
        self.assertEqual(self.server.errors, [])
        self.assertEqual(process.returncode, 0 if ok else 1, process.stderr)
        self.assertNotIn(CONFIG["VELA_S3_SECRET_KEY"], process.stderr)
        if not ok:
            return process.stderr
        self.assertRegex(process.stdout.strip(), r"^[a-f0-9-]{36}$")
        return process.stdout.strip()

    def test_signed_large_import_and_binary_response(self):
        name = self.transfer("private/archive")
        self.assertEqual(self.server.paths, ["/fixture/private/archive"])
        saved = self.owner / name
        self.assertEqual(stat.S_IMODE(saved.stat().st_mode), 0o600)
        self.assertEqual(saved.read_bytes(), CHUNK * 48)
        self.assertFalse(list(self.incoming.iterdir()))
        with patch.dict(os.environ, self.env, clear=True), local_server(self.app, self.exe, self.db) as address:
            with closing(HTTPConnection(*address, timeout=8)) as client:
                client.request("GET", "/?file=" + name)
                reply = client.getresponse()
                self.assertEqual(reply.status, 200)
                self.assertEqual(reply.getheader("Content-Disposition"), "attachment")
                self.assertEqual(reply.getheader("Transfer-Encoding"), "chunked")
                self.assertEqual(reply.read(), CHUNK * 48)
        self.assertEqual((self.owner / self.transfer("zero")).stat().st_size, 0)

    def test_partial_missing_oversize_and_redirects_never_publish(self):
        for key in ("redirect", "partial", "truncated", "oversize", "unframed", "missing"):
            with self.subTest(key=key):
                error = self.transfer(key, ok=False)
                if key == "missing":
                    self.assertIn("Object not found", error)
                self.assertEqual(list(self.incoming.iterdir()), [])
                self.assertEqual(list(self.owner.iterdir()), [self.incoming])
        self.assertNotIn("/fixture/escaped", self.server.paths)

    def test_input_and_tls_checks(self):
        self.transfer("../escape", ok=False)
        self.transfer("secret", owner="../unsafe", ok=False)
        self.transfer("secret", owner="zero", ok=False)
        self.transfer("secret", VELA_S3_CA="relative", ok=False)
        self.transfer("secret", VELA_S3_CA=str(self.app / "untrusted.pem"), ok=False)
        self.assertEqual(self.server.paths, [])

    def test_reject_links_at_each_boundary(self):
        outside = self.home / "outside"
        outside.mkdir()
        for level in (self.home / "uploads", self.owner, self.incoming):
            level.symlink_to(outside, target_is_directory=True)
            self.transfer("secret", ok=False)
            level.unlink()
            level.mkdir()
        self.assertEqual(self.server.paths, [])
        self.assertFalse(list(outside.iterdir()))
        file = "a" * 36
        (outside / file).write_text("private")
        (self.owner / file).symlink_to(outside / file)
        with patch.dict(os.environ, self.env, clear=True), local_server(self.app, self.exe, self.db) as address:
            with closing(HTTPConnection(*address, timeout=8)) as client:
                client.request("GET", "/?file=" + file)
                reply = client.getresponse()
                self.assertEqual(reply.status, 404)
                self.assertNotIn(b"private", reply.read())

    def test_killed_transfer_and_parallel_restart(self):
        with subprocess.Popen([self.exe, "slow", self.db, "member"], cwd=self.app, env=self.env,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE) as child:
            try:
                self.assertTrue(self.server.started.wait(timeout=10))
                staged, = self.incoming.iterdir()
                self.assertTrue(staged.name.endswith(".part"))
                self.assertEqual(list(self.owner.iterdir()), [self.incoming])
                parallel = self.transfer("zero")
                self.assertTrue(staged.exists())
            finally:
                child.kill()
                child.wait(timeout=5)
                self.server.resume.set()
        recovered = self.transfer("retry")
        self.assertFalse(staged.exists())
        self.assertEqual((self.owner / parallel).read_bytes(), b"")
        self.assertEqual((self.owner / recovered).read_bytes(), CHUNK * 48)
        self.assertEqual(sorted(p.name for p in self.owner.iterdir() if p.is_file()), sorted([parallel, recovered]))


if __name__ == "__main__":
    unittest.main()
