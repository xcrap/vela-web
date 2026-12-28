"""HTTP test DSL regression cases against a loopback-only fixture."""

from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from threading import Thread
import unittest

from checks import check, request, run_cases


class Fixture(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def serve(self):
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        self.server.calls.append((self.command, self.path, self.headers, body))
        headers = {"Content-Type": "application/json; charset=utf-8", "X-Test": "yes"}
        status = 200
        data = {"rows": [{"id": 7, "name": "a ?/β", "enabled": True}], "empty": None}
        if self.path in ("/go", "/again", "/away", "/network", "/loop"):
            status, headers["Location"] = {
                "/go": (303, "/done"), "/again": (307, "/done"), "/loop": (302, "/loop"),
                "/away": (302, "https://example.invalid/"), "/network": (302, "//example.invalid/"),
            }[self.path]
            headers["Set-Cookie"] = "example=session; HttpOnly; Path=/"
        elif self.path == "/done":
            data = {"cookie": self.headers.get("Cookie"), "method": self.command}
            headers["Set-Cookie"] = "example=; Max-Age=0; Path=/"
        elif self.path == "/binary":
            headers["Content-Type"] = "application/octet-stream"
            data = b"\x00\xff"
        if not isinstance(data, bytes):
            data = json.dumps(data).encode()
        self.send_response(status)
        for key, value in headers.items():
            self.send_header(key, value)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    do_GET = do_POST = serve


class Cases(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Fixture)
        cls.addClassCleanup(cls.server.server_close)
        Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.addClassCleanup(cls.server.shutdown)

    def setUp(self):
        self.server.calls = []
        self.saved = {}
        self.cookies = SimpleCookie()

    def case(self, path="/data", method="GET", status=200, **fields):
        check(self.server.server_address, self.cookies,
              dict(method=method, path=path, status=status, **fields), self.saved)

    def test_explicit_json_null(self):
        self.case(method="POST", body=None)
        _, _, headers, payload = self.server.calls[-1]
        self.assertEqual(payload, b"null")
        self.assertEqual(headers["Content-Type"], "application/json")
        self.case(method="POST")
        self.assertEqual(self.server.calls[-1][-1], b"")

    def test_json_assertions_and_capture(self):
        self.case(jsonPath={"rows.0.enabled": True, "empty": None}, jsonCount={"$": 2, "rows": 1},
                  jsonMissing=["rows.0.password", "rows.1"], save={"id": "rows.0.id", "name": "rows.0.name"},
                  expectHeaders={"x-test": "yes", "Content-Type": True, "X-Absent": False},
                  contains=["rows", "enabled"], notContains=["private", "secret"])
        self.case("/member/{{id}}?name={{name}}")
        self.assertEqual(self.server.calls[-1][1], "/member/7?name=a%20%3F%2F%CE%B2")

    def test_failures_do_not_save(self):
        for fields, reason in [
            ({"jsonPath": {"rows.0.enabled": 1}}, "unexpected JSON"),
            ({"jsonPath": {"unknown": None}}, "missing JSON"),
            ({"jsonMissing": ["empty"]}, "unexpected JSON path"),
            ({"jsonCount": {"rows": 2}}, "expected 2"),
            ({"expectHeaders": {"X-Test": False}}, "response header"),
            ({"notContains": "enabled"}, "notContains"),
            ({"contains": "password"}, "contains"),
            ({"status": 201}, "expected 201, got 200"),
        ]:
            with self.subTest(fields=fields), self.assertRaisesRegex(ValueError, reason):
                self.case(save={"captured": "rows.0.id"}, **fields)
        with self.assertRaisesRegex(ValueError, "cannot save"):
            self.case(save={"id": "rows.0.id", "invalid": "rows.1"})
        self.assertEqual(self.saved, {})

    def test_binary_and_multipart(self):
        self.case("/binary", base64="AP8=")
        with self.assertRaisesRegex(ValueError, "binary"):
            self.case("/binary", base64="AA==")
        self.case(method="POST", multipart={
            "caption": "vela-fixture", "file": {"filename": "blob.bin", "base64": "AP8="},
            "other": {"filename": "note.txt", "type": "text/plain", "text": "Olá"},
        })
        _, _, headers, body = self.server.calls[-1]
        self.assertTrue(headers["Content-Type"].startswith("multipart/form-data; boundary="))
        self.assertIn(b'filename="blob.bin"', body)
        self.assertIn(b"\r\n\r\n\x00\xff\r\n", body)
        self.assertIn("Olá".encode(), body)

    def test_redirects_and_cookies(self):
        for source, method in (("/go", "GET"), ("/again", "POST")):
            self.case(source, method="POST", body={"value": 1}, follow=True, location="/done",
                      json={"method": method, "cookie": "example=session"})
            self.assertNotIn("example", self.cookies)
            self.assertEqual(self.server.calls[-1][3], b"" if method == "GET" else b'{"value": 1}')
        for source in ("/away", "/network"):
            with self.assertRaisesRegex(ValueError, "local path"):
                self.case(source, follow=True)
        self.assertEqual(len(self.server.calls), 6)
        with self.assertRaisesRegex(ValueError, "five redirects"):
            self.case("/loop", follow=True)

    def test_invalid_fixtures_never_sent(self):
        for values in [
            {"path": "/{{missing}}"}, {"path": "//example.invalid/"}, {"path": "/a\r\nb"},
            {"unsupported": True}, {"follow": "false"}, {"headers": []},
            {"multipart": {}, "body": {}},
            {"multipart": {"file": {"filename": 'bad"\r\n', "text": "test"}}},
            {"multipart": {"file": {"filename": "file.bin", "base64": "?"}}},
        ]:
            with self.subTest(values=values), self.assertRaises(ValueError):
                self.case(**values)
        self.assertEqual(self.server.calls, [])

    def test_session_switches_and_types(self):
        run_cases(self.server.server_address, [
            {"method": "GET", "path": "/go", "session": "user", "status": 303,
             "expectCookies": {"example": "session"}},
            {"method": "GET", "path": "/done", "session": "guest", "status": 200,
             "expectCookies": {"example": False}, "jsonTypes": {"cookie": "null"}},
            {"method": "GET", "path": "/done", "session": "user", "status": 200,
             "expectCookies": {"example": False}, "jsonPath": {"cookie": "example=session"}},
        ])
        self.case(jsonTypes={"rows": "array", "rows.0.enabled": "boolean", "rows.0.id": "number"})
        for fields in ({"jsonTypes": {"rows.0.enabled": "integer"}}, {"jsonTypes": {"absent": "null"}},
                       {"containsInOrder": ["enabled", "rows"]}, {"expectCookies": {"missing": True}},
                       {"head": {"title": "not HTML"}}, {"form": {"title": 1}}, {"form": {}, "body": {}}):
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                self.case(**fields)

    def test_database_conditions_require_real_columns(self):
        import sqlite3
        from contextlib import closing
        from pathlib import Path
        import tempfile
        from fixture_assertions import database

        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "data.sqlite3"
            with closing(sqlite3.connect(path)) as db, db:
                db.execute("CREATE TABLE notes (id INTEGER, body TEXT)")
                db.execute("INSERT INTO notes VALUES(1, NULL)")
            database(path, [{"table": "notes", "where": {"body": None}, "exists": True}])
            for bad in ({"table": "other", "count": 0}, {"table": "notes", "where": {"no": 1}, "exists": False},
                        {"table": "notes", "count": True}, {"table": "notes", "count": 1, "exists": True},
                        {"table": "notes", "where": {"id": 2**64}, "count": 0}):
                with self.subTest(bad=bad), self.assertRaises(ValueError):
                    database(path, [bad])

    def test_original_request_helper(self):
        response, text = request(self.server.server_address, self.cookies, "POST", "/data", {"item": 1}, {"X-A": "a"})
        self.assertEqual(response.status, 200)
        self.assertIsInstance(text, str)
        self.assertEqual(self.server.calls[0][2]["X-A"], "a")
        self.assertEqual(json.loads(self.server.calls[0][-1]), {"item": 1})


if __name__ == "__main__":
    unittest.main()
