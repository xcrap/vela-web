"""Cross-origin browser requests through a compiled release and its private socket."""

from base64 import b64encode
from contextlib import closing, contextmanager
from hashlib import sha256
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import select
import selectors
import shutil
import sqlite3
import subprocess
import tempfile
import unittest

from build import HERE, SCRATCH
from migrations import migrate
import openapi
import release
from test_release import Connection
from transport import local_server

SITE, APP = "https://reader.test:8443", "https://notes.test"
HEAD_SITE = "https://monitor.example.test"
TOKEN = "vxt_" + "a" * 64
RULES = {
    "GET /api/notes": {"origins": [SITE], "headers": ["x-client"]},
    "HEAD /api/notes": {"origins": [HEAD_SITE], "headers": []},
    "GET /api/notes/export": {"origins": [SITE], "headers": []},
    "POST /api/notes": {"origins": [SITE], "headers": ["authorization", "content-type"]},
}


class Cors(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        SCRATCH.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(prefix="cors-", dir=SCRATCH)
        cls.addClassCleanup(tmp.cleanup)
        cls.root = Path(tmp.name)
        cls.path = cls.root / "s"
        cls.database = cls.root / "test.sqlite3"
        cls.app, cls.bundle = cls.root / "app", cls.root / "release"
        shutil.copytree(HERE / "starter", cls.app)
        (cls.app / "config/cors.json").write_text(json.dumps(RULES))
        source = cls.app / "config/openapi.json"
        config = json.loads(source.read_text())
        config["operations"]["HEAD /api/notes"] = {"operationId": "notesHead"}
        source.write_text(json.dumps(config))
        middleware = cls.app / "middleware.vel"
        middleware.write_text(middleware.read_text().replace('    web.setHeader("Referrer-Policy"',
            '    web.setHeader("Vary", "Accept")\n'
            '    web.setHeader("Set-Cookie", "fixture=1")\n'
            '    web.setHeader("Access-Control-Allow-Credentials", "true")\n'
            '    web.setHeader("Referrer-Policy"'))
        release.build(cls.app, cls.bundle)
        release.verify(cls.bundle)
        migrate(cls.bundle, cls.database)
        with closing(sqlite3.connect(cls.database)) as db, db:
            db.execute("INSERT INTO auth_users(email,salt,password_hash,rounds) VALUES "
                       "('fixture@example.test',zeroblob(16),zeroblob(32),600000)")
            db.execute("INSERT INTO auth_tokens(token_hash,user_id,name,permission,expires) "
                       "VALUES (?,1,'test','',unixepoch()+600)", (sha256(TOKEN.encode()).digest(),))

            db.execute("INSERT INTO auth_sessions(token_hash,user_id,csrf,created,last_used) "
                       "VALUES (?,1,?,unixepoch(),unixepoch())", (sha256(b"b" * 64).digest(), "c" * 64))

    @contextmanager
    def production(self):
        env = {k: v for k, v in os.environ.items() if not k.startswith("VELA_")}
        env["VELA_APP_KEY"] = b64encode(bytes(range(32))).decode()
        with subprocess.Popen([self.bundle / "server", "--production", self.path, self.database, APP],
                              cwd=self.bundle, env=env, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, text=True) as host:
            try:
                with selectors.DefaultSelector() as selector:
                    selector.register(host.stdout, selectors.EVENT_READ)
                    self.assertTrue(selector.select(timeout=15))
                self.assertTrue(host.stdout.readline().startswith("Serving "))
                yield
            finally:
                if host.poll() is None:
                    host.terminate()
                    host.wait(timeout=20)

    def send(self, code, method="GET", path="/api/notes", origin=SITE, body=None, **extra):
        headers = {"Host": "notes.test", "X-Forwarded-Proto": "https", **extra}
        if origin is not None:
            headers["Origin"] = origin
        with closing(Connection(self.path)) as conn:
            conn.request(method, path, body=body, headers=headers)
            response = conn.getresponse()
            result = response.read()
            self.assertEqual(response.status, code, result[:250])
            if method == "HEAD":
                self.assertEqual(result, b"")
            self.assertIsNone(response.getheader("Access-Control-Allow-Credentials"))
            if code == 403 or origin in (None, APP):
                self.assertIsNone(response.getheader("Access-Control-Allow-Origin"))
            else:
                self.assertEqual(response.getheader("Access-Control-Allow-Origin"), origin)
                self.assertIsNone(response.getheader("Set-Cookie"))
            return response.headers

    def test_allowed_and_same_origin(self):
        with self.production():
            for path in ("/api/notes?q=hello", "/api/notes/export"):
                headers = self.send(200, path=path)
                self.assertIn("Origin", headers["Vary"])
            self.assertIn("Accept", self.send(200, **{"X-Client": "fixture"})["Vary"])
            self.assertIsNotNone(self.send(200, origin=APP)["Set-Cookie"])
            self.send(200, origin=None)
            self.send(422, path="/api/notes?q=" + "a" * 121)
            self.send(401, "POST", origin=APP, body="{}", **{"Content-Type": "application/json"})

    def test_head_requires_get_or_explicit_handler(self):
        config = self.app / "config/openapi.json"
        original = config.read_text()
        self.addCleanup(config.write_text, original)
        # POST /api/files exists, GET /api/files does not.
        config.write_text(json.dumps({"operations": {"HEAD /api/files": {}}}))
        with self.assertRaisesRegex(ValueError, "Unmatched OpenAPI operations: HEAD /api/files"):
            openapi.describe(self.app, self.bundle / "server")

    def test_explicit_head_grant(self):
        paths = openapi.describe(self.bundle, self.bundle / "server")["paths"]
        self.assertEqual(paths["/api/notes"]["head"]["operationId"], "notesHead")
        self.assertNotIn("head", paths["/api/notes/export"])
        with self.production():
            self.send(403, "HEAD")
            self.send(403, origin=HEAD_SITE)
            self.send(200, "HEAD", origin=HEAD_SITE)
            ask = {"Access-Control-Request-Method": "HEAD"}
            self.send(403, "OPTIONS", **ask)
            reply = self.send(204, "OPTIONS", origin=HEAD_SITE, **ask)
            self.assertEqual(reply["Access-Control-Allow-Methods"], "HEAD")

    def test_session_requires_same_origin_and_csrf(self):
        scope = sha256(str(self.database).encode()).hexdigest()[:16]
        fields = {"Cookie": f"__Host-vela_session_{scope}=" + "b" * 64, "Content-Type": "application/json"}
        body = '{"title":"Session fixture"}'
        with self.production():
            self.send(403, "POST", origin=APP, body=body, **fields)
            fields["X-CSRF-Token"] = "c" * 64
            self.send(403, "POST", body=body, **fields)
            self.send(201, "POST", origin=APP, body=body, **fields)

    def test_rejected_post_split_across_writes(self):
        with self.production(), closing(Connection(self.path)) as conn:
            conn.putrequest("POST", "/api/notes")
            conn.putheader("Origin", SITE)
            conn.putheader("X-Forwarded-Proto", "https")
            conn.putheader("Content-Type", "application/json")
            conn.putheader("Content-Length", "2")
            conn.endheaders()
            # Give an early close a chance to surface before the second write.
            self.assertFalse(select.select([conn.sock], [], [], 0.05)[0], "replied before reading the body")
            conn.send(b"{}")
            response = conn.getresponse()
            self.assertEqual(response.status, 403, response.read())
            self.assertIsNone(response.getheader("Access-Control-Allow-Origin"))

    def test_preflight_and_bearer(self):
        ask = {"Access-Control-Request-Method": "POST",
               "Access-Control-Request-Headers": "Content-Type, AUTHORIZATION"}
        with self.production():
            reply = self.send(204, "OPTIONS", **ask)
            self.assertEqual(reply["Access-Control-Allow-Methods"], "POST")
            self.assertEqual(reply["Access-Control-Allow-Headers"], "content-type, authorization")
            self.assertEqual(set(reply["Vary"].split(", ")),
                             {"Origin", "Access-Control-Request-Method", "Access-Control-Request-Headers"})
            submit = {"Content-Type": "application/json", "Authorization": "Bearer " + TOKEN}
            self.send(201, "POST", body='{"title":"Cors fixture"}', **submit)
            self.send(400, "POST", body="{", **submit)
            submit["Authorization"] = "Bearer invalid"
            self.send(401, "POST", body="{}", **submit)
            self.send(403, "POST", body="{}", **{"Content-Type": "application/json"})
            for field in ("Cookie", "X-CSRF-Token", "Proxy-Authorization"):
                self.send(403, "POST", body="{}", **submit, **{field: "fixture"})
            self.send(403, "POST", body="{}", Authorization="Basic abc")

    def test_rejections(self):
        with self.production():
            for origin in ("null", "https://reader.test", "https://reader.test:8443/", "http://reader.test:8443",
                           "https://reader.test.evil.test:8443", "https://reader.test@evil.test:8443", SITE + ", " + APP):
                self.send(403, origin=origin)
            for path in ("/api/notes/2", "/api/notes/", "/auth/csrf", "/up", "/ws/team"):
                self.send(403, path=path)
            for field in ("Cookie", "Authorization", "X-Other", "Upgrade", "Access-Control-Request-Method"):
                self.send(403, **{field: "test"})
            self.send(403, "HEAD")
            self.send(403, "OPTIONS")
            self.send(403, "OPTIONS", **{"Access-Control-Request-Method": "GET", "Cookie": "fixture=1"})
            self.send(403, "OPTIONS", **{"Access-Control-Request-Method": "GET",
                                        "Access-Control-Request-Private-Network": "true"})
            for method, headers in (("PUT", "authorization"), ("POST", "content-type"), ("GET", "authorization"),
                                    ("GET", "*"), ("GET", "X-Client, x-client"), ("GET", "X-Client, cookie")):
                self.send(403, "OPTIONS", **{"Access-Control-Request-Method": method,
                                           "Access-Control-Request-Headers": headers})

    def test_default_and_invalid_configuration(self):
        policy = self.app / "config/cors.json"
        rule = {"origins": [SITE], "headers": []}
        for data in (None, "{}", "{", json.dumps({"GET /api/notes": rule, "GET /api/unknown": rule}),
                     json.dumps({"GET /api/notes": dict(rule, origins=["*"])}),
                     json.dumps({"GET /api/notes": dict(rule, origins=[SITE, "https://reader.test:70000"])}),
                     json.dumps({"GET /api/notes": dict(rule, headers=["cookie"])}),
                     '{"GET /api/notes":{}, "GET /api/notes":' + json.dumps(rule) + '}',
                     json.dumps(RULES)):
            with self.subTest(data=data):
                policy.unlink(missing_ok=True)
                if data:
                    policy.write_text(data)
                with local_server(self.app, self.bundle / "server", self.database, isolated=True) as address:
                    for method in ("GET", "POST"):
                        with closing(HTTPConnection(*address, timeout=10)) as conn:
                            headers = {"Origin": SITE}
                            if method == "POST":
                                headers["Authorization"] = "Bearer " + TOKEN
                            conn.request(method, "/api/notes", headers=headers)
                            reply = conn.getresponse()
                            reply.read()
                            self.assertEqual(reply.status, 200 if data == json.dumps(RULES) and method == "GET" else 403)


if __name__ == "__main__":
    unittest.main()
