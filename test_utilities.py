"""Calendar, request clock and Unicode fixtures for compiled Vela applications."""

from http.client import HTTPConnection
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch
from uuid import UUID

from build import compile_app
from services import prepare
from transport import local_server


HERE = Path(__file__).resolve().parent
SCRATCH = HERE.parents[1] / ".build"
PROGRAM = r"""
import support
import lottery
import dates
import strings
import web

fn main() {
    r = web.request()
    if r.method == "GET" {
        if r.path == "/draw" || r.path == "/pinned" {
            if r.path == "/pinned" { lottery.alwaysWin()? }
            if lottery.draw(0, 1) { web.send(web.data(200, "true")) }
            else { web.send(web.data(200, "false")) }
            return
        }
        if r.path == "/frozen" { dates.freezeAt(0)? }
        web.send(web.data(200, text(support.unixTime())))
        return
    }
    op = arg(1)
    input = arg(2)
    if op == "lottery" {
        lottery.alwaysLose()?
        if lottery.draw(1, 1) || support.chance(1, 1) { fail("expected losses") }
        lottery.alwaysWin()?
        if lottery.draw(2, 1) || lottery.draw(0, 0) { fail("accepted invalid odds") }
        if !lottery.draw(0, 1) || !support.chance(0, 1) { fail("expected wins") }
        lottery.fix("[ true, false, true ]")?
        if !lottery.draw(0, 1) || support.chance(1, 1) || !lottery.draw(0, 1) { fail("wrong sequence") }
        if lottery.draw(0, 1) || !lottery.draw(1, 1) { fail("sequence did not end") }
        lottery.alwaysWin()?
        lottery.reset()?
        if lottery.draw(0, 1) { fail("override still active") }
    }
    if op == "fix" { lottery.fix(input)? }
    if op == "clock" {
        dates.freezeAt(900)?
        dates.pause(1250)?
        print(text(dates.nowMs()))
        dates.advance(2)?
        print(text(dates.now()))
        dates.rewind(3)?
        print(text(support.unixTime()))
        dates.reset()?
        if dates.now() < 1000 { fail("clock still frozen") }
    }
    if op == "wait" { dates.pause(5001)? }
    if op == "overflow" {
        dates.freezeAt(253402300799)?
        dates.advance(1)?
    }
    if op == "iso" { print(dates.iso(dates.seconds(dates.parse(input)?))?) }
    if op == "shift" {
        instant = dates.seconds(dates.parse(input)?)
        shifted = dates.seconds(dates.add(instant, arg(3), 1, arg(4))?)
        print(dates.iso(shifted)?)
        print(text(dates.difference(instant, shifted)))
    }
    if op == "subtract" { print(dates.subtract(0, "day", 1, "UTC")?) }
    if op == "day" {
        instant = dates.seconds(dates.parse(input)?)
        first = dates.seconds(dates.startOfDay(instant, arg(3))?)
        last = dates.seconds(dates.endOfDay(instant, arg(3))?)
        if !dates.between(instant, first, last) { fail("day boundaries") }
        print(dates.format(first, arg(3), "HH:mm:ss")?)
        print(dates.format(last, arg(3), "HH:mm:ss")?)
        print(text(dates.difference(first, last) + 1))
    }
    if op == "cases" {
        print(strings.snake(input)?)
        print(strings.kebab(input)?)
        print(strings.camel(input)?)
        print(strings.studly(input)?)
        print(strings.slug(input)?)
        print(strings.upper(input)?)
        print(strings.lower(input)?)
    }
    if op == "spaces" { print(strings.squish(strings.trim(input)?)?) }
    if op == "parts" {
        pieces = strings.split(input, arg(3))?
        print(pieces)
        print(strings.join(pieces, "|")?)
        print(strings.before(input, arg(3))?)
        print(strings.after(input, arg(3))?)
    }
    if op == "replace" { print(strings.replace(input, arg(3), arg(4))?) }
    if op == "join" { print(strings.join(input, ".")?) }
    if op == "chars" {
        print(text(strings.length(input)))
        print(strings.mask(input, "*", 1, 2)?)
        print(strings.take(input, 2)?)
        print(strings.reverse(input)?)
        print(strings.padLeft(input, 6, ".")?)
        print(strings.padRight(input, 6, ".")?)
        print(strings.padBoth(input, 7, ".")?)
        if !strings.startsWith(input, "A") || !strings.endsWith(input, "B") { fail("bad boundaries") }
    }
    if op == "huge" { print(strings.padLeft(input, 18446744073709551615, "x")?) }
    if op == "fill" { print(strings.padBoth(input, 3, "ab")?) }
    if op == "random" {
        id = strings.uuid()
        if !strings.isUuid(id) || strings.isUuid("invalid") { fail("UUID validation failed") }
        print(id)
        print(strings.random(32)?)
    }
    if op == "badRandom" { print(strings.random(4097)?) }
}
"""


class Utilities(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        SCRATCH.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(prefix="utility-fixture-", dir=SCRATCH)
        cls.addClassCleanup(tmp.cleanup)
        cls.root = Path(tmp.name)
        cls.program = cls.root / "compiled"
        for name in ("dates", "strings", "support", "web", "validate", "accept", "input", "lottery"):
            shutil.copyfile(HERE / f"starter/{name}.vel", cls.root / f"{name}.vel")
        (cls.root / "main.vel").write_text(PROGRAM)
        compile_app(cls.root, cls.program)

    def invoke(self, *args, error=None, mode="testing"):
        env = {"HOME": str(self.root), "TMPDIR": str(self.root), "VELA_ENV": mode}
        result = subprocess.run([self.program, *args], env=env, cwd=self.root, timeout=10,
                                text=True, capture_output=True)
        self.assertEqual(result.returncode == 0, not error, result.stderr[:300])
        if error:
            self.assertIn(error, result.stderr)
        return result.stdout.removesuffix("\n")

    def test_deterministic_draws(self):
        self.invoke("lottery")
        self.invoke("lottery", mode="production", error="VELA_ENV=testing")
        for value in ("[]", "true", "[1]", "[false, null]", "[{}]", "[true," + "false," * 255 + "true]"):
            self.invoke("fix", value, error="lottery")

    def test_calendar(self):
        self.assertEqual(self.invoke("iso", "1970-01-01"), "1970-01-01T00:00:00Z")
        self.assertEqual(self.invoke("iso", "2024-02-29T04:30:59.999+04:30"), "2024-02-29T00:00:59Z")
        self.assertEqual(self.invoke("iso", "2024-12-31T23:59:59-01:00"), "2025-01-01T00:59:59Z")
        self.assertEqual(self.invoke("shift", "2024-01-31", "month", "UTC").splitlines()[0],
                         "2024-02-29T00:00:00Z")
        self.assertEqual(self.invoke("shift", "2024-03-10T00:00:00-05:00", "day", "America/New_York"),
                         "2024-03-11T04:00:00Z\n82800")
        self.assertEqual(self.invoke("day", "2024-11-03T12:00:00Z", "America/New_York"),
                         "00:00:00\n23:59:59\n90000")
        for value in ("2024-04-31", "2023-02-29", "2024-02-29T24:00:00Z", "2024-02-29T00:60:00Z"):
            self.invoke("iso", value, error="calendar date")
        self.invoke("iso", "1970-01-01T00:00:00+15:01", error="offset")
        self.invoke("iso", "2024-02-03T00:00:00", error="ISO date")
        self.invoke("iso", "1969-12-31", error="supported range")
        self.invoke("shift", "2024-03-12", "month", "Unknown/Zone", error="time zone")
        self.invoke("subtract", error="supported range")

    def test_clock(self):
        self.assertEqual(self.invoke("clock"), "901250\n903\n900")
        self.invoke("clock", error="testing", mode="production")
        self.invoke("overflow", error="supported range")
        self.invoke("wait", mode="production", error="five seconds")

    def test_request_clock_isolation(self):
        database = self.root / "test.sqlite3"
        prepare(database)
        with patch.dict(os.environ, HOME=str(self.root)), local_server(self.root, self.program, database, isolated=True) as host:
            def clock(path):
                client = HTTPConnection(*host, timeout=5)
                try:
                    client.request("GET", path)
                    response = client.getresponse()
                    self.assertEqual(response.status, 200)
                    return json.loads(response.read())
                finally:
                    client.close()
            self.assertTrue(clock("/pinned"))
            self.assertFalse(clock("/draw"))
            self.assertEqual(clock("/frozen"), 0)
            for _ in range(5):
                self.assertGreater(clock("/live"), 1000)

    def test_text(self):
        self.assertEqual(self.invoke("spaces", "  São \n\t Jorge  "), "São Jorge")
        self.assertEqual(self.invoke("cases", "HTTPServer São").splitlines(),
                         ["http_server_são", "http-server-são", "httpServerSão", "HttpServerSão",
                          "httpserver-sao", "HTTPSERVER SÃO", "httpserver são"])
        out = self.invoke("parts", "Pico::Faial::::Corvo", "::").splitlines()
        self.assertEqual(json.loads(out[0]), ["Pico", "Faial", "", "Corvo"])
        self.assertEqual(out[1:], ["Pico|Faial||Corvo", "Pico", "Faial::::Corvo"])
        self.assertEqual(self.invoke("replace", "a.b.c", ".", "$1"), "a$1b$1c")
        text = "Ae\u0301👨‍👩‍👧B"
        self.assertEqual(self.invoke("chars", text).splitlines(),
                         ["4", "A**B", "Ae\u0301", "B👨‍👩‍👧e\u0301A", ".." + text, text + "..", "." + text + ".."])
        self.invoke("join", '["a",3]', error="string array")
        self.invoke("parts", "abc", "", error="delimiter")
        self.invoke("replace", "x" * 1000, "x", "y" * 300, error="too large")
        self.invoke("fill", "z", error="fill character")
        self.invoke("huge", "a", error="padding width")

    def test_random(self):
        identity, text = self.invoke("random").splitlines()
        self.assertEqual(UUID(identity).version, 4)
        self.assertRegex(text, "^[a-zA-Z0-9]{32}$")
        self.invoke("badRandom", error="4096")


if __name__ == "__main__":
    unittest.main()
