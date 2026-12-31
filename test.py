"""Integration tests for ./vela web. Only temporary, synthetic applications are used."""

from contextlib import closing, contextmanager
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import signal
import sqlite3
import subprocess
import tempfile
from threading import Timer
import unittest
from unittest.mock import patch
from urllib.parse import urlencode, urlsplit

from web_compiler import compiler_environment

ROOT = Path(__file__).resolve().parents[2]
WEB = [ROOT / "vela", "web"]


class CompilerSelection(unittest.TestCase):
    def test_web_driver_is_scoped_to_compiler_processes(self):
        with tempfile.TemporaryDirectory() as work, patch("web_compiler.ROOT", Path(work)):
            launcher = Path(work) / "tools/legacy.sh"
            launcher.parent.mkdir()
            for current in (False, True):
                if current:
                    launcher.touch()
                for system, previous in (("darwin", None), ("linux", "reference")):
                    driver = "legacy" if current else previous
                    with self.subTest(system=system, current=current), patch("sys.platform", system):
                        with patch.dict(os.environ, {}, clear=True):
                            self.assertEqual(compiler_environment().get("VELA_DRIVER"), driver)
                            self.assertNotIn("VELA_DRIVER", os.environ)
                        env = {"VELA_DRIVER": "default"}
                        self.assertEqual(compiler_environment(env)["VELA_DRIVER"], driver or "default")
                        self.assertEqual(env["VELA_DRIVER"], "default")
                        for choice in ("self-hosted", "reference", "legacy"):
                            self.assertEqual(compiler_environment({"VELA_DRIVER": choice}), {"VELA_DRIVER": choice})


class Framework(unittest.TestCase):
    def setUp(self):
        scratch = ROOT / ".build"
        scratch.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(prefix="web-test-", dir=scratch)
        self.addCleanup(tmp.cleanup)
        self.app = Path(tmp.name) / "São Miguel"
        self.database = self.app / "storage" / "app.sqlite3"
        self.cli("new")
        self.assertTrue((self.app / ".vela-portable").is_file())

    def cli(self, command, *, ok=True):
        mode = ["--portable"] if command == "new" else []
        result = subprocess.run([*WEB, *mode, command, self.app], capture_output=True,
                                text=True, timeout=90)
        self.assertEqual(result.returncode == 0, ok, result.stdout + result.stderr)
        return result.stdout if ok else result.stderr

    @contextmanager
    def serving(self):
        self.cli("migrate")
        with subprocess.Popen([*WEB, "serve", self.app, "--port", "0"],
                              stdout=subprocess.PIPE, text=True, stderr=subprocess.PIPE) as proc:
            timer = Timer(90, proc.kill)
            timer.start()
            try:
                line = proc.stdout.readline()
                if not line.startswith("Serving "):
                    self.fail(line + proc.stderr.read())
                url = urlsplit(line.strip().split()[1])
                self.assertEqual(url.hostname, "127.0.0.1")
                self.port = url.port
                yield
            finally:
                timer.cancel()
                if proc.poll() is None:
                    proc.send_signal(signal.SIGINT)
                    try:
                        proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait()

    def request(self, status, method, path, body=None, **headers):
        with closing(HTTPConnection("127.0.0.1", self.port, timeout=10)) as client:
            client.request(method, path, body, headers)
            response = client.getresponse()
            text = response.read().decode("utf-8")
            self.assertEqual(response.status, status, (method, path, text[:160]))
            return response.headers, text

    def test_scaffold_routes_and_isolated_app_tests(self):
        self.assertIn("already exists", self.cli("scaffold", ok=False))
        self.assertIn("GET\t/notes/{id}", self.cli("routes"))
        self.assertIn("HTTP tests passed", self.cli("test"))
        self.assertFalse(self.database.exists())
        fixtures = self.app / "tests.json"
        fixtures.write_text('[{"method":"GET","path":"/","status":404}]')
        self.assertIn("expected 404, got 200", self.cli("test", ok=False))

    def test_atomic_migrations_and_immutable_history(self):
        self.assertIn("migrate", self.cli("serve", ok=False))
        self.assertIn("001_notes.sql", self.cli("migrate"))
        self.assertIn("No pending", self.cli("migrate"))
        changes = self.app / "migrations"
        (changes / "003_drafts.sql").write_text("CREATE TABLE drafts(title TEXT)")
        bad = changes / "004_bad.sql"
        bad.write_text("INSERT INTO missing VALUES (1)")
        self.assertIn("Pending migrations", self.cli("serve", ok=False))
        self.assertIn("004_bad.sql", self.cli("migrate", ok=False))
        with closing(sqlite3.connect(self.database)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM _migrations").fetchone(), (2,))
            self.assertFalse(db.execute("SELECT 1 FROM sqlite_master WHERE name='drafts'").fetchall())
        bad.write_text("COMMIT;")
        self.assertIn("004_bad.sql", self.cli("migrate", ok=False))
        bad.write_text("INSERT INTO drafts VALUES ('First; draft'); INSERT INTO drafts VALUES ('Next');")
        self.assertIn("003_drafts.sql", self.cli("migrate"))
        with closing(sqlite3.connect(self.database)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM drafts").fetchone(), (2,))
        bad.write_text("INSERT INTO drafts VALUES ('Edited')")
        self.assertIn("history changed", self.cli("migrate", ok=False))

    def test_form_submission_and_routing(self):
        with self.serving():
            title = """It's <script>1</script> & "Pico"'); DROP TABLE notes; --"""
            form = urlencode({"title": title})
            headers, _ = self.request(303, "POST", "/notes", form,
                                      **{"Content-Type": "application/x-www-form-urlencoded"})
            self.assertEqual(headers["Location"], "/")
            headers, warning = self.request(422, "POST", "/notes", "title=+",
                                            **{"Content-Type": "application/x-www-form-urlencoded"})
            self.assertEqual(headers.get_content_type(), "text/html")
            self.assertIn("title is required", warning)
            headers, html = self.request(200, "GET", "/notes/%33?from=home")
            self.assertIn("It&#39;s &lt;script&gt;1&lt;/script&gt; &amp; &quot;Pico&quot;", html)
            self.assertNotIn("<script>", html)
            self.assertEqual(headers.get_content_type(), "text/html")
            head, empty = self.request(200, "HEAD", "/notes/3")
            self.assertEqual((head["Content-Length"], empty), (str(len(html.encode())), ""))
            allow, _ = self.request(405, "DELETE", "/api/notes")
            self.assertEqual(allow["Allow"], "GET, HEAD, POST")
            self.request(404, "GET", "/notes/3/")
            self.request(422, "GET", "/notes/03")
            self.cli("test")
            _, data = self.request(200, "GET", "/api/notes")
            self.assertEqual(json.loads(data)[0], {"id": 3, "title": title})

    def test_request_boundaries(self):
        with self.serving():
            self.request(400, "GET", "/", Host="example.org")
            self.request(403, "POST", "/notes", b"", Origin="https://example.org")
            for path in ("/notes/%", "/notes/%00", "/notes/%FF", "/notes/x%2fy"):
                self.request(400, "GET", path)
            self.request(415, "POST", "/api/notes", b"no type")
            self.request(413, "POST", "/api/notes", b"", **{"Content-Length": "16385"})
            self.request(400, "POST", "/api/notes", b"", **{"Transfer-Encoding": "chunked"})
            media = {"Content-Type": "application/json"}
            for invalid in (b'{', b'[]', b'{"a":1,"a":2}', b'{"x":NaN}', b'{"title":"\xff"}'):
                self.request(400, "POST", "/api/notes", invalid, **media)
            for title in (None, 42, False, "", "   ", "a\nb", "é" * 61):
                self.request(422, "POST", "/api/notes", json.dumps({"title": title}), **media)
            self.request(201, "POST", "/api/notes", json.dumps({"title": "é" * 60}), **media)
            _, rows = self.request(200, "GET", "/api/notes")
            self.assertEqual(len(json.loads(rows)), 3)

    def test_custom_routes(self):
        (self.app / "main.vel").write_text('''import router
import web
fn main() {
    request = web.request()
    r = router.start(request)
    r = router.get(r, "/places/{island}/trails/{name}")
    if r.matched {
        location = router.param(r, "island") + "/" + router.param(r, "name")
        web.send(web.html(200, escapeHtml(location)))
    } else if request.method != "--routes" {
        web.send(router.unmatched(r))
    }
}
''')
        self.assertEqual(self.cli("routes").strip(), "GET\t/places/{island}/trails/{name}")
        with self.serving():
            _, page = self.request(200, "GET", "/places/S%C3%A3o%20Miguel/trails/%22Pico%22")
            self.assertEqual(page, "São Miguel/&quot;Pico&quot;")
            self.request(404, "GET", "/places//trails/x")
            self.request(404, "GET", "/places/Corvo/roads/x")
            self.request(404, "GET", "/places/Corvo/trails/x/y")


if __name__ == "__main__":
    unittest.main()
