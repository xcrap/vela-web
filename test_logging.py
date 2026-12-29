"""Compiled application logs over a local request worker and a CLI command."""

from contextlib import closing
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import selectors
import shutil
import subprocess
import tempfile
import unittest
from urllib.parse import urlsplit

from build import HERE, SCRATCH, compile_app

SOURCE = r'''import logger
import web

fn handle(request: web.Request) -> Result {
    if request.path == "/scope" {
        logger.context("{\"tenant\":7,\"session_id\":\"private-session\"}")?
        logger.context("{\"attempt\":1}")?
        logger.debug("suppressed", "{}")?
        logger.info("note.saved", request.body)?
        logger.clearContext()?
        return logger.warning("note.done", "{}")
    }
    if request.path == "/context" { return logger.context(request.body) }
    return logger.error("note.failure", request.body)
}

fn main() {
    if arg(1) == "--entry" {
        logger.emit(arg(2), arg(3), arg(4))?
        print("completed")
        return
    }
    if arg(1) == "--context" {
        logger.context("{}")?
        return
    }
    result = handle(web.request())
    if !result.ok {
        web.send(web.error(422, result.error))
        return
    }
    web.send(web.noContent())
}
'''


class Logging(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        SCRATCH.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(prefix="logging-", dir=SCRATCH)
        cls.addClassCleanup(tmp.cleanup)
        cls.app = Path(tmp.name)
        cls.program = cls.app / "server"
        for name in ("web.vel", "accept.vel", "input.vel", "strings.vel", "support.vel", "logger.vel", "validate.vel"):
            shutil.copyfile(HERE / "starter" / name, cls.app / name)
        (cls.app / "main.vel").write_text(SOURCE)
        compile_app(cls.app, cls.program)
        cls.env = {"VELA_WORKERS": "1", "VELA_ENV": "testing", "HOME": tmp.name,
                   "TMPDIR": tmp.name, "PATH": os.environ["PATH"]}

    def command(self, *args, level=None, error=False):
        env = self.env if level is None else dict(self.env, VELA_LOG_LEVEL=level)
        result = subprocess.run([self.program, *args], env=env, cwd=self.app, text=True,
                                capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 1 if error else 0, result.stderr)
        if not error:
            self.assertEqual(result.stdout, "completed\n")
        return result.stderr

    def test_command_levels_default_and_limits(self):
        args = ("--entry", "warning", "export.done", '{"rows":3}')
        self.assertEqual(self.command(*args), "")
        self.assertEqual(self.command(*args, level="error"), "")
        record = json.loads(self.command(*args, level="WARNING"))
        self.assertEqual(record["fields"], {"rows": 3})
        self.assertNotIn("request_id", record)
        self.assertNotIn("context", record)
        self.assertGreater(record["time_ms"], 0)
        self.command(*args, level="unknown", error=True)
        self.command("--context", error=True)
        self.command("--entry", "unknown", "example", "{}", level="debug", error=True)
        self.command("--entry", "info", "vxt_synthetic", "{}", level="info", error=True)
        self.command("--entry", "info", "example", "{invalid}", level="info", error=True)
        for event, body in (("bad\nevent", {}), ("field", {"nested": {}}),
                            ("field", {"long": "x" * 513}), ("field", [1]),
                            ("field", {f"key{i}": i for i in range(17)})):
            with self.subTest(event=event):
                self.command("--entry", "info", event, json.dumps(body), level="debug", error=True)

    def test_redaction_and_typed_values(self):
        fields = {"user": 23, "ready": True, "cost": 2.5, "nothing": None, "island": "São Jorge\nnext\u0085\u2028\u2029",
                  "authorization": "sensitive1", "API-Key": "sensitive2", "refreshToken": "sensitive3",
                  "label": "Bearer sensitive4", "value": "vxt_sensitive5", "cookie": "sensitive6",
                  "passWord": "sensitive7", "otp": 123456}
        text = self.command("--entry", "info", "job.ready", json.dumps(fields), level="info")
        self.assertEqual(len(text.splitlines()), 1)
        self.assertNotIn("sensitive", text)
        result = json.loads(text)["fields"]
        for key in ("user", "ready", "cost", "nothing", "island"):
            self.assertEqual(result[key], fields[key])
        self.assertIs(result["ready"], True)
        self.assertEqual(list(result.values()).count("[REDACTED]"), 8)

    def test_http_forwarding_context_and_trace(self):
        trace = "15" * 16
        headers = {"Content-Type": "application/json", "X-Request-ID": "untrusted",
                   "traceparent": f"00-{trace}-{'24' * 8}-01", "Authorization": "Bearer raw-header"}
        env = dict(self.env, VELA_LOG_LEVEL="info")
        with tempfile.TemporaryFile(dir=self.app) as log:
            with subprocess.Popen([self.program, "--serve", "0", self.app / "test.sqlite3"], env=env,
                                  cwd=self.app, stdout=subprocess.PIPE, stderr=log, text=True) as host:
                try:
                    with selectors.DefaultSelector() as selector:
                        selector.register(host.stdout, selectors.EVENT_READ)
                        self.assertTrue(selector.select(timeout=15))
                    port = urlsplit(host.stdout.readline().split()[1]).port

                    def send(path, fields, status=204):
                        with closing(HTTPConnection("127.0.0.1", port, timeout=10)) as client:
                            client.request("POST", path, json.dumps(fields), headers)
                            reply = client.getresponse()
                            self.assertEqual(reply.status, status, reply.read())
                            return reply.getheader("X-Request-ID")

                    first = send("/scope", {"rows": 4, "token": "field-token"})
                    send("/context", {"other": 1})
                    second = send("/clean", {"ok": False})
                    send("/context", {f"item{i}": "x" * 450 for i in range(4)}, 422)
                    send("/clean", {"nested": [1]}, 422)
                    send("/clean", {f"key{i}": "x" * 488 for i in range(8)}, 422)
                finally:
                    host.terminate()
                    host.wait(timeout=10)
            log.seek(0)
            output = log.read().decode()
        for value in ("private-session", "raw-header", "field-token", "untrusted"):
            self.assertNotIn(value, output)
        one, two, three = [json.loads(line) for line in output.splitlines()]
        self.assertEqual(one["context"], {"tenant": 7, "session_id": "[REDACTED]", "attempt": 1})
        self.assertEqual(one["fields"], {"rows": 4, "token": "[REDACTED]"})
        self.assertEqual([x["level"] for x in (one, two, three)], ["info", "warning", "error"])
        self.assertNotIn("context", two)
        self.assertNotIn("context", three)
        self.assertEqual(one["request_id"], first)
        self.assertEqual(three["request_id"], second)
        self.assertNotEqual(first, second)
        self.assertEqual(one["trace_id"], trace)


if __name__ == "__main__":
    unittest.main()
