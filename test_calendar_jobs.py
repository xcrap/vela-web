"""Calendar schedules run once on the selected local day, including DST folds."""
import argparse
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime
import io
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from build import HERE, SCRATCH, compile_app
from service import calendar_jobs
import services


class CalendarJobs(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        SCRATCH.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(dir=SCRATCH)
        cls.addClassCleanup(tmp.cleanup)
        cls.app = Path(tmp.name)
        cls.program = cls.app / 'program'
        for name in ('schedule', 'services', 'support'):
            shutil.copyfile(HERE / f'starter/{name}.vel', cls.app / f'{name}.vel')
        (cls.app / 'main.vel').write_text("""
import schedule
fn main() {
    schedule.at(arg(1), "azores", "notify", "private", arg(2), arg(3), arg(4), 0)?
    schedule.monthly(arg(1), "first", "notify", "month", "00:30", "UTC", 1)?
}""")
        compile_app(cls.app, cls.program)

    def setUp(self):
        env = patch.dict(os.environ, {'VELA_QUEUE_DRIVER': 'sqlite'})
        env.start()
        self.addCleanup(env.stop)
        self.database = self.app / self._testMethodName
        services.prepare(self.database)
        self.db = sqlite3.connect(self.database)
        self.addCleanup(self.db.close)
        self.parser = argparse.ArgumentParser()
        services.add_commands(self.parser.add_subparsers(dest='command'))

    def cli(self, op, *args):
        with redirect_stdout(io.StringIO()) as output:
            services.run(self.parser.parse_args([op, str(self.app), *args]), self.app, self.database)
        return output.getvalue()

    def tick(self, stamp):
        return services.tick(self.db, int(datetime.fromisoformat(stamp + '+00:00').timestamp()))

    def test_calendar_api_and_dst_fold(self):
        subprocess.run([self.program, self.database, '00:30', 'Atlantic/Azores', '7'], check=True)
        self.assertEqual(self.tick('2024-10-25T00:30'), 0)
        self.assertEqual(self.tick('2024-10-27T00:29'), 0)
        self.assertEqual(self.tick('2024-10-27T00:30'), 1)
        self.assertEqual(self.tick('2024-10-27T00:30'), 0)
        with self.db:
            self.db.execute('DELETE FROM _vx_jobs')
        self.assertEqual(self.tick('2024-10-27T01:30'), 0)
        self.assertEqual(self.tick('2024-11-01T00:30'), 1)
        self.assertEqual(self.db.execute('SELECT payload FROM _vx_jobs').fetchall(), [('month',)])
        self.assertNotIn('private', self.cli('schedule:list'))

    def test_skip_missing_hour_and_coalesce_pending(self):
        self.cli('schedule:at', 'local', 'notify', 'hello', '00:30', '--timezone', 'Atlantic/Azores')
        self.assertEqual(self.tick('2024-03-31T00:30'), 0)
        self.assertEqual(self.tick('2024-04-01T00:30'), 1)
        self.assertEqual(self.tick('2024-04-02T00:30'), 0)
        self.cli('schedule:remove-at', 'local')
        self.assertEqual(self.db.execute('SELECT count(*) FROM _vx_calendar').fetchone()[0], 0)

    def test_unavailable_zone_does_not_block_other_jobs(self):
        self.cli('schedule:at', 'local', 'notify', 'hello', '00:30')
        self.cli('schedule:at', 'missing', 'notify', 'private', '00:30')
        with self.db:
            self.db.execute("UPDATE _vx_calendar SET zone='Local/Unavailable' WHERE task='missing'")
        with redirect_stderr(io.StringIO()) as errors:
            self.assertEqual(self.tick('2024-11-01T00:30'), 1)
        self.assertIn('Local/Unavailable', errors.getvalue())
        self.assertEqual(self.db.execute("SELECT payload FROM _vx_jobs").fetchall(), [('hello',)])

    def test_invalid_calendar(self):
        for clock, zone, days in [('23:60', 'UTC', '1'), ('25:00', 'UTC', '1'),
                                  ('12:00', 'UTC', '8'), ('12:00', 'No/Such_Zone', '1')]:
            with self.assertRaises((ValueError, sqlite3.IntegrityError)):
                self.cli('schedule:at', 'bad', 'notify', 'x', clock, '--timezone', zone, '--days', days)
            result = subprocess.run([self.program, self.database, clock, zone, days], capture_output=True)
            self.assertNotEqual(result.returncode, 0)

    def test_remote_tick_only_retries_explicitly_stale_samples(self):
        requests = []

        def call(op, *args):
            requests.append((op, *args))
            if op == "schedule:clock":
                return '{"now":60,"zones":{"UTC":true}}'
            return "stale" if len(requests) == 2 else "1"

        self.assertEqual(calendar_jobs.tick_remote(call), "1")
        self.assertEqual([r[0] for r in requests], ["schedule:clock", "schedule:run"] * 2)
        self.assertIn("00:01", requests[1][2])
        requests.clear()

        def ambiguous(op, *args):
            if op == "schedule:clock":
                return call(op)
            raise TimeoutError("no response")

        with self.assertRaises(TimeoutError):
            calendar_jobs.tick_remote(ambiguous)
        self.assertEqual(requests, [("schedule:clock",)])
