"""Exercise the Vela S3 adapter against a private RustFS server over HTTPS."""

from contextlib import closing
from http.client import HTTPSConnection
import json
import os
import secrets
import shutil
import ssl
import subprocess
from urllib.parse import urlsplit

if __package__:
    from . import _live as live
else:
    import _live as live


def create_bucket(home):
    # Use curl's independent signer for test setup only. Read credentials from stdin.
    env = os.environ
    options = 'user = "{}:{}"\n'.format(env["VELA_S3_ACCESS_KEY"], env["VELA_S3_SECRET_KEY"])
    result = subprocess.run(["curl", "--disable", "--config", "-", "--silent", "--noproxy", "*",
                             "--max-time", "10", "--cacert", home / "ca.pem", "--aws-sigv4", "aws:amz:us-east-1:s3",
                             "--request", "PUT", "--data", "", "--output", os.devnull, "--write-out", "%{http_code}",
                             env["VELA_S3_ENDPOINT"] + "/" + env["VELA_S3_BUCKET"]],
                            input=options, capture_output=True, text=True, timeout=15)
    live.require(result.returncode == 0 and result.stdout == "200",
                 f"RustFS bucket creation failed (curl {result.returncode}, HTTP {result.stdout})")


def run():
    rustfs = live.tool("VELA_TEST_RUSTFS")
    modules = ("cloud", "web", "accept", "input", "strings", "support", "validate")
    with live.workspace("storage", *modules) as (home, _):
        certs = home / "certs"
        certs.mkdir()
        shutil.copyfile(home / "server.pem", certs / "rustfs_cert.pem")
        shutil.copyfile(home / "server.key", certs / "rustfs_key.pem")
        data = home / "objects"
        data.mkdir()
        port = live.port()
        endpoint = f"https://127.0.0.1:{port}"
        key, secret = secrets.token_hex(10), secrets.token_hex(20)
        os.environ.update(VELA_S3_ENDPOINT=endpoint, VELA_S3_BUCKET="vela-live", VELA_S3_REGION="us-east-1",
                          VELA_S3_ACCESS_KEY=key, VELA_S3_SECRET_KEY=secret, VELA_S3_CA=str(home / "ca.pem"))
        context = ssl.create_default_context(cafile=home / "ca.pem")

        def request(method, url, body=None, headers=None):
            target = urlsplit(url)
            live.require(target.scheme == "https" and target.netloc == f"127.0.0.1:{port}", "Unexpected S3 origin")
            with closing(HTTPSConnection("127.0.0.1", port, context=context, timeout=5)) as client:
                client.request(method, target.path + ("?" + target.query if target.query else ""), body, headers or {})
                reply = client.getresponse()
                return reply.status, reply.read()

        cmd = [rustfs, "server", "--address", f"127.0.0.1:{port}", "--tls-path", certs,
               "--region", "us-east-1", data]
        with live.server(home, cmd, RUSTFS_CONSOLE_ENABLE="false", RUSTFS_ACCESS_KEY=key,
                         RUSTFS_SECRET_KEY=secret) as process:
            live.wait(lambda: request("GET", endpoint + "/")[0] in (200, 403), "RustFS did not start", process)
            create_bucket(home)
            metadata = json.loads(live.vela(home, "write"))
            live.require(metadata["size"] == len("Café 🌋".encode()) and metadata["last_modified"], "Bad metadata")
            live.vela(home, "read", rejected=True, VELA_S3_SECRET_KEY=secrets.token_hex(20))
            live.vela(home, "read", rejected=True, VELA_S3_CA=str(home / "absent.pem"))
            live.vela(home, "copy")
            spec = json.loads(live.vela(home, "upload"))
            blob = bytes(range(256))
            live.require(request("PUT", spec["url"], blob, spec["headers"])[0] == 200, "Presigned upload failed")
            url = live.vela(home, "download")
            live.require(request("GET", url) == (200, blob), "Presigned download mismatch")
            live.vela(home, "multipart")
            pages = [json.loads(row) for row in live.vela(home, "list").splitlines()]
            keys = [f["key"] for page in pages for f in page["files"]]
            expected = ["docs/archive.bin", "docs/moved.txt", "docs/note.txt", "docs/upload.bin"]
            live.require(len(pages) == 2 and keys == expected, "Invalid listing or continuation")
            live.require(not json.loads(live.vela(home, "cleanup"))["files"], "Undeleted objects")
    live.report("storage", "RustFS", ["TLS", "SigV4", "metadata", "copy", "move", "presigned PUT/GET",
                                     "multipart complete/abort", "byte range", "pagination", "delete"])


if __name__ == "__main__":
    live.main("storage", "RustFS", run)
