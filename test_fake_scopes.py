"""Nested fakes preserve outer calls and pending replies on both exits."""

import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from build import HERE, SCRATCH, compile_app

APP = r'''import testing
import services

fn record(where: string) -> Result {
    return services.serviceRecord("http", "POST", where, "body")
}

fn emptyScope() -> Result {
    return testing.assertCount("http", "POST", 0)
}

fn main() {
    if arg(1) == "disabled" {
        denied = testing.fakeFor("http", fn[]() { return success("") })
        if denied.ok { fail("Unexpected fake") }
        return
    }
    testing.fake("http")?
    testing.reply("GET", "/first", 200, "a")?
    record("outer")?
    result = testing.fakeFor("http", fn[]() {
        testing.assertConsumed("http")?
        testing.assertCount("http", "POST", 0)?
        record("inner")?
        testing.fakeFor("http", emptyScope)?
        testing.assertCount("http", "POST", 1)?
        return failure("intentional")
    })
    if result.ok || result.error != "intentional" { fail("lost failure") }
    pending = testing.assertConsumed("http")
    if pending.ok { fail("lost outer reply") }
    testing.assertCount("http", "POST", 1)?
    testing.assertRecorded("http", "POST", fn[](target, payload) {
        return success(target == "outer" && payload == "body")
    })?
    testing.fakeFor("queue", fn[]() { return testing.assertCount("queue", "", 0) })?
    absent = testing.recorded("queue", "")
    if absent.ok { fail("leaked scope") }
}
'''


class FakeScopes(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        SCRATCH.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(dir=SCRATCH)
        cls.addClassCleanup(tmp.cleanup)
        cls.base = Path(tmp.name)
        cls.exe = cls.base / "scopes"
        for name in ("testing.vel", "services.vel"):
            shutil.copyfile(HERE / "starter" / name, cls.base / name)
        (cls.base / "main.vel").write_text(APP)
        compile_app(cls.base, cls.exe)

    def invoke(self, env, op):
        result = subprocess.run([self.exe, op], cwd=self.base, timeout=15, text=True, capture_output=True,
                                env={"PATH": os.environ["PATH"], "VELA_ENV": env})
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_returned_failure_restores_calls_and_unconsumed_replies(self):
        self.invoke("testing", "nested")

    def test_no_production_scope(self):
        self.invoke("production", "disabled")
