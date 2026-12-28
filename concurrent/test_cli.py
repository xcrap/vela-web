"""Public CLI and loopback checks for a concurrent portable notebook."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from http.client import HTTPConnection
from pathlib import Path
import selectors
import subprocess
import tempfile
import unittest

VELA = Path(__file__).resolve().parents[3] / "vela"


class Notebook(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.app = Path(temp.name) / "notes"
        self.cli("new", "--concurrent")

    def cli(self, command, *args, error=False, options_first=False):
        argv = [*args, self.app] if options_first else [self.app, *args]
        result = subprocess.run([VELA, "web", command, *argv],
                                text=True, capture_output=True, timeout=360)
        message = result.stdout + result.stderr
        self.assertEqual(result.returncode == 0, not error, message)
        return message

    def test_options_before_project(self):
        # These diagnostics come from the portable CLI and the project's
        # concurrent marker. Neither check needs to build the transport.
        for command, args in [("test", ["--workers", "33"]),
                              ("serve", ["--port", "0", "--workers=33"])]:
            with self.subTest(command=command):
                self.assertIn("1..32", self.cli(command, *args, options_first=True, error=True))
        output = self.app.parent / "server"
        output.write_bytes(b"keep")
        self.assertIn("unrelated", self.cli("build", "-o", output, options_first=True, error=True))
        self.assertEqual(output.read_bytes(), b"keep")

    def test_scaffold_and_build(self):
        self.assertIn("GET\t/notes/{id}", self.cli("routes"))
        self.assertIn("12 HTTP tests passed", self.cli("test", "--workers", "4"))
        self.assertFalse((self.app / "storage/app.sqlite3").exists())
        self.assertIn("1..32", self.cli("test", "--workers", "33", error=True))
        output = self.app.parent / "server"
        output.write_bytes(b"keep")
        self.assertIn("unrelated", self.cli("build", "-o", output, error=True))
        self.assertEqual(output.read_bytes(), b"keep")
        output.unlink()
        self.cli("build", "-o", output)
        self.assertTrue(output.is_file())

    def request(self, path, method="GET", body=None, **headers):
        with closing(HTTPConnection("127.0.0.1", self.port, timeout=8)) as client:
            client.request(method, path, body=body, headers=headers)
            response = client.getresponse()
            data = response.read()
            self.assertEqual(response.getheader("X-Content-Type-Options"), "nosniff")
            self.assertIn("frame-ancestors 'none'", response.getheader("Content-Security-Policy"))
            return response.status, data

    def test_concurrent_requests_and_policy(self):
        self.cli("migrate")
        cmd = [VELA, "web", "serve", self.app, "--workers", "4", "--port", "0"]
        with subprocess.Popen(cmd, stdout=subprocess.PIPE, text=True) as server:
            try:
                with selectors.DefaultSelector() as selector:
                    selector.register(server.stdout, selectors.EVENT_READ)
                    self.assertTrue(selector.select(timeout=360))
                line = server.stdout.readline().strip()
                self.assertTrue(line.startswith("Serving http://127.0.0.1:"), line)
                self.port = int(line.rsplit(":", 1)[1].rstrip("/"))
                with ThreadPoolExecutor(6) as pool:
                    for status, body in pool.map(self.request, ["/api/notes"] * 24):
                        self.assertEqual(status, 200)
                        self.assertIn(b"Pico", body)
                self.assertEqual(self.request("/", "HEAD"), (200, b""))
                self.assertEqual(self.request("/", Host="remote.invalid")[0], 400)
                self.assertEqual(self.request("/", Origin="https://remote.invalid")[0], 403)
                self.assertEqual(self.request("/notes%2f1")[0], 400)
                json = {"Content-Type": "application/json"}
                self.assertEqual(self.request("/api/notes", "POST", b'{"a":1,"a":2}', **json)[0], 400)
                self.assertEqual(self.request("/api/notes", "POST", b" " * 16385, **json)[0], 413)
                form = {"Content-Type": "application/x-www-form-urlencoded"}
                self.assertEqual(self.request("/notes", "POST", b"title=Faial", **form)[0], 303)
                self.assertIn(b"Faial", self.request("/api/notes")[1])
            finally:
                server.terminate()
                server.wait(timeout=8)


if __name__ == "__main__":
    unittest.main(verbosity=2)
