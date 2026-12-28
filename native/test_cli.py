"""Start the opt-in worker through the public CLI and check its lifetime."""
from http.client import HTTPConnection
from pathlib import Path
import selectors
import socket
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[3]
CLI = ROOT / "vela"


class NativeCLI(unittest.TestCase):
    def test_scaffold_and_shutdown(self):
        with tempfile.TemporaryDirectory() as work:
            app = Path(work) / 'notebook'
            for command in ('new', 'migrate'):
                subprocess.run([CLI, 'web', '--portable', command, app], check=True, stdout=subprocess.PIPE)
            cmd = [CLI, 'web', 'serve', app, '--native', '--port', '0']
            with subprocess.Popen(cmd, stdout=subprocess.PIPE, text=True) as server:
                try:
                    with selectors.DefaultSelector() as selector:
                        selector.register(server.stdout, selectors.EVENT_READ)
                        self.assertTrue(selector.select(timeout=20))
                    prefix = 'Serving http://127.0.0.1:'
                    line = server.stdout.readline().strip()
                    self.assertTrue(line.startswith(prefix), line)
                    address = ('127.0.0.1', int(line[len(prefix):].rstrip('/')))
                    for _ in range(3):
                        conn = HTTPConnection(*address, timeout=5)
                        try:
                            conn.request('GET', '/api/notes')
                            r = conn.getresponse()
                            self.assertEqual(r.status, 200)
                            self.assertIn(b'Pico', r.read())
                        finally:
                            conn.close()
                finally:
                    server.terminate()
                    server.wait(timeout=5)
                with self.assertRaises(ConnectionRefusedError):
                    socket.create_connection(address, timeout=1).close()


if __name__ == '__main__':
    unittest.main()
