"""Checked Vela callbacks across the HTTP, reactor and provider boundaries."""
from concurrent.futures import ThreadPoolExecutor
from http.cookies import SimpleCookie
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from build import SCRATCH, compile_app
from checks import request
from cli import scaffold
from migrations import migrate
from transport import local_server


ROUTE = '''
    if request.path == "/async" {
        return tasks.respond("summary", request.body, "", 5000)
    }
    if request.path == "/wrong" {
        result = futures.await(echo, "x", 100)
        if result.ok { return web.error(500, "Unexpected child") }
        return web.noContent()
    }
'''

PROVIDERS = '''
fn echo(input: string) -> Result {
    print("diagnostic in a provider")
    return success(input)
}
fn lookup(input: string) -> Result {
    return sqlite.query(input, "SELECT COUNT(*) AS n FROM notes")
}
fn crash(input: string) -> Result {
    fail("provider private message")
    return failure("unreachable")
}
fn blocked(input: string) -> Result {
    writeFile("started", "1")?
    return readFile("gate")
}
fn reject(input: string) -> Result {
    if input == "bad" { return failure("invalid value") }
    return success(input + "!")
}
fn needsPeer(input: string) -> Result {
    end = net.now() + 1500
    while net.now() < end {
        flag = readFile("started")
        if flag.ok { return success("peer started") }
    }
    return failure("no parallel provider")
}
fn summary(database: string, input: string) -> Result<web.Response> {
    op = json.getString(input, "op")?
    if op == "race" {
        winner = futures.race(blocked, "", needsPeer, "", 3000)?
        return success(web.html(200, winner))
    }
    if op == "timeout" {
        denied = futures.await(blocked, "", 350)
        if denied.ok { return failure("deadline missed") }
        return success(web.html(200, denied.error))
    }
    if op == "both" {
        values = futures.both(blocked, "", echo, "right", 3000)?
        return success(web.html(200, values.left + "/" + values.right))
    }
    if op == "map" {
        items = stringVector()
        output = stringVector()
        push(mut items, "São Miguel")
        push(mut items, "Pico")
        push(mut items, "Faial")
        completed = futures.map(reject, items, mut output, 2, 2000)?
        push(mut items, "bad")
        rejected = futures.map(reject, items, mut output, 2, 2000)
        invalid = futures.map(reject, items, mut output, 0, 1000)
        if rejected.ok || invalid.ok || completed != 3 { return failure("batch accepted") }
        return success(web.html(200, joinText(output, "/")))
    }
    if op == "recovery" {
        failureOne = futures.await(crash, "one", 2000)
        if failureOne.ok { return failure("missing failure") }
        winner = futures.race(reject, "bad", echo, "ok", 2000)?
        return success(web.html(200, winner))
    }
    return success(web.data(200, futures.await(lookup, database, 2000)?))
}
'''


class Futures(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        SCRATCH.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(dir=SCRATCH)
        cls.addClassCleanup(tmp.cleanup)
        cls.app = Path(tmp.name) / "notes"
        scaffold(cls.app, quiet=True)
        main = cls.app / "main.vel"
        source = main.read_text().replace("    r = router.start(request)", ROUTE + "    r = router.start(request)", 1)
        main.write_text('import tasks\nimport futures\n' + source + '\nfn echo(x: string) -> Result { return success(x) }\n')
        handlers = cls.app / "handlers.vel"
        start = '    if name == "preview"'
        source = handlers.read_text().replace(start, '    if name == "summary" { return summary(database, input) }\n' + start)
        handlers.write_text("import net\nimport sqlite\nimport futures\n" + source + PROVIDERS)
        cls.program = cls.app / "server"
        compile_app(cls.app, cls.program)
        cls.db = cls.app / "storage/test.sqlite3"
        migrate(cls.app, cls.db)

    def setUp(self):
        env = {k: v for k, v in os.environ.items() if not k.startswith("VELA_")}
        env["VELA_WORKERS"] = "1"
        with patch.dict(os.environ, env, clear=True):
            server = local_server(self.app, self.program, self.db)
            self.host = server.__enter__()
            self.addCleanup(server.__exit__, None, None, None)
        self.gate = self.app / "gate"
        os.mkfifo(self.gate)
        self.addCleanup(self.gate.unlink)
        self.started = self.app / "started"
        self.addCleanup(self.started.unlink, missing_ok=True)

    def call(self, operation):
        reply, body = request(self.host, SimpleCookie(), "POST", "/async", {"op": operation})
        self.assertEqual(reply.status, 200, body[:160])
        return body

    def test_order_and_worker_availability(self):
        with ThreadPoolExecutor(1) as pool:
            result = pool.submit(self.call, "both")
            end = time.monotonic() + 2
            while not self.started.exists() and not result.done() and time.monotonic() < end:
                time.sleep(.01)
            self.assertTrue(self.started.exists())
            self.assertEqual(request(self.host, SimpleCookie(), "POST", "/wrong", {})[0].status, 204)
            fd = os.open(self.gate, os.O_WRONLY | os.O_NONBLOCK)
            with os.fdopen(fd, "w") as stream:
                stream.write("left")
            self.assertEqual(result.result(timeout=3), "left/right")

    def test_race_kills_loser(self):
        self.assertEqual(self.call("race"), "peer started")
        with self.assertRaises(OSError):
            os.close(os.open(self.gate, os.O_WRONLY | os.O_NONBLOCK))

    def test_expiry_and_crash_recovery(self):
        self.assertEqual(self.call("timeout"), "timeout")
        self.assertTrue(self.started.exists())
        self.assertEqual(self.call("recovery"), "ok")
        self.assertEqual(json.loads(self.call("lookup")), [{"n": 2}])

    def test_atomic_bounded_map(self):
        self.assertEqual(self.call("map"), "São Miguel!/Pico!/Faial!")


if __name__ == "__main__":
    unittest.main()
