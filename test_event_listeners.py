"""Debounced listeners, delayed and staged dispatch and selective event fakes."""
import json
import os
import shutil
import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from build import HERE, SCRATCH, compile_app
import services

PROGRAM = """
import events
import scan
import testing

fn number(s: string) -> u64 {
    n = scan.integer(s, 0)
    return u64(n.value)
}

fn main() {
    op = arg(1)
    db = arg(2)
    if op == "listen" { events.listen(db, arg(3), arg(4))? }
    if op == "debounce" { events.debounce(db, arg(3), arg(4), number(arg(5)))? }
    if op == "forget" { events.forget(db, arg(3), arg(4))? }
    if op == "emit" { events.emit(db, arg(3), arg(4))? }
    if op == "later" { events.emitLater(db, arg(3), arg(4), number(arg(5)))? }
    if op == "keyed" { events.dispatch(db, arg(3), arg(4), arg(5), number(arg(6)))? }
    if op == "tx" {
        pending = stringVector()
        events.stage(mut pending, "order.paid", arg(3), "", 0)?
        events.stage(mut pending, "order.shipped", arg(4), "", 5)?
        events.commit(db, mut pending)?
        print(text(pending.len))
    }
    if op == "only" {
        events.fakeOnly(arg(3))?
        print(events.faked("order.paid")?)
        print(events.faked("order.shipped")?)
        events.emit(db, "order.paid", "p")?
        events.emit(db, "order.shipped", "s")?
        print(testing.recorded("event", "order.paid")?)
        print(testing.recorded("event", "order.shipped")?)
    }
    if op == "fakeall" {
        testing.fake("event")?
        pending = stringVector()
        events.stage(mut pending, "order.paid", "p", "", 0)?
        events.stage(mut pending, "order.shipped", "s", "k1", 5)?
        events.commit(db, mut pending)?
        print(testing.recorded("event", "")?)
    }
}
"""


class EventListeners(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        SCRATCH.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(dir=SCRATCH)
        cls.addClassCleanup(tmp.cleanup)
        cls.app = Path(tmp.name)
        cls.program = cls.app / 'program'
        for name in ('events', 'services', 'testing'):
            shutil.copyfile(HERE / f'starter/{name}.vel', cls.app / f'{name}.vel')
        (cls.app / 'main.vel').write_text(PROGRAM)
        compile_app(cls.app, cls.program)

    def setUp(self):
        env = patch.dict(os.environ, {'VELA_ENV': 'testing', 'VELA_QUEUE_DRIVER': 'sqlite'})
        env.start()
        self.addCleanup(env.stop)
        self.database = self.app / self._testMethodName
        services.prepare(self.database)
        self.db = sqlite3.connect(self.database)
        self.addCleanup(self.db.close)

    def run_op(self, *args, fail=False):
        result = subprocess.run([self.program, args[0], self.database, *args[1:]], capture_output=True,
                                text=True, timeout=10)
        self.assertEqual(result.returncode == 0, not fail, result)
        return result if fail else result.stdout.strip()

    def jobs(self):
        return self.db.execute("SELECT name,payload,dedupe IS NOT NULL,available_at-unixepoch() "
                               "FROM _vx_jobs ORDER BY id").fetchall()

    def assertDelay(self, actual, expected):
        self.assertTrue(expected - 2 <= actual <= expected, (actual, expected))

    def test_plain_listeners_need_no_rule_table(self):
        self.run_op('listen', 'a', 'h2')
        self.run_op('listen', 'a', 'h1')
        self.run_op('emit', 'a', 'p')
        self.assertEqual([j[:3] for j in self.jobs()], [('h1', 'p', 0), ('h2', 'p', 0)])
        self.assertIsNone(self.db.execute(
            "SELECT 1 FROM sqlite_master WHERE name='_vx_event_rules'").fetchone())
        self.run_op('emit', '#only', 'p', fail=True)
        self.run_op('emit', 'x' * 101, 'p', fail=True)

    def test_debounced_listener_replaces_pending_job(self):
        self.run_op('listen', 'a', 'audit')
        self.run_op('debounce', 'a', 'digest', '30')
        self.run_op('emit', 'a', 'one')
        self.run_op('emit', 'a', 'two')
        jobs = self.jobs()
        self.assertEqual([j[:3] for j in jobs],
                         [('audit', 'one', 0), ('digest', 'two', 1), ('audit', 'two', 0)])
        self.assertDelay(jobs[1][3], 30)
        self.run_op('keyed', 'a', 'k1', 'post-1', '0')
        self.run_op('keyed', 'a', 'k2', 'post-1', '10')
        rows = [j for j in self.jobs() if j[0] == 'digest']
        self.assertEqual([r[1] for r in rows], ['two', 'k2'])
        self.assertDelay(rows[1][3], 40)
        # A started occurrence keeps its payload.
        self.db.execute("UPDATE _vx_jobs SET attempts=1 WHERE name='digest' AND payload='two'")
        self.db.commit()
        self.run_op('emit', 'a', 'three')
        rows = [j[1] for j in self.jobs() if j[0] == 'digest']
        self.assertEqual(rows, ['two', 'k2'])
        self.run_op('debounce', 'a', 'digest', '0', fail=True)
        self.run_op('debounce', 'a', 'digest', '31536001', fail=True)

    def test_listen_and_forget_clear_the_window(self):
        self.run_op('debounce', 'a', 'd', '10')
        self.run_op('listen', 'a', 'd')
        self.assertEqual(self.db.execute("SELECT count(*) FROM _vx_event_rules").fetchone(), (0,))
        self.run_op('emit', 'a', 'x')
        self.run_op('emit', 'a', 'y')
        self.assertEqual([j[:3] for j in self.jobs()], [('d', 'x', 0), ('d', 'y', 0)])
        self.run_op('debounce', 'a', 'd', '10')
        self.run_op('forget', 'a', 'd')
        self.assertEqual(self.db.execute("SELECT count(*) FROM _vx_listeners").fetchone(), (0,))
        self.assertEqual(self.db.execute("SELECT count(*) FROM _vx_event_rules").fetchone(), (0,))

    def test_delayed_dispatch(self):
        self.run_op('listen', 'a', 'h')
        self.run_op('later', 'a', 'p', '120')
        jobs = self.jobs()
        self.assertEqual(jobs[0][:3], ('h', 'p', 0))
        self.assertDelay(jobs[0][3], 120)
        self.run_op('later', 'a', 'p', '31536001', fail=True)
        self.run_op('keyed', 'a', 'p', 'k' * 65, '0', fail=True)
        self.assertEqual(len(self.jobs()), 1)

    def test_transactional_dispatch_is_all_or_nothing(self):
        self.run_op('listen', 'order.paid', 'receipt')
        self.run_op('listen', 'order.shipped', 'tracking')
        self.assertEqual(self.run_op('tx', 'p', 's'), '0')
        jobs = self.jobs()
        self.assertEqual([j[:3] for j in jobs], [('receipt', 'p', 0), ('tracking', 's', 0)])
        self.assertDelay(jobs[1][3], 5)
        self.run_op('tx', 'p2', 'x' * 16385, fail=True)
        self.assertEqual(len(self.jobs()), 2)

    def test_selective_fakes_leave_other_events_real(self):
        self.run_op('listen', 'order.paid', 'receipt')
        self.run_op('listen', 'order.shipped', 'tracking')
        lines = self.run_op('only', 'order.paid').splitlines()
        self.assertEqual(lines[:2], ['true', 'false'])
        self.assertEqual(json.loads(lines[2]), [{'name': 'order.paid', 'target': '', 'payload': 'p'}])
        self.assertEqual(json.loads(lines[3]), [])
        self.assertEqual([j[:2] for j in self.jobs()], [('tracking', 's')])
        self.run_op('only', '#only', fail=True)

    def test_full_fake_records_after_commit(self):
        self.run_op('listen', 'order.paid', 'receipt')
        calls = json.loads(self.run_op('fakeall'))
        self.assertEqual(calls, [{'name': 'order.paid', 'target': '', 'payload': 'p'},
                                 {'name': 'order.shipped', 'target': 'k1@5', 'payload': 's'}])
        self.assertEqual(self.jobs(), [])

    def test_fakes_require_testing_environment(self):
        with patch.dict(os.environ, {'VELA_ENV': 'production'}):
            self.run_op('only', 'order.paid', fail=True)

    def test_distributed_queue_rejects_unsupported_dispatch(self):
        self.run_op('listen', 'a', 'h')
        with patch.dict(os.environ, {'VELA_QUEUE_DRIVER': 'redis'}):
            for args in (('debounce', 'a', 'd', '10'), ('later', 'a', 'p', '5'),
                         ('keyed', 'a', 'p', 'k', '0'), ('tx', 'p', 's')):
                result = self.run_op(*args, fail=True)
                self.assertIn('VELA_QUEUE_DRIVER=sqlite', result.stderr)
        self.assertEqual(self.jobs(), [])
        self.assertIsNone(self.db.execute(
            "SELECT 1 FROM sqlite_master WHERE name='_vx_event_rules'").fetchone())


if __name__ == '__main__':
    unittest.main()
