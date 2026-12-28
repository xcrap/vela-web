"""Offline app-key rotation against the actual SQLite starter tables."""

from contextlib import closing
import json
import sqlite3
import subprocess
import sys
import time
import unittest

from test_auth import ACCOUNT, HERE, AuthHarness
from test_auth_factors import BASE, PASSWORD, totp


class Rotation(AuthHarness):
    def enrollment(self, session):
        return self.request(200, BASE + "/enroll", *session, PASSWORD)[1]["secret"]

    def seeds(self):
        return self.db.execute("SELECT wrapped FROM auth_factors UNION ALL "
                               "SELECT wrapped FROM auth_enrollments").fetchall()

    def test_atomic_rotation_and_rollback(self):
        first = self.register()
        confirmed = self.enrollment(first)
        code = totp(confirmed, int(time.time()) // 30)
        self.request(200, BASE + "/confirm", *first, {"code": code})
        cookie, _ = self.request(201, "/auth/register", *self.session(), dict(ACCOUNT, email="other@example.org"))
        second = self.session(cookie)
        pending = self.enrollment(second)
        before = self.seeds()
        self.assertEqual(self.rewrap(), {"store": "sqlite", "mode": "plan", "confirmed": 1,
                                         "pending": 1, "needs_rewrap": 2, "updated": 0})
        self.rewrap(apply=True, previous=False, fail=True)
        self.assertEqual(self.seeds(), before)
        # The second row fails after the first UPDATE. Even the first must roll back.
        with self.db:
            self.db.execute("UPDATE auth_enrollments SET wrapped=zeroblob(40)")
        corrupt = self.seeds()
        self.rewrap(fail=True)
        self.rewrap(apply=True, fail=True)
        self.assertEqual(self.seeds(), corrupt)
        with self.db:
            self.db.execute("UPDATE auth_enrollments SET wrapped=?", before[1])
        self.assertEqual(self.rewrap(apply=True)["updated"], 2)
        self.assertTrue(all(a != b for a, b in zip(self.seeds(), before)))
        self.assertEqual(self.rewrap(apply=True, previous=False)["updated"], 0)

        # Neither user needs the previous key or a fresh enrollment.
        self.rotate(previous=False)
        step = int(time.time()) // 30
        self.request(200, BASE + "/confirm", *second, {"code": totp(pending, step)})
        issued, _ = self.request(202, "/auth/login", *self.session(), ACCOUNT)
        self.request(200, BASE + "/challenge", *self.session(issued), {"code": totp(confirmed, step + 1)})

    def test_cli_with_private_files(self):
        self.enrollment(self.register())
        storage = self.app / "offline"
        storage.mkdir()
        with closing(sqlite3.connect(storage / "app.sqlite3")) as copy:
            self.db.backup(copy)
        old, new = storage / "old.key", storage / "new.key"
        old.write_text(self.environment()["VELA_APP_KEY"])
        new.write_text(self.rotated_environment()["VELA_APP_KEY"])
        old.chmod(0o600)
        new.chmod(0o600)
        env = self.environment()
        del env["VELA_APP_KEY"]
        command = [sys.executable, "-B", HERE / "cli.py", "auth:rewrap", self.app, "--storage", storage,
                   "--key-file", new, "--previous-key-file", old]
        for flags, updated in (([], 0), (["--apply"], 1)):
            result = subprocess.run([*command, *flags], cwd=self.app, env=env,
                                    text=True, capture_output=True, timeout=60)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout)["updated"], updated)
        # A packaged release can verify and reverse the operation with no compiler.
        bundle = storage / "release"
        subprocess.run([sys.executable, "-B", HERE / "cli.py", "release", self.app, "-o", bundle],
                       env=env, check=True, stdout=subprocess.PIPE, timeout=60)
        check = [bundle / "web", "auth:rewrap", "--storage", storage, "--key-file"]
        report = subprocess.check_output([*check, new], env=env, timeout=15)
        self.assertEqual(json.loads(report)["needs_rewrap"], 0)
        undo = subprocess.check_output([*check, old, "--previous-key-file", new, "--apply"], env=env, timeout=15)
        self.assertEqual(json.loads(undo)["updated"], 1)
        with closing(sqlite3.connect(storage / "app.sqlite3")) as copy:
            self.assertEqual(copy.execute("SELECT wrapped FROM auth_enrollments").fetchall(), self.seeds())
        old.chmod(0o644)
        result = subprocess.run(command, cwd=self.app, env=env, text=True, capture_output=True, timeout=30)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("private key file", result.stderr)


if __name__ == "__main__":
    unittest.main()
