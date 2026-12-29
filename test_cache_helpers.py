"""Compile starter/cache.vel and check stale refresh leases, request memos and counters."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import services
from build import compile_app

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
SCRATCH = ROOT / ".build"

PROGRAM = """
import cache
import scan
import services

fn source(db: string, key: string) -> Result {
    body = readFile(db + ".source")?
    if body == "fail" { return failure("loader failed") }
    return success(key + "=" + body)
}

fn amount(s: string) -> i64 {
    n = scan.integer(s, 0)
    if s == "" || n.end != s.len { fail("bad amount") }
    return n.value
}

fn show(entry: cache.Entry) {
    state = "stale"
    if entry.fresh { state = "fresh" }
    print(entry.value + "|" + state + "|" + entry.lease)
}

fn yes(flag: bool) -> string {
    if flag { return "true" }
    return "false"
}

fn main() {
    op = arg(1)
    if op == "--job" || op == "--job-stdin" {
        if arg(2) != "cacheRefresh" { fail("unknown job") }
        db = arg(4)
        payload = arg(3)
        if op == "--job-stdin" { payload = services.jobInput()? }
        cache.revalidate(db, payload, fn[db](key) { return source(db, key) })?
        return
    }
    db = arg(2)
    if op == "flex" {
        print(cache.flexible(db, "report", 60, 600, "cacheRefresh", fn[db](key) { return source(db, key) })?)
    }
    if op == "lookup" {
        entry = cache.lookup(db, "report", 30)?
        show(entry)
    }
    if op == "store" { cache.store(db, "report", arg(3), 60, 600)? }
    if op == "refresh" { print(yes(cache.refresh(db, "report", arg(3), arg(4), 60, 600)?)) }
    if op == "release" { cache.release(db, "report", arg(3))? }
    if op == "forget" { cache.forget(db, "report")? }
    if op == "badFresh" { cache.store(db, "report", "x", 0, 10)? }
    if op == "badStale" { cache.store(db, "report", "x", 60, 31_536_001)? }
    if op == "badKey" { cache.lookup(db, "", 30)? }
    if op == "longKey" {
        key = "k"
        while key.len <= 1024 { key = key + key }
        cache.increment(db, key, 1, 60)?
    }
    if op == "badLease" { cache.refresh(db, "report", "short", "x", 60, 600)? }
    if op == "badLeaseTime" { cache.lookup(db, "report", 0)? }
    if op == "badHandler" { cache.flexible(db, "report", 60, 600, "bad job", fn[db](key) { return source(db, key) })? }
    if op == "badPayload" { cache.revalidate(db, "{\\"key\\":\\"report\\",\\"lease\\":\\"x\\",\\"fresh\\":60,\\"stale\\":600}", fn[db](key) { return source(db, key) })? }
    if op == "incr" { print(text(cache.increment(db, arg(3), amount(arg(4)), 60)?)) }
    if op == "decr" { print(text(cache.decrement(db, arg(3), amount(arg(4)), 60)?)) }
    if op == "badTTL" { cache.increment(db, "hits", 1, 0)? }
    if op == "count" { print(text(cache.counter(db, arg(3))?)) }
    if op == "reset" { cache.resetCounter(db, arg(3))? }
    if op == "memo" {
        seen = dict()
        values = stringVector()
        first = cache.memo(mut seen, mut values, "a", fn[db](key) {
            n = cache.increment(db, "loads:" + key, 1, 3600)?
            return success(key + text(n))
        })?
        again = cache.memo(mut seen, mut values, "a", fn[db](key) {
            n = cache.increment(db, "loads:" + key, 1, 3600)?
            return success(key + text(n))
        })?
        failed = cache.memo(mut seen, mut values, "b", fn[](key) { return failure("loader failed") })
        other = cache.memo(mut seen, mut values, "b", fn[db](key) {
            n = cache.increment(db, "loads:" + key, 1, 3600)?
            return success(key + text(n))
        })?
        cache.memoForget(mut seen, "a")
        reloaded = cache.memo(mut seen, mut values, "a", fn[db](key) {
            n = cache.increment(db, "loads:" + key, 1, 3600)?
            return success(key + text(n))
        })?
        cache.memoPut(mut seen, mut values, "b", "override")?
        put = cache.memo(mut seen, mut values, "b", fn[](key) { return failure("not reused") })?
        empty = cache.memo(mut seen, mut values, "", fn[](key) { return success("never") })
        print(first + " " + again + " " + failed.error + " " + other + " " + reloaded + " " + put + " " + empty.error)
    }
}
"""


class CacheHelpers(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        SCRATCH.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(prefix="cache-", dir=SCRATCH)
        cls.addClassCleanup(tmp.cleanup)
        cls.app = Path(tmp.name)
        cls.program = cls.app / "fixture"
        for name in ("cache.vel", "services.vel"):
            shutil.copyfile(HERE / "starter" / name, cls.app / name)
        (cls.app / "main.vel").write_text(PROGRAM)
        compile_app(cls.app, cls.program)
        cls.parser = argparse.ArgumentParser()
        services.add_commands(cls.parser.add_subparsers(dest="command"))

    def setUp(self):
        env = patch.dict(os.environ, {k: v for k, v in os.environ.items() if not k.startswith("VELA_")}, clear=True)
        env.start()
        self.addCleanup(env.stop)
        self.database = self.app / (self._testMethodName + ".sqlite3")
        self.source = Path(str(self.database) + ".source")
        self.source.write_text("v1")
        services.prepare(self.database)
        self.db = sqlite3.connect(self.database)
        self.addCleanup(self.db.close)

    def sql(self, statement, *args):
        with self.db:
            return self.db.execute(statement, args).fetchall()

    def invoke(self, name, *args, error=None):
        p = subprocess.run([self.program, name, str(self.database), *args], capture_output=True, timeout=10)
        self.assertEqual(p.returncode == 0, not error, p)
        if error:
            self.assertIn(error, p.stderr.decode())
        return p.stdout.decode().removesuffix("\n")

    def many(self, name, count, *args):
        with ThreadPoolExecutor(max_workers=8) as pool:
            return list(pool.map(lambda _: self.invoke(name, *args), range(count)))

    def work(self):
        parsed = self.parser.parse_args(["queue:work", str(self.app)])
        with redirect_stdout(io.StringIO()):
            services.run(parsed, self.app, self.database, self.program)

    def jobs(self):
        return self.sql("SELECT name, payload, dedupe FROM _vx_jobs WHERE failed_at IS NULL")

    def make_stale(self):
        self.sql("UPDATE _vx_swr SET fresh_until=unixepoch()")

    def test_miss_fresh_and_expiry(self):
        self.invoke("lookup", error="cache miss")
        self.assertEqual(self.invoke("flex"), "report=v1")
        self.source.write_text("v2")
        self.assertEqual(self.invoke("flex"), "report=v1")
        self.assertEqual(self.invoke("lookup"), "report=v1|fresh|")
        self.assertEqual(self.jobs(), [])
        windows = self.sql("SELECT stale_until-fresh_until, fresh_until-unixepoch() FROM _vx_swr")[0]
        self.assertEqual(windows[0], 600)
        self.assertIn(windows[1], (59, 60))
        self.sql("UPDATE _vx_swr SET fresh_until=unixepoch()-1, stale_until=unixepoch()")
        self.assertEqual(self.invoke("flex"), "report=v2")
        self.assertEqual(self.jobs(), [])
        self.invoke("forget")
        self.invoke("lookup", error="cache miss")
        self.source.write_text("fail")
        self.invoke("flex", error="loader failed")
        self.invoke("lookup", error="cache miss")

    def test_single_stale_lease(self):
        self.invoke("store", "old")
        self.make_stale()
        reads = [r.split("|") for r in self.many("lookup", 16)]
        self.assertEqual({r[0] for r in reads}, {"old"})
        self.assertEqual({r[1] for r in reads}, {"stale"})
        leases = [r[2] for r in reads if r[2]]
        self.assertEqual(len(leases), 1)
        lease = leases[0]
        self.assertRegex(lease, "^[0-9a-f]{32}$")
        self.invoke("release", lease)
        second = self.invoke("lookup").split("|")[2]
        self.assertNotIn(second, ("", lease))
        self.assertEqual(self.invoke("refresh", lease, "late"), "false")
        self.sql("UPDATE _vx_swr SET lease_until=unixepoch()")
        self.assertEqual(self.invoke("refresh", second, "expired unclaimed"), "false")
        third = self.invoke("lookup").split("|")[2]
        self.assertNotIn(third, ("", second))
        self.assertEqual(self.invoke("refresh", second, "expired"), "false")
        self.assertEqual(self.invoke("refresh", third, "new"), "true")
        self.assertEqual(self.invoke("lookup"), "new|fresh|")
        self.assertEqual(self.invoke("refresh", third, "replay"), "false")
        self.make_stale()
        fourth = self.invoke("lookup").split("|")[2]
        self.invoke("store", "writer")
        self.assertEqual(self.invoke("refresh", fourth, "loser"), "false")
        self.assertEqual(self.invoke("lookup"), "writer|fresh|")

    def test_deferred_refresh_job(self):
        self.assertEqual(self.invoke("flex"), "report=v1")
        self.source.write_text("v2")
        self.make_stale()
        self.assertEqual(set(self.many("flex", 12)), {"report=v1"})
        jobs = self.jobs()
        self.assertEqual(len(jobs), 1)
        name, payload, dedupe = jobs[0]
        body = json.loads(payload)
        self.assertEqual((name, dedupe), ("cacheRefresh", "job:cache:" + body["lease"]))
        self.assertEqual((body["key"], body["fresh"], body["stale"]), ("report", 60, 600))
        self.assertEqual(self.sql("SELECT lease FROM _vx_swr"), [(body["lease"],)])
        self.assertEqual(self.invoke("flex"), "report=v1")
        self.assertEqual(len(self.jobs()), 1)
        self.work()
        self.assertEqual(self.jobs(), [])
        self.assertEqual(self.invoke("lookup"), "report=v2|fresh|")
        self.assertEqual(self.sql("SELECT lease, lease_until FROM _vx_swr"), [(None, 0)])

    def test_pending_refresh_does_not_block_a_new_lease(self):
        self.invoke("flex")
        self.make_stale()
        self.invoke("flex")
        old = json.loads(self.jobs()[0][1])["lease"]
        self.sql("UPDATE _vx_swr SET lease_until=unixepoch()")
        self.assertEqual(self.invoke("flex"), "report=v1")
        self.assertEqual(len({job[2] for job in self.jobs()}), 2)
        self.assertEqual(self.invoke("refresh", old, "late"), "false")
        self.source.write_text("updated")
        self.work()
        self.assertEqual(self.invoke("lookup"), "report=updated|fresh|")

    def test_stale_expiry_and_cache_clear(self):
        self.invoke("store", "old")
        self.make_stale()
        lease = self.invoke("lookup").split("|")[2]
        self.sql("UPDATE _vx_swr SET stale_until=unixepoch()")
        self.assertEqual(self.invoke("refresh", lease, "revived"), "false")
        self.invoke("store", "new")
        self.invoke("incr", "hits", "4")
        self.sql("INSERT INTO _vx_counters VALUES ('hits',7,unixepoch()+3600)")
        args = self.parser.parse_args(["cache:clear", str(self.app)])
        services.run(args, self.app, self.database)
        self.assertEqual(self.invoke("count", "hits"), "0")
        self.invoke("lookup", error="cache miss")
        self.assertEqual(self.sql("SELECT n FROM _vx_counters"), [(7,)])

    def test_failed_refresh_keeps_stale_value(self):
        self.invoke("flex")
        self.source.write_text("fail")
        self.make_stale()
        self.assertEqual(self.invoke("flex"), "report=v1")
        lease = json.loads(self.jobs()[0][1])["lease"]
        with self.assertRaises(ValueError):
            self.work()
        self.assertEqual(self.sql("SELECT value, lease FROM _vx_swr"), [("report=v1", lease)])
        self.assertEqual(self.invoke("flex"), "report=v1")
        self.source.write_text("v3")
        self.sql("UPDATE _vx_jobs SET available_at=0")
        self.work()
        self.assertEqual(self.invoke("lookup"), "report=v3|fresh|")

    def test_counters(self):
        totals = self.many("incr", 24, "hits", "1")
        self.assertCountEqual(totals, [str(i) for i in range(1, 25)])
        self.assertEqual(self.invoke("count", "hits"), "24")
        self.assertEqual(self.invoke("count", "other"), "0")
        self.assertEqual(self.invoke("incr", "other", "-3"), "-3")
        self.assertEqual(self.invoke("decr", "hits", "4"), "20")
        deadline = self.sql("SELECT expires_at FROM _vx_cache_counters WHERE key='hits'")
        self.sql("UPDATE _vx_cache_counters SET expires_at=expires_at-30 WHERE key='hits'")
        self.invoke("incr", "hits", "1")
        self.assertEqual(self.sql("SELECT expires_at FROM _vx_cache_counters WHERE key='hits'"),
                         [(deadline[0][0] - 30,)])
        self.sql("UPDATE _vx_cache_counters SET expires_at=unixepoch() WHERE key='hits'")
        self.assertEqual(self.invoke("count", "hits"), "0")
        self.assertEqual(self.invoke("incr", "hits", "2"), "2")
        self.assertEqual(self.invoke("count", "other"), "-3")
        self.invoke("reset", "other")
        self.assertEqual(self.invoke("count", "other"), "0")
        self.assertEqual(self.invoke("incr", "big", "9223372036854775807"), "9223372036854775807")
        self.invoke("incr", "big", "1", error="cache counter overflow")
        self.assertEqual(self.invoke("count", "big"), "9223372036854775807")
        self.assertEqual(self.invoke("decr", "low", "9223372036854775807"), "-9223372036854775807")
        self.invoke("decr", "low", "2", error="cache counter overflow")
        self.invoke("decr", "low", "-9223372036854775808", error="cache counter overflow")
        self.assertEqual(self.invoke("count", "low"), "-9223372036854775807")

    def test_request_memo(self):
        self.assertEqual(self.invoke("memo"), "a1 a1 loader failed b1 a2 override invalid cache key")
        self.assertEqual(self.invoke("memo"), "a3 a3 loader failed b2 a4 override invalid cache key")
        self.assertEqual(self.invoke("count", "loads:a"), "4")

    def test_bounds(self):
        self.invoke("badFresh", error="invalid cache TTL")
        self.invoke("badStale", error="invalid cache TTL")
        self.invoke("badTTL", error="invalid cache TTL")
        self.invoke("badKey", error="invalid cache key")
        self.invoke("longKey", error="invalid cache key")
        self.invoke("badLease", error="invalid cache lease")
        self.invoke("badLeaseTime", error="invalid cache lease")
        self.invoke("badHandler", error="invalid refresh handler")
        self.invoke("store", "kept")
        self.invoke("badPayload", error="invalid cache lease")
        self.assertEqual(self.invoke("lookup"), "kept|fresh|")
        # No invalid operation created a row. Reading a miss installs the table lazily.
        self.assertEqual(self.invoke("count", "hits"), "0")
        self.assertEqual(self.sql("SELECT COUNT(*) FROM _vx_cache_counters"), [(0,)])


if __name__ == "__main__":
    unittest.main()
