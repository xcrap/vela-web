"""Loopback integration of the linked host, view engine, files and sockets."""

import base64
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from http.client import HTTPConnection
from http.cookies import SimpleCookie
import json
from pathlib import Path
import shutil
import socket
import subprocess
import tempfile
import unittest

from build import HERE, ROOT, SCRATCH, compile_app, compiler_environment
from checks import request
from migrations import migrate
from services import prepare
from transport import local_server


class Native(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        SCRATCH.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(prefix="native-web-", dir=SCRATCH)
        cls.addClassCleanup(tmp.cleanup)
        cls.work = Path(tmp.name)
        cls.app = HERE / "starter"
        cls.program = cls.work / "server"
        compile_app(cls.app, cls.program)

    def setUp(self):
        self.database = self.work / self._testMethodName / "local.sqlite3"
        migrate(self.app, self.database)
        prepare(self.database)
        host = local_server(self.app, self.program, self.database, isolated=True)
        self.address = host.__enter__()
        self.addCleanup(host.__exit__, None, None, None)

    def account(self, email):
        cookies = SimpleCookie()
        _, reply = request(self.address, cookies, "GET", "/auth/csrf")
        response, _ = request(self.address, cookies, "POST", "/auth/register",
                              {"email": email, "password": "Synthetic passphrase 01",
                               "_token": json.loads(reply)["csrf"]})
        self.assertEqual(response.status, 201)
        _, reply = request(self.address, cookies, "GET", "/auth/csrf")
        return {"Cookie": cookies.output(header="", sep=";").strip().split(";")[0],
                "X-CSRF-Token": json.loads(reply)["csrf"]}

    def send(self, status, method, path, headers, data=None):
        with closing(HTTPConnection(*self.address, timeout=10)) as client:
            client.request(method, path, data, headers)
            reply = client.getresponse()
            body = reply.read()
            self.assertEqual(reply.status, status, (path, body[:100]))
            return reply.headers, body

    def test_binary_upload_private_download_and_delete(self):
        one = self.account("first@example.test")
        two = self.account("second@example.test")
        path = "/api/files"
        part = b'--sample\r\nContent-Disposition: form-data; name="file"; filename="../../untrusted"\r\n'
        payload = b'\x00\xffbytes\r\n--sample-longer-not-a-delimiter\r\n' + bytes(range(256)) * 70
        body = part + b'Content-Type: application/octet-stream\r\n\r\n' + payload + b'\r\n--sample--\r\n'
        headers = {"Content-Type": "multipart/form-data; boundary=sample"}
        self.send(401, "POST", path, headers, body)
        self.send(403, "POST", path, dict(headers, Cookie=one["Cookie"]), body)
        self.send(400, "POST", path, {**one, **headers}, body[:-5])
        _, text = self.send(201, "POST", path, {**one, **headers}, body)
        key = json.loads(text)["key"]
        self.assertRegex(key, "^[a-f0-9-]{36}$")
        _, listing = self.send(200, "GET", "/account", one)
        self.assertIn(key.encode(), listing)
        self.assertNotIn(b"../../untrusted", listing)
        _, other = self.send(200, "GET", "/account", two)
        self.assertNotIn(key.encode(), other)
        path += "/" + key
        self.send(404, "GET", path, two)
        self.send(404, "DELETE", path, two)
        response, data = self.send(200, "GET", path, one)
        self.assertEqual(response.get_content_type(), "application/octet-stream")
        self.assertEqual(response["Content-Disposition"], "attachment")
        self.assertEqual(data, payload)
        self.send(200, "DELETE", path, one)
        self.send(404, "GET", path, one)

    def test_socket_ping_echo_and_publish(self):
        self.send(400, "GET", "/ws/notes", {})
        with socket.create_connection(self.address, timeout=5) as conn, conn.makefile("rb") as stream:
            key = base64.b64encode(b"the sample nonce").decode()
            conn.sendall((f"GET /ws/notes HTTP/1.1\r\nHost: 127.0.0.1:{self.address[1]}\r\n"
                          "Upgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Version: 13\r\n"
                          f"Sec-WebSocket-Key: {key}\r\n\r\n").encode())
            self.assertIn(b"101 Switching Protocols", stream.readline())
            self.assertIn(b"Sec-WebSocket-Accept: s3pPLMBiTxaQ9kYGzzhZRbK+xOo=",
                          b"".join(iter(stream.readline, b"\r\n")))

            def frame(op, data):
                mask = b"abcd"
                conn.sendall(bytes([op, 128 + len(data)]) + mask +
                             bytes(b ^ mask[i % 4] for i, b in enumerate(data)))

            frame(0x89, b"alive")
            self.assertEqual(stream.read(7), b"\x8a\x05alive")
            frame(1, b"hel")
            frame(0x80, b"lo")
            self.assertEqual(stream.read(7), b"\x81\x05hello")
            response, _ = request(self.address, SimpleCookie(), "POST", "/api/notes", {"title": "New"})
            self.assertEqual(response.status, 201)
            op, length = stream.read(2)
            self.assertEqual(op, 0x81)
            self.assertEqual(json.loads(stream.read(length)), {"event": "created"})
            frame(0x88, b"\x03\xe8")
            self.assertEqual(stream.read(4), b"\x88\x02\x03\xe8")

    def test_query_headers_and_concurrent_request_isolation(self):
        custom = self.work / "custom"
        custom.mkdir()
        for name in ("web.vel", "accept.vel", "input.vel", "strings.vel", "support.vel", "validate.vel"):
            shutil.copyfile(self.app / name, custom / name)
        (custom / "main.vel").write_text('''import web
import json
fn main() {
    request = web.request()
    if request.path == "/preferences" {
        web.setCookie("place", "São; Miguel", 20)?
        web.setCookie("theme", "night", 20)?
        web.send(web.noContent())
        return
    }
    if request.path == "/read" {
        place = web.cookie("place")
        web.send(web.data(200, json.quote(place.value)))
        return
    }
    web.setHeader("X-Worker", web.header("X-Worker"))
    web.setHeader("Content-Length", "0")
    web.setHeader("X-Test", "a\\r\\nUnexpected: 1")
    web.send(web.data(200, json.quote(request.path + "/" + web.query("label"))))
}
''')
        program = custom / "test"
        compile_app(custom, program)
        with local_server(custom, program, self.database, isolated=True) as address:
            cookies = SimpleCookie()
            reply, body = request(address, cookies, "GET", "/preferences")
            self.assertEqual((reply.status, body), (204, ""))
            self.assertEqual(set(cookies), {"place", "theme"})
            reply, body = request(address, cookies, "GET", "/read")
            self.assertEqual(json.loads(body), "São; Miguel")

            def worker(i):
                path = f"/row/{i}?label=A%C3%A7ores+{i}"
                reply, text = request(address, {}, "GET", path, headers={"X-Worker": str(i)})
                self.assertEqual(reply.getheader("X-Worker"), str(i))
                self.assertIsNone(reply.getheader("Unexpected"))
                self.assertEqual(json.loads(text), f"/row/{i}/Açores {i}")
            with ThreadPoolExecutor(max_workers=8) as pool:
                list(pool.map(worker, range(64)))
            reply, _ = request(address, {}, "GET", "/?a=b&a=c")
            self.assertEqual(reply.status, 400)

    def test_build_output_guards(self):
        out = self.work / "app"
        cmd = [ROOT / "vela", "web", "build", self.app, "-o", out]
        for _ in range(2):
            subprocess.run(cmd, check=True, capture_output=True)
        self.assertIn("GET\t/notes/{id}", subprocess.check_output([out, "--routes"], text=True))
        before = self.database.read_bytes()
        with self.assertRaises(ValueError):
            compile_app(self.app, self.database)
        self.assertEqual(self.database.read_bytes(), before)

    def test_templates_and_validation(self):
        app = self.work / "views-test"
        app.mkdir()
        for name in ("template.vel", "fields.vel", "validate.vel"):
            shutil.copyfile(self.app / name, app / name)
        (app / "main.vel").write_text(r'''import template
import validate
fn main() {
    data = "{\"items\":[{\"title\":\"<safe>\"}], \"flag\":true}"
    print(template.render("{{?flag}}{{#items}}{{title}}{{/items}}{{/flag}}", data)?)
    missing = template.render("{{unknown}}", data)
    broken = template.render("{{#items}}{{title}}{{/bad}}", data)
    unsafe = template.view("../other", data)
    print(missing.ok || broken.ok || unsafe.ok)
    print(validate.number("18446744073709551615", 0, 18446744073709551615))
    print(validate.number("18446744073709551616", 0, 18446744073709551615))
    rules = validate.check("{\"age\":5,\"active\":\"true\",\"color\":\"blue\"}")
    rules = validate.integer(rules, "age", 18, 90)
    rules = validate.boolean(rules, "active")
    rules = validate.choice(rules, "color", "[\"red\",\"blue\"]")
    rules = validate.confirmed(rules, "password", "confirmation")
    print(validate.errors(rules))
}
''')
        lines = subprocess.check_output([ROOT / "vela", "run", app / "main.vel"],
                                        text=True, env=compiler_environment()).splitlines()
        self.assertEqual(lines[:4], ["&lt;safe&gt;", "false", "true", "false"])
        errors = json.loads(lines[4])["errors"]
        self.assertEqual([e["field"] for e in errors], ["age", "active", "confirmation"])


if __name__ == "__main__":
    unittest.main()
