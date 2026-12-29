"""Private S3 interoperability fixture. No application credentials or remote servers."""

from contextlib import closing
from hashlib import sha256
import hmac
import json
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
from threading import Thread
import unittest
from unittest.mock import patch
from urllib.parse import parse_qsl, quote, urlsplit

from build import compile_app
from transport import local_server

HERE = Path(__file__).resolve().parent
SCRATCH = HERE.parents[1] / ".build"
CONFIG = {"VELA_ENV": "testing", "VELA_S3_ACCESS_KEY": "test-key", "VELA_S3_SECRET_KEY": "test-secret",
          "VELA_S3_SESSION_TOKEN": "fixture/temporary+token=", "VELA_S3_BUCKET": "fixture",
          "VELA_S3_REGION": "us-east-1", "VELA_WORKERS": "1"}

SOURCE = r'''import cloud
import web

fn reject(outcome: Result) {
    if outcome.ok { fail("Unexpected successful storage request") }
}

fn main() {
    req = web.request()
    if req.method == "POST" {
        cloud.save("private/attachment", "file")?
        web.send(web.noContent())
        return
    }
    if req.method == "GET" {
        web.send(cloud.download("private/attachment"))
        return
    }
    if arg(1) == "--multipart" {
        key = arg(2)
        upload = cloud.initiate(key)?
        print(upload)
        first = heap(5242880)
        for i in 0..5242880 { first[i] = 65 }
        a = cloud.putPart(key, upload, 1, first)?
        print(a)
        last = [0, 254, 17, 255]
        b = cloud.putPart(key, upload, 2, last)?
        print(b)
        print(cloud.complete(key, upload, "[" + a + "," + b + "]")?)
        if cloud.exists(key)? != "true" { fail("Missing multipart object") }
        return
    }
    if arg(1) == "--cancel" {
        key = arg(2)
        print(cloud.abortUpload(key, cloud.initiate(key)?)?)
        return
    }
    if arg(1) == "--init" {
        print(cloud.initiate(arg(2))?)
        return
    }
    if arg(1) == "--finish" {
        print(cloud.complete(arg(2), arg(3), arg(4))?)
        return
    }
    if arg(1) == "--part" {
        part = [1, 2, 3]
        print(cloud.putPart(arg(2), arg(3), 1, part)?)
        return
    }
    if arg(1) == "--invalid-parts" {
        part = [1, 2, 3]
        large = heap(8388609)
        empty = bytes(0)
        reject(cloud.initiate("../bad"))
        reject(cloud.abortUpload("ok", ""))
        reject(cloud.putPart("ok", "demo", 0, part))
        reject(cloud.putPart("ok", "demo", 10001, part))
        reject(cloud.putPart("ok", "demo", 1, empty))
        reject(cloud.putPart("ok", "demo", 1, large))
        reject(cloud.putPart("ok", "header\ninjection", 1, part))
        return
    }
    if arg(1) != "" {
        print(cloud.get(arg(1))?)
        return
    }
    key = "private/note.txt"
    print(cloud.exists(key)?)
    print(cloud.put(key, "Café 🐋")?)
    print(cloud.exists(key)?)
    print(cloud.get(key)?)
    print(cloud.delete(key)?)
    print(cloud.exists(key)?)
    reject(cloud.get(key))
    binary = [0, 254, 17, 255]
    cloud.putBytes("blob", binary)?
    reject(cloud.get("blob"))
    empty = bytes(0)
    cloud.putBytes("empty", empty)?
    if cloud.get("empty")? != "" { fail("Expected an empty object") }
    small = [19, 20]
    reject(cloud.fetch("blob", mut small))
    if small[0] != 19 { fail("Buffer was partially overwritten") }
    out = bytes(4)
    if cloud.fetch("blob", mut out)? != "4" { fail("Wrong byte count") }
    for i in 0..4 {
        if out[i] != binary[i] { fail("Binary mismatch") }
    }
    large = heap(2097153)
    reject(cloud.putBytes("large", large))
}
'''


def verify(request, body):
    """Check method, path, headers and the payload independently of libcurl."""
    def require(condition, detail):
        if not condition:
            raise ValueError(detail)

    headers = request.headers
    digest = sha256(body).hexdigest()
    require(headers["x-amz-content-sha256"] == digest, "Body digest mismatch")
    temporary = request.path != "/fixture/long-term"
    expected = CONFIG["VELA_S3_SESSION_TOKEN"] if temporary else None
    require(headers["x-amz-security-token"] == expected, "Unexpected session token")
    date = headers["x-amz-date"]
    scope = f"{date[:8]}/us-east-1/s3/aws4_request"
    match = re.fullmatch(r"AWS4-HMAC-SHA256 Credential=test-key/([^,]+), SignedHeaders=([^,]+), Signature=([a-f0-9]{64})",
                         headers["authorization"])
    require(match and match[1] == scope, "Unexpected signing scope")
    signed = match[2].split(";")
    require(signed == sorted(signed), "Signed headers out of order")
    required = {"host", "x-amz-date", "x-amz-content-sha256"}
    if headers["content-type"]:
        required.add("content-type")
    if temporary:
        required.add("x-amz-security-token")
    required.update(key.lower() for key in headers if key.lower().startswith("x-amz-server-side-encryption"))
    require(required <= set(signed), "Missing signed header")
    canonical_headers = "".join(f"{key}:{headers[key].strip()}\n" for key in signed)
    parsed = urlsplit(request.path)
    pairs = parse_qsl(parsed.query, keep_blank_values=True)
    query = "&".join(quote(k, safe="-_.~") + "=" + quote(v, safe="-_.~") for k, v in sorted(pairs))
    require(parsed.query == query, "Query must use canonical percent encoding")
    canonical = "\n".join([request.command, parsed.path, query, canonical_headers, match[2], digest])
    message = "\n".join(["AWS4-HMAC-SHA256", date, scope, sha256(canonical.encode()).hexdigest()])
    key = ("AWS4" + CONFIG["VELA_S3_SECRET_KEY"]).encode()
    for component in scope.split("/"):
        key = hmac.digest(key, component.encode(), "sha256")
    signature = hmac.digest(key, message.encode(), "sha256").hex()
    require(hmac.compare_digest(match[3], signature), "Request signature mismatch")


UPLOAD_ID = "fixture+/=...&x=3"
NS = 'xmlns="http://s3.amazonaws.com/doc/2006-03-01/"'


class Fixture(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def multipart(self, body):
        url = urlsplit(self.path)
        key = url.path.split("/", 2)[2]
        query = dict(parse_qsl(url.query, keep_blank_values=True))
        self.server.transfers.append((self.command, key, query, body, self.headers["content-type"]))
        if self.command == "POST" and query == {"uploads": ""}:
            fields = f"<Bucket>fixture</Bucket><Key>{key}</Key><UploadId>fixture+/=...&amp;x=3</UploadId>"
            if key == "duplicate":
                fields += "<UploadId>another</UploadId>"
            if key == "mismatch":
                fields = fields.replace("mismatch", "different")
            xml = f"<InitiateMultipartUploadResult {NS}>{fields}</InitiateMultipartUploadResult>"
            if self.headers.get("content-length") != "0":
                return 411, b"", None
            if key == "truncated":
                xml = xml[:-4]
            if key == "encoding":
                xml = '<?xml version="1.0" encoding="UTF-7"?>' + xml
            if key == "doctype":
                xml = '<!DOCTYPE x [<!ENTITY fixture "test">]>' + xml
            if key == "nested":
                xml = xml.replace("<Key>nested", "<Key><Extra>nested</Extra>")
            if key == "huge":
                xml = " " * 131073 + xml
            return 200, xml.encode(), None
        if query.get("uploadId") != UPLOAD_ID:
            return 400, b"", None
        if self.command == "PUT":
            number = query["partNumber"]
            tag = None if key == "missing" else f'"part-{number}"'
            return 200, b"", tag
        if self.command == "DELETE":
            return 204, b"", None
        if self.command == "POST":
            if key == "embedded":
                return 200, b"  <Error><Code>InvalidPart</Code></Error>", None
            self.server.objects[url.path] = b"".join(item[3] for item in self.server.transfers if item[0] == "PUT")
            xml = f'  <?xml version="1.0" encoding="UTF-8"?><CompleteMultipartUploadResult {NS}><Bucket>fixture</Bucket>' \
                  f'<Key>{key}</Key><ETag>&quot;joined-2&quot;</ETag></CompleteMultipartUploadResult>'
            return 200, xml.encode(), None
        return 400, b"", None

    def serve(self):
        body = self.rfile.read(int(self.headers.get("content-length", "0")))
        self.server.paths.append(self.path)
        self.server.encryption.append((self.command, self.path,
            {k.lower(): v for k, v in self.headers.items() if k.lower().startswith("x-amz-server-side-encryption")}))
        try:
            verify(self, body)
        except Exception as exc:
            self.server.errors.append(repr(exc))
            self.send_error(403)
            return
        objects = self.server.objects
        status, content, tag = 200, b"", None
        if "?" in self.path:
            status, content, tag = self.multipart(body)
        elif self.path == "/fixture/redirect":
            status = 307
        elif self.path == "/fixture/large":
            content = b"x" * (2097152 + 1)
        elif self.command == "PUT":
            objects[self.path] = body
        elif self.command == "DELETE":
            objects.pop(self.path, None)
            status = 204
        elif self.path not in objects:
            status = 404
        else:
            content = objects[self.path]
        self.send_response(status)
        if tag:
            self.send_header("ETag", tag)
            if self.path.startswith("/fixture/repeated?"):
                self.send_header("ETag", '"extra"')
        if status == 307:
            self.send_header("Location", "/fixture/other")
        if self.path != "/fixture/large":
            self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(content)

    do_GET = do_PUT = do_POST = do_DELETE = do_HEAD = serve


class Cloud(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        SCRATCH.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(prefix="s3-", dir=SCRATCH)
        cls.addClassCleanup(tmp.cleanup)
        cls.base = Path(tmp.name)
        cls.exe = cls.base / "fixture"
        for name in ("web.vel", "accept.vel", "input.vel", "strings.vel", "support.vel", "cloud.vel", "validate.vel"):
            shutil.copyfile(HERE / "starter" / name, cls.base / name)
        (cls.base / "main.vel").write_text(SOURCE)
        compile_app(cls.base, cls.exe)
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Fixture)
        cls.addClassCleanup(cls.server.server_close)
        Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.addClassCleanup(cls.server.shutdown)
        cls.env = dict(CONFIG, VELA_S3_ENDPOINT=f"http://127.0.0.1:{cls.server.server_port}",
                       HOME=tmp.name, TMPDIR=tmp.name, PATH=os.environ["PATH"])

    def setUp(self):
        self.server.objects = {}
        self.server.paths = []
        self.server.errors = []
        self.server.transfers = []
        self.server.encryption = []

    def invoke(self, *args, ok=False, **options):
        result = subprocess.run([self.exe, *args], env=dict(self.env, **options), cwd=self.base,
                                capture_output=True, timeout=15, text=True)
        self.assertEqual(self.server.errors, [])
        self.assertEqual(result.returncode, 0 if ok else 1, result.stderr)
        self.assertNotIn(CONFIG["VELA_S3_SECRET_KEY"], result.stderr)
        return result.stdout if ok else result.stderr

    def test_signed_operations(self):
        self.assertEqual(self.invoke(ok=True).splitlines(),
                         ["false", "private/note.txt", "true", "Café 🐋", "private/note.txt", "false"])
        self.assertEqual(self.server.objects, {"/fixture/blob": bytes([0, 254, 17, 255]), "/fixture/empty": b""})

    def test_encryption_headers_only_on_destination_writes(self):
        self.invoke(ok=True, VELA_S3_SSE="AES256")
        fields = {"x-amz-server-side-encryption": "AES256"}
        self.assertEqual(sum(method == "PUT" for method, _, _ in self.server.encryption), 3)
        for method, path, headers in self.server.encryption:
            self.assertEqual(headers, fields if method == "PUT" else {}, (method, path))

    def test_multipart_encryption_only_on_initiation(self):
        self.invoke("--multipart", "reports/a", ok=True, VELA_S3_SSE="aws:kms",
                    VELA_S3_KMS_KEY_ID="alias/archive", VELA_S3_BUCKET_KEY_ENABLED="true")
        self.assertEqual([method for method, _, _ in self.server.encryption],
                         ["POST", "PUT", "PUT", "POST", "HEAD"])
        self.assertEqual([headers for _, _, headers in self.server.encryption], [
            {"x-amz-server-side-encryption": "aws:kms",
             "x-amz-server-side-encryption-aws-kms-key-id": "alias/archive",
             "x-amz-server-side-encryption-bucket-key-enabled": "true"}, {}, {}, {}, {}])

    def test_invalid_encryption_is_rejected_locally(self):
        for args in ({"VELA_S3_SSE": "unknown"}, {"VELA_S3_KMS_KEY_ID": "alias/name"},
                     {"VELA_S3_SSE": "AES256", "VELA_S3_KMS_KEY_ID": "alias/name"},
                     {"VELA_S3_SSE": "aws:kms", "VELA_S3_KMS_KEY_ID": "bad\nname"},
                     {"VELA_S3_SSE": "aws:kms", "VELA_S3_BUCKET_KEY_ENABLED": "yes"},
                     {"VELA_S3_SSE": "aws:kms:dsse", "VELA_S3_BUCKET_KEY_ENABLED": "true"}):
            self.assertIn("Invalid VELA_S3", self.invoke("test", **args))
        self.assertEqual(self.server.paths, [])

    def test_credentials_without_token(self):
        self.server.objects["/fixture/long-term"] = b"ok"
        self.assertEqual(self.invoke("long-term", ok=True, VELA_S3_SESSION_TOKEN=""), "ok\n")

    def test_local_rejections(self):
        for key in ("../escape", "/absolute", "a//b", "abc?query", "x/%2e", "x/.", "x\n"):
            self.assertIn("Invalid object key", self.invoke(key))
        for bad in ({"VELA_S3_SECRET_KEY": ""}, {"VELA_ENV": "production"},
                    {"VELA_S3_BUCKET": "../other"}, {"VELA_S3_SESSION_TOKEN": "a\r\nb"}):
            self.assertIn("Invalid VELA_S3", self.invoke("test", **bad))
        self.assertEqual(self.server.paths, [])

    def test_bounded_and_no_redirects(self):
        for key in ("redirect", "large"):
            self.assertIn("storage request failed", self.invoke(key))
        self.assertEqual(self.server.paths, ["/fixture/redirect", "/fixture/large"])

    def test_signed_multipart_binary_and_completion(self):
        key = "private/archive.bin"
        output = self.invoke("--multipart", key, ok=True).splitlines()
        self.assertEqual((output[0], output[-1]), (UPLOAD_ID, key))
        self.assertEqual(json.loads(output[1]), {"part": 1, "size": 5242880, "etag": '"part-1"'})
        self.assertEqual(json.loads(output[2]), {"part": 2, "size": 4, "etag": '"part-2"'})
        start, first, last, complete = self.server.transfers
        self.assertEqual(start[:4], ("POST", key, {"uploads": ""}, b""))
        self.assertEqual(first[:4], ("PUT", key, {"uploadId": UPLOAD_ID, "partNumber": "1"}, b"A" * 5242880))
        self.assertEqual(last[:4], ("PUT", key, {"uploadId": UPLOAD_ID, "partNumber": "2"}, bytes([0,254,17,255])))
        xml = f'<CompleteMultipartUpload {NS}><Part><ETag>"part-1"</ETag><PartNumber>1</PartNumber></Part>' \
              '<Part><ETag>"part-2"</ETag><PartNumber>2</PartNumber></Part></CompleteMultipartUpload>'
        self.assertEqual(complete, ("POST", key, {"uploadId": UPLOAD_ID}, xml.encode(), "application/xml"))

    def test_multipart_abort(self):
        self.assertEqual(self.invoke("--cancel", "archive", ok=True), "archive\n")
        self.assertEqual(self.server.transfers[-1][:4], ("DELETE", "archive", {"uploadId": UPLOAD_ID}, b""))

    def test_multipart_rejects_bad_provider_results(self):
        for key in ("doctype", "duplicate", "encoding", "mismatch", "nested", "huge", "truncated"):
            with self.subTest(key=key):
                self.assertIn("Invalid multipart storage response", self.invoke("--init", key))
        for key in ("missing", "repeated"):
            self.assertIn("missing ETag", self.invoke("--part", key, UPLOAD_ID))
        receipt = {"part": 1, "size": 1, "etag": '"part-1"'}
        self.assertIn("Invalid multipart storage response",
                      self.invoke("--finish", "embedded", UPLOAD_ID, json.dumps([receipt])))

    def test_multipart_rejects_invalid_parts_before_transfer(self):
        self.invoke("--invalid-parts", ok=True)
        a = {"part": 1, "size": 5242880, "etag": '"part-1"'}
        b = dict(a, part=2, size=1, etag='"part-2"')
        for bad in ([], {}, [a, a], [b, a], [dict(a, size=1), b], [dict(a, part=True)],
                    [dict(a, size=1.5)], [dict(a, extra="ignored")], [dict(a, etag='"</ETag>"')], [dict(a, size=8388609)]):
            self.assertIn("Invalid part receipts", self.invoke("--finish", "ok", UPLOAD_ID, json.dumps(bad)))
        self.assertEqual(self.server.paths, [])

    def test_upload_and_download(self):
        with patch.dict(os.environ, self.env, clear=True), local_server(self.base, self.exe, self.base / "db") as address:
            payload = b"\xff\x01\x00upload"
            body = (b'--form\r\nContent-Disposition: form-data; name="file"; filename="note.bin"\r\n'
                    b'Content-Type: application/octet-stream\r\n\r\n' + payload + b'\r\n--form--\r\n')
            with closing(HTTPConnection(*address, timeout=10)) as client:
                client.request("POST", "/save", body, {"Content-Type": "multipart/form-data; boundary=form"})
                self.assertEqual(client.getresponse().status, 204, self.server.errors)
            self.assertEqual(self.server.objects["/fixture/private/attachment"], payload)
            with closing(HTTPConnection(*address, timeout=10)) as client:
                client.request("GET", "/file")
                result = client.getresponse()
                self.assertEqual(result.getheader("Content-Disposition"), "attachment")
                self.assertEqual(result.read(), payload)
            self.assertEqual(self.server.errors, [])


if __name__ == "__main__":
    unittest.main()
