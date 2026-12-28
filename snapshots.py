"""Checked online SQLite backups and restores to new files."""

from contextlib import closing
import os
from pathlib import Path
import sqlite3
import stat
import tempfile


SIDECARS = ("-wal", "-shm", "-journal")
COMMANDS = {
    "db:snapshot": ("SOURCE", "save a consistent SQLite snapshot, including committed WAL data"),
    "db:restore": ("SNAPSHOT", "restore a standalone SQLite snapshot to a fresh path"),
    "db:verify": ("FILE", "check SQLite integrity and foreign keys"),
}


def register(subparsers):
    for name, (source, help_text) in COMMANDS.items():
        parser = subparsers.add_parser(name, help=help_text, description=help_text)
        parser.add_argument("source", type=Path, metavar=source)
        if name != "db:verify":
            parser.add_argument("-o", "--output", type=Path, required=True, metavar="FILE",
                                help="new file in an existing private directory")


def dispatch(args):
    if args.command not in COMMANDS:
        return False
    source = args.source.absolute()
    if args.command == "db:verify":
        # An empty filename asks SQLite for a private auto-deleting temp DB.
        with closing(sqlite3.connect("")) as temp:
            backup(source, temp)
            check_copy(temp, source)
        print(f"SQLite integrity and foreign keys OK for {source}")
    else:
        restore = args.command == "db:restore"
        target = args.output.absolute()
        copy_database(source, target, restore=restore)
        print(("Restored SQLite database to " if restore else "Saved SQLite snapshot to ") + str(target))
    return True


def sidecars(path):
    for suffix in SIDECARS:
        entry = path.with_name(path.name + suffix)
        try:
            info = entry.lstat()
        except FileNotFoundError:
            continue
        yield entry, info


def fresh(path):
    if path.name.lower().endswith(SIDECARS):
        raise ValueError(f"Refusing a SQLite sidecar as output: {path}")
    if os.path.lexists(path):
        raise FileExistsError(f"Output already exists: {path}")
    for entry, _ in sidecars(path):
        raise FileExistsError(f"Output has an existing SQLite sidecar: {entry}")


def backup(path, writer, *, standalone=False):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_size < 100:
        raise ValueError(f"Expected a nonempty regular SQLite file: {path}")
    for entry, side in sidecars(path):
        if standalone or not stat.S_ISREG(side.st_mode):
            raise ValueError(f"Unexpected SQLite sidecar: {entry}")
    if standalone:
        # A main file copied from a WAL database may be missing transactions.
        # db:snapshot always publishes the rollback-journal format (1, 1).
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as file:
            if file.read(20)[18:20] != b"\x01\x01":
                raise ValueError("Restore requires a standalone file produced by db:snapshot")

    # Never use immutable=1 on a live database. It can miss committed WAL frames.
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("PRAGMA trusted_schema = OFF")
        db.execute("BEGIN")
        table = db.execute("SELECT 1 FROM sqlite_master "
                           "WHERE type='table' AND name NOT GLOB 'sqlite_*' LIMIT 1")
        if not table.fetchone():
            raise ValueError(f"SQLite database has no application tables: {path}")
        db.backup(writer)
        if not os.path.samestat(info, path.lstat()):
            raise ValueError(f"SQLite input changed during backup: {path}")


def check_copy(db, source):
    # Some SQLite builds skip CHECK constraints on a mode=ro connection.
    # Run the full check on a private copy after releasing the live read lock.
    db.execute("PRAGMA trusted_schema = OFF")
    db.execute("PRAGMA query_only = ON")
    if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
        raise ValueError(f"SQLite integrity check failed for {source}")
    if db.execute("PRAGMA foreign_key_check").fetchone() is not None:
        raise ValueError(f"SQLite foreign key check failed for {source}")


def copy_database(source, target, *, restore=False):
    fresh(target)
    with tempfile.TemporaryDirectory(prefix=".vela-snapshot-", dir=target.parent) as work:
        staging = Path(work) / "copy.sqlite3"
        os.close(os.open(staging, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
        with closing(sqlite3.connect(staging)) as writer:
            # Exclusive locking keeps shared memory off disk. The backup may
            # inherit WAL mode, so return this private copy to a single file.
            writer.execute("PRAGMA locking_mode=EXCLUSIVE")
            backup(source, writer, standalone=restore)
            if writer.execute("PRAGMA journal_mode=DELETE").fetchone() != ("delete",):
                raise ValueError("Could not produce a standalone SQLite database")
        if any(sidecars(staging)):
            raise ValueError("Unexpected SQLite sidecar after backup")
        with closing(sqlite3.connect(staging.as_uri() + "?mode=rw", uri=True)) as db:
            check_copy(db, source)
        with staging.open("r+b") as output:
            os.fchmod(output.fileno(), 0o600)
            os.fsync(output.fileno())

        fresh(target)
        # Atomic creation without clobbering even a racing writer's file.
        os.link(staging, target)
    directory = os.open(target.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)
