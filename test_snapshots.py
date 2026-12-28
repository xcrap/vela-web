"""Disposable SQLite fixtures for the source and release snapshot commands."""

from contextlib import closing
import os
from pathlib import Path
import sqlite3
import stat
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from build import HERE, ROOT, SCRATCH
from migrations import migrate
import release
import snapshots


class Snapshots(unittest.TestCase):
    def setUp(self):
        SCRATCH.mkdir(exist_ok=True)
        work = tempfile.TemporaryDirectory(dir=SCRATCH, prefix="snapshot-test-")
        self.addCleanup(work.cleanup)
        self.root = Path(work.name)
        self.source = self.root / "Pico #1?.sqlite3"
        self.copy = self.root / "snapshot.sqlite3"
        self.restored = self.root / "restored.sqlite3"
        migrate(HERE / "starter", self.source)

    def cli(self, *args, ok=True, packaged=False):
        env = {k: v for k, v in os.environ.items() if not k.startswith("VELA_")}
        env.update(TMPDIR=str(self.root), PYTHONDONTWRITEBYTECODE="1")
        command = [self.root / "release/web"] if packaged else [ROOT / "vela", "web"]
        result = subprocess.run([*command, *args], env=env, text=True, capture_output=True, timeout=20)
        self.assertEqual(result.returncode == 0, ok, result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        return result.stdout if ok else result.stderr

    def test_committed_wal_and_standalone_restore(self):
        with closing(sqlite3.connect(self.source)) as live:
            self.assertEqual(live.execute("PRAGMA journal_mode=WAL").fetchone(), ("wal",))
            live.execute("PRAGMA wal_autocheckpoint=0")
            live.execute("INSERT INTO notes(title) VALUES ('committed')")
            live.commit()
            self.assertGreater(Path(str(self.source) + "-wal").stat().st_size, 32)
            live.execute("INSERT INTO notes(title) VALUES ('pending')")
            self.cli("db:verify", self.source)
            self.cli("db:snapshot", self.source, "-o", self.copy)
            self.cli("db:restore", self.copy, "-o", self.source, ok=False)
            live.commit()
            self.assertEqual(live.execute("SELECT COUNT(*) FROM notes").fetchone(), (4,))

        # Run the bundled Python entry point without compiling an app.
        bundle = self.root / "release"
        bundle.mkdir()
        release.management(bundle)
        (bundle / "release.json").write_text("{}")
        self.cli("db:verify", self.copy, packaged=True)
        self.cli("db:restore", self.copy, "--output", self.restored, packaged=True)
        self.cli("db:verify", self.restored)
        for path in (self.copy, self.restored):
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            self.assertEqual(list(snapshots.sidecars(path)), [])
            migrate(HERE / "starter", path, check=True)
            with closing(sqlite3.connect(path)) as db:
                self.assertEqual(db.execute("PRAGMA journal_mode").fetchone(), ("delete",))
                self.assertEqual(db.execute("SELECT title FROM notes WHERE id>2").fetchall(), [("committed",)])
        self.assertNotEqual(self.copy.stat().st_ino, self.restored.stat().st_ino)

    def test_invalid_inputs_never_create_databases(self):
        bad = self.root / "input"
        self.cli("db:verify", bad, ok=False)
        self.assertFalse(bad.exists())
        for data in (b"", b"invalid" * 100, self.source.read_bytes()[:512]):
            bad.write_bytes(data)
            self.cli("db:snapshot", bad, "-o", self.copy, ok=False)
            self.assertEqual(bad.read_bytes(), data)
            self.assertFalse(self.copy.exists())
        bad.unlink()
        with closing(sqlite3.connect(bad)) as empty:
            empty.execute("VACUUM")
        self.cli("db:verify", bad, ok=False)
        bad.unlink()
        bad.symlink_to(self.source)
        self.cli("db:verify", bad, ok=False)
        bad.unlink()
        os.mkfifo(bad)
        self.cli("db:verify", bad, ok=False)
        self.cli("db:verify", self.root, ok=False)
        self.assertFalse(list(self.root.glob(".vela-snapshot-*")))

    def test_reject_violations_even_if_file_opens(self):
        with closing(sqlite3.connect(self.source)) as db:
            db.execute("PRAGMA foreign_keys=OFF")
            db.execute("INSERT INTO auth_permissions(user_id, permission) VALUES (42,'read')")
            db.commit()
            self.assertIn("foreign key", self.cli("db:verify", self.source, ok=False))
            db.execute("DELETE FROM auth_permissions")
            db.execute("PRAGMA ignore_check_constraints=ON")
            db.execute("INSERT INTO notes(title) VALUES ('')")
            db.commit()
        self.assertIn("integrity", self.cli("db:verify", self.source, ok=False))
        for command in ("db:snapshot", "db:restore"):
            self.cli(command, self.source, "-o", self.copy, ok=False)
            self.assertFalse(self.copy.exists())

    def test_never_overwrite_an_output_or_sidecar(self):
        for suffix in ("", "-wal", "-journal", "-shm"):
            entry = Path(str(self.copy) + suffix)
            entry.write_bytes(b"keep")
            for restore in (True, False):
                with self.assertRaises(FileExistsError):
                    snapshots.copy_database(self.source, self.copy, restore=restore)
                self.assertEqual(entry.read_bytes(), b"keep")
            entry.unlink()
            entry.symlink_to(self.restored)
            with self.assertRaises(FileExistsError):
                snapshots.copy_database(self.source, self.copy)
            self.assertTrue(entry.is_symlink())
            self.assertFalse(self.restored.exists())
            entry.unlink()
        self.cli("db:snapshot", self.source, "-o", str(self.source) + "-wal", ok=False)
        self.cli("db:snapshot", self.source, "-o", self.source, ok=False)

    def test_restore_refuses_snapshot_sidecars(self):
        snapshots.copy_database(self.source, self.copy)
        for suffix in ("-wal", "-journal", "-shm"):
            side = Path(str(self.copy) + suffix)
            side.write_bytes(b"keep")
            with self.assertRaisesRegex(ValueError, "sidecar"):
                snapshots.copy_database(self.copy, self.restored, restore=True)
            self.assertFalse(self.restored.exists())
            self.assertEqual(side.read_bytes(), b"keep")
            side.unlink()
        side.symlink_to(self.restored)
        self.cli("db:verify", self.copy, ok=False)

    def test_restore_refuses_main_file_copied_without_wal(self):
        with closing(sqlite3.connect(self.source)) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("INSERT INTO notes(title) VALUES ('only in WAL')")
            db.commit()
            self.copy.write_bytes(self.source.read_bytes())
        self.cli("db:restore", self.copy, "-o", self.restored, ok=False)
        self.assertFalse(self.restored.exists())
        self.assertFalse(list(snapshots.sidecars(self.copy)))

    def test_failure_syncing_staging_never_publishes(self):
        with patch.object(snapshots.os, "fsync", side_effect=OSError("disk full")):
            with self.assertRaisesRegex(OSError, "disk full"):
                snapshots.copy_database(self.source, self.copy)
        self.assertFalse(self.copy.exists())
        self.assertFalse(list(self.root.glob(".vela-snapshot-*")))

    def test_racing_file_creation_preserves_the_other_file(self):
        link = os.link

        def race(staging, target):
            target.write_bytes(b"other writer")
            link(staging, target)

        with patch.object(snapshots.os, "link", race), self.assertRaises(FileExistsError):
            snapshots.copy_database(self.source, self.copy)
        self.assertEqual(self.copy.read_bytes(), b"other writer")
        self.assertFalse(list(self.root.glob(".vela-snapshot-*")))


if __name__ == "__main__":
    unittest.main()
