"""The compiled batch API and the worker share the same durable state."""
import argparse
from contextlib import redirect_stdout
import io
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

PLAN = '[{"name":"first","payload":"one","tries":1},{"name":"second","payload":"two"}]'
PROGRAM = """
import batches
import sqlite

fn main() {
    op = arg(1)
    if op == "--job" {
        sqlite.exec(arg(4), "INSERT INTO results VALUES (?,?)", arg(2), arg(3))?
    }
    if op == "chain" { batches.chain(arg(2), "daily", arg(3))? }
    if op == "batch" { batches.dispatch(arg(2), "daily", arg(3), arg(4) == "allow")? }
    if op == "add" { batches.add(arg(2), "daily", "extra", arg(3))? }
    if op == "after" { batches.after(arg(2), "daily", arg(3), arg(4))? }
    if op == "status" { print(batches.status(arg(2), "daily")?) }
    if op == "cancel" { batches.cancel(arg(2), "daily")? }
    if op == "retry" { batches.retry(arg(2), "daily")? }
    if op == "forget" { batches.forget(arg(2), "daily")? }
}
"""


class JobBatches(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        SCRATCH.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(dir=SCRATCH)
        cls.addClassCleanup(tmp.cleanup)
        cls.app = Path(tmp.name)
        cls.program = cls.app / 'program'
        for name in ('batches', 'services'):
            shutil.copyfile(HERE / f'starter/{name}.vel', cls.app / f'{name}.vel')
        (cls.app / 'main.vel').write_text(PROGRAM)
        compile_app(cls.app, cls.program)
        cls.parser = argparse.ArgumentParser()
        services.add_commands(cls.parser.add_subparsers(dest='command'))

    def setUp(self):
        env = patch.dict(os.environ, {'VELA_ENV': 'testing', 'VELA_QUEUE_DRIVER': 'sqlite'})
        env.start()
        self.addCleanup(env.stop)
        self.database = self.app / self._testMethodName
        services.prepare(self.database)
        self.db = sqlite3.connect(self.database)
        self.addCleanup(self.db.close)
        self.db.execute('CREATE TABLE results(name,payload)')

    def cli(self, op, *args):
        with redirect_stdout(io.StringIO()) as output:
            services.run(self.parser.parse_args([op, str(self.app), *args]), self.app, self.database, self.program)
        return output.getvalue()

    def api(self, *args, fail=False):
        result = subprocess.run([self.program, args[0], self.database, *args[1:]], capture_output=True,
                                text=True, timeout=10)
        self.assertEqual(result.returncode == 0, not fail, result)
        return result.stdout.strip()

    def test_chain_preserves_order_on_failure_and_retry(self):
        self.api('chain', PLAN)
        self.api('chain', PLAN)
        self.api('batch', PLAN, fail=True)
        first = services.reserve(self.db)
        self.assertIsNone(services.reserve(self.db))
        services.finish(self.db, first, 'exit status 1')
        self.assertIsNone(services.reserve(self.db))
        self.assertEqual(json.loads(self.api('status'))['failed'], 1)
        self.api('retry')
        self.cli('queue:work', '--concurrency', '4', '--limit', '8')
        self.assertEqual(self.db.execute('SELECT * FROM results ORDER BY rowid').fetchall(),
                         [('first', 'one'), ('second', 'two')])
        self.assertEqual(json.loads(self.api('status'))['state'], 'done')
        self.api('forget')
        self.api('status', fail=True)

    def test_once_only_hooks_and_late_registration(self):
        self.api('batch', PLAN)
        self.api('after', 'done', 'complete')
        self.api('after', 'failed', 'repair')
        self.api('after', 'failed', 'bad name', fail=True)
        job = services.reserve(self.db)
        services.finish(self.db, job, 'failed')
        self.assertEqual(services.reserve(self.db).name, 'repair')
        self.api('retry')
        self.cli('queue:work')
        self.api('after', 'done', 'complete')
        self.api('after', 'done', 'late')
        self.cli('queue:work')
        self.assertEqual(self.db.execute("SELECT name,payload FROM results WHERE payload='daily' "
                                         "ORDER BY rowid").fetchall(), [('complete', 'daily'), ('late', 'daily')])
        self.assertIsNone(services.reserve(self.db))

    def test_hooks_hold_batch_key_until_acknowledged(self):
        plan = '[{"name":"first"}]'
        self.api('chain', plan)
        self.api('after', 'done', 'complete')
        services.finish(self.db, services.reserve(self.db), None)
        with self.db:
            self.db.execute("UPDATE _vx_batches SET finished_at=0")
            self.db.execute("UPDATE _vx_jobs SET tries=1 WHERE name='complete'")
        self.assertEqual(self.cli('batch:prune', '--hours', '1').strip(), '0')
        hook = services.reserve(self.db)
        self.api('forget', fail=True)
        services.finish(self.db, hook, 'failed')
        with self.assertRaises(ValueError):
            self.cli('batch:forget', 'daily')
        self.cli('queue:retry', str(hook.number))
        services.finish(self.db, services.reserve(self.db), None)
        self.api('forget')
        self.api('chain', plan)
        self.assertEqual(json.loads(self.api('status'))['completed'], 0)

    def test_parallel_add_cancel_and_fence(self):
        self.api('batch', PLAN)
        first, second = services.reserve(self.db), services.reserve(self.db)
        self.assertNotEqual(first.number, second.number)
        self.api('add', PLAN)
        self.api('add', PLAN)
        self.api('add', '[{"name":"different"}]', fail=True)
        self.assertEqual(json.loads(self.api('status'))['total'], 4)
        with self.assertRaises(ValueError):
            self.cli('queue:cancel', str(first.number))
        services.finish(self.db, first, None)
        self.api('cancel')
        with self.assertRaisesRegex(ValueError, 'lease expired'):
            services.finish(self.db, second, None)
        self.assertIsNone(services.reserve(self.db))
        status = json.loads(self.cli('batch:status', 'daily'))
        self.assertEqual((status['state'], status['completed'], status['cancelled']), ('cancelled', 1, 3))
        self.api('add', PLAN, fail=True)
        self.api('retry', fail=True)

    def test_lease_failure_and_independent_retry(self):
        self.cli('batch:start', 'daily', PLAN, '--allow-failures')
        first = services.reserve(self.db)
        with self.db:
            self.db.execute('UPDATE _vx_jobs SET available_at=0 WHERE id=?', (first.number,))
        second = services.reserve(self.db)
        self.assertEqual(second.name, 'second')
        services.finish(self.db, second, None)
        self.assertEqual(json.loads(self.api('status'))['state'], 'failed')
        self.cli('batch:retry', 'daily')
        replacement = services.reserve(self.db)
        self.assertEqual(replacement.number, first.number)
        with self.assertRaisesRegex(ValueError, 'lease expired'):
            services.finish(self.db, first, None)
        services.finish(self.db, replacement, None)
        self.assertEqual(json.loads(self.api('status'))['completed'], 2)
        self.cli('batch:prune', '--hours', '1')
        self.api('status')
        with self.db:
            self.db.execute('UPDATE _vx_batches SET finished_at=0')
        self.cli('batch:prune', '--hours', '1')
        self.api('status', fail=True)

    def test_reject_invalid_submissions_atomically(self):
        for bad in ['', '[]', '{}', 'null', '[', '[{}]', '[1]', '[{"name":0}]', '[{"name":"a","tries":1.0}]', '[{"name":"a"},{"name":"oops /"}]',
                    '[{"name":"a","tries":-1}]', '[{"name":"a","payload":false}]',
                    '[{"name":"a","typo":1}]', '[{"name":"a","name":"b"}]']:
            self.api('batch', bad, fail=True)
        self.assertIsNone(services.reserve(self.db))
        self.api('status', fail=True)
        self.api('batch', PLAN)
        self.api('forget', fail=True)
        with patch.dict(os.environ, {'VELA_QUEUE_DRIVER': 'sqs'}):
            self.api('status', fail=True)
            with self.assertRaises(ValueError):
                self.cli('batch:cancel', 'daily')
