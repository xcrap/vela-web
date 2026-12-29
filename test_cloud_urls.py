"""Private, bucket-scoped GET/PUT signatures and HEAD metadata over TLS."""

from hashlib import sha256
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
from threading import Thread
import unittest
from urllib.parse import parse_qsl, quote, urlsplit

from build import HERE, SCRATCH, compile_app
from test_cloud import CONFIG, verify
from test_services_production import certificates


PROGRAM = '''import cloud

fn main() {
    op = arg(1)
    key = arg(2)
    if op == "get" { print(cloud.temporaryUrl(key, 300)?) }
    if op == "attachment" { print(cloud.temporaryDownloadUrl(key, arg(3), arg(4), 604800)?) }
    if op == "put" { print(cloud.temporaryUploadUrl(key, 60)?) }
    if op == "typed" { print(cloud.temporaryUploadUrlWithType(key, arg(3), 60)?) }
    if op == "zero" { print(cloud.temporaryUrl(key, 0)?) }
    if op == "expired" { print(cloud.temporaryUploadUrl(key, 604801)?) }
    if op == "head" { print(cloud.metadata(key)?) }
    if op == "size" { print(cloud.size(key)?) }
    if op == "mime" { print(cloud.mimeType(key)?) }
    if op == "date" { print(cloud.lastModified(key)?) }
}
'''


class Metadata(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_HEAD(self):
        try:
            verify(self, b"")
        except Exception as error:
            self.server.errors.append(str(error))
            self.send_error(403)
            return
        self.server.paths.append(self.path)
        self.send_response(404 if self.path.endswith("/missing") else 200)
        if not self.path.endswith("/unknown"):
            self.send_header("Content-Length", str(5 * 1024**3))
        if not self.path.endswith("/bare"):
            self.send_header("Content-Type", "text/csv; charset=utf-8")
            self.send_header("ETag", '"archive"')
            self.send_header("Last-Modified", "Tue, 15 Nov 1994 12:45:26 GMT")
        if self.path.endswith("/duplicate"):
            self.send_header("Content-Type", "image/png")
        self.end_headers()


class ObjectLinks(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        SCRATCH.mkdir(exist_ok=True)
        work = tempfile.TemporaryDirectory(prefix="s3-links-", dir=SCRATCH)
        cls.addClassCleanup(work.cleanup)
        cls.app = Path(work.name)
        cls.exe = cls.app / "server"
        for name in ("web.vel", "accept.vel", "input.vel", "strings.vel", "support.vel", "cloud.vel", "validate.vel"):
            shutil.copyfile(HERE / "starter" / name, cls.app / name)
        (cls.app / "main.vel").write_text(PROGRAM)
        compile_app(cls.app, cls.exe)
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Metadata)
        cls.addClassCleanup(cls.server.server_close)
        cls.server.socket = certificates(cls.app).wrap_socket(cls.server.socket, server_side=True)
        Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.addClassCleanup(cls.server.shutdown)
        cls.endpoint = f"https://127.0.0.1:{cls.server.server_port}"
        cls.env = dict(CONFIG, VELA_S3_ENDPOINT=cls.endpoint, VELA_S3_CA=str(cls.app / "ca.pem"),
                       HOME=str(cls.app), TMPDIR=str(cls.app), PATH=os.environ["PATH"])

    def setUp(self):
        self.server.paths = []
        self.server.errors = []

    def invoke(self, *args, ok=True, **options):
        process = subprocess.run([self.exe, *args], env=dict(self.env, **options), cwd=self.app,
                                 capture_output=True, timeout=12, text=True)
        self.assertEqual(self.server.errors, [])
        self.assertEqual(process.returncode, 0 if ok else 1, process.stderr)
        output = process.stdout if ok else process.stderr
        self.assertNotIn(CONFIG["VELA_S3_SECRET_KEY"], output)
        return output.strip()

    def check_url(self, url, method, seconds, *, content_type=None, session=True, extra=None):
        parsed = urlsplit(url)
        self.assertEqual(parsed.scheme + "://" + parsed.netloc, self.endpoint)
        self.assertEqual(parsed.path, "/fixture/docs/file.txt")
        pairs = parse_qsl(parsed.query, strict_parsing=True)
        fields = dict(pairs)
        self.assertEqual(len(fields), len(pairs))
        sign = fields.pop("X-Amz-Signature")
        self.assertEqual(fields["X-Amz-Algorithm"], "AWS4-HMAC-SHA256")
        self.assertEqual(fields["X-Amz-Expires"], str(seconds))
        self.assertEqual(fields.get("X-Amz-Security-Token"), CONFIG["VELA_S3_SESSION_TOKEN"] if session else None)
        date = fields["X-Amz-Date"]
        self.assertRegex(date, r"^\d{8}T\d{6}Z$")
        scope = f"{date[:8]}/us-east-1/s3/aws4_request"
        self.assertEqual(fields["X-Amz-Credential"], "test-key/" + scope)
        headers = {"host": parsed.netloc, **(extra or {})}
        if content_type:
            headers["content-type"] = content_type
        names = ";".join(sorted(headers))
        self.assertEqual(fields["X-Amz-SignedHeaders"], names)
        query = "&".join(key + "=" + quote(value, safe="") for key, value in sorted(fields.items()))
        self.assertEqual(parsed.query, query + "&X-Amz-Signature=" + sign)
        lines = "".join(f"{key}:{headers[key]}\n" for key in sorted(headers))
        canonical = "\n".join([method, parsed.path, query, lines, names, "UNSIGNED-PAYLOAD"])
        message = "\n".join(["AWS4-HMAC-SHA256", date, scope, sha256(canonical.encode()).hexdigest()])
        key = ("AWS4" + CONFIG["VELA_S3_SECRET_KEY"]).encode()
        for component in scope.split("/"):
            key = hmac.digest(key, component.encode(), "sha256")
        self.assertEqual(sign, hmac.digest(key, message.encode(), "sha256").hex())
        self.assertEqual(self.server.paths, [])
        return fields

    def test_temporary_downloads(self):
        self.check_url(self.invoke("get", "docs/file.txt"), "GET", 300)
        url = self.invoke("attachment", "docs/file.txt", "My Notes.txt", "text/plain", VELA_S3_SESSION_TOKEN="")
        fields = self.check_url(url, "GET", 604800, session=False)
        self.assertEqual(fields["response-content-disposition"], 'attachment; filename="My Notes.txt"')
        self.assertEqual(fields["response-content-type"], "text/plain")

    def test_temporary_uploads(self):
        plain = json.loads(self.invoke("put", "docs/file.txt"))
        self.assertEqual(plain["headers"], {})
        self.check_url(plain["url"], "PUT", 60)
        typed = json.loads(self.invoke("typed", "docs/file.txt", "application/pdf"))
        self.assertEqual(typed["headers"], {"Content-Type": "application/pdf"})
        self.check_url(typed["url"], "PUT", 60, content_type="application/pdf")

    def test_required_encryption_headers_in_upload_only(self):
        config = {"VELA_S3_SSE": "aws:kms", "VELA_S3_KMS_KEY_ID": "alias/locked",
                  "VELA_S3_BUCKET_KEY_ENABLED": "false"}
        spec = json.loads(self.invoke("typed", "docs/file.txt", "text/plain", **config))
        expected = {"x-amz-server-side-encryption": "aws:kms",
                    "x-amz-server-side-encryption-aws-kms-key-id": "alias/locked",
                    "x-amz-server-side-encryption-bucket-key-enabled": "false"}
        self.assertEqual(spec["headers"], {"Content-Type": "text/plain", **expected})
        self.check_url(spec["url"], "PUT", 60, content_type="text/plain", extra=expected)
        self.check_url(self.invoke("get", "docs/file.txt", **config), "GET", 300)

    def test_invalid_inputs(self):
        for args in (("get", "../escape"), ("zero", "ok"), ("expired", "ok"),
                     ("typed", "ok", "text/plain\ninjected"), ("typed", "ok", ""),
                     ("attachment", "ok", '../notes', "text/plain"),
                     ("attachment", "ok", 'abc".pdf', "application/pdf")):
            self.invoke(*args, ok=False)
        self.assertEqual(self.server.paths, [])

    def test_signed_metadata(self):
        fields = json.loads(self.invoke("head", "archive"))
        self.assertEqual(fields, {"size": 5368709120, "etag": '"archive"', "content_type": "text/csv",
                                  "last_modified": 784903526})
        self.assertEqual(self.server.paths, ["/fixture/archive"])
        self.assertEqual(self.invoke("size", "archive"), "5368709120")
        self.assertEqual(self.invoke("mime", "archive"), "text/csv")
        self.assertEqual(self.invoke("date", "archive"), "784903526")
        self.assertEqual(json.loads(self.invoke("head", "bare")), {"size": 5368709120})
        self.invoke("mime", "bare", ok=False)
        for key in ("missing", "unknown", "duplicate"):
            self.invoke("head", key, ok=False)


if __name__ == "__main__":
    unittest.main()
