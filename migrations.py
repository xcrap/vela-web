"""Apply pending SQL files and their checksums in one SQLite transaction."""

from contextlib import closing
from hashlib import sha256
import os
import sqlite3


def apply_sql(db, script):
    # executescript would commit the open transaction. SQLite understands
    # semicolons inside strings, comments and trigger bodies.
    def authorize(action, *_):
        if action in (sqlite3.SQLITE_TRANSACTION, sqlite3.SQLITE_SAVEPOINT):
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    start = 0
    db.set_authorizer(authorize)
    try:
        for end, char in enumerate(script, 1):
            if char == ";" and sqlite3.complete_statement(script[start:end]):
                db.execute(script[start:end])
                start = end
        if script[start:].strip():
            db.execute(script[start:])
    finally:
        # Python 3.9 does not accept None here.
        db.set_authorizer(lambda *_: sqlite3.SQLITE_OK)


def migrate(app, database, *, check=False):
    files = sorted((app / "migrations").glob("*.sql"))
    changes = [(file.name, file.read_bytes()) for file in files]
    history = [(name, sha256(sql).hexdigest()) for name, sql in changes]
    if check and not database.is_file():
        raise ValueError(f"Run vela web migrate {app} first")
    if not check:
        database.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if not database.exists():
            os.close(os.open(database, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
    with closing(sqlite3.connect(database)) as db, db:
        db.execute("PRAGMA foreign_keys = ON")
        db.execute("BEGIN" if check else "BEGIN IMMEDIATE")
        if not check:
            db.execute("CREATE TABLE IF NOT EXISTS _migrations "
                       "(name TEXT PRIMARY KEY, checksum TEXT NOT NULL)")
        applied = db.execute("SELECT name, checksum FROM _migrations ORDER BY name").fetchall()
        if applied != history[:len(applied)]:
            raise ValueError("Migration history changed. Restore applied files and append a new migration.")
        if check and len(applied) != len(history):
            raise ValueError(f"Pending migrations. Run vela web migrate {app}")
        for i in range(len(applied), len(changes)):
            name, sql = changes[i]
            try:
                apply_sql(db, sql.decode("utf-8"))
                db.execute("INSERT INTO _migrations VALUES (?, ?)", history[i])
            except (sqlite3.Error, sqlite3.Warning) as exc:
                raise ValueError(f"{name}: {exc}") from exc
    return [name for name, _ in history[len(applied):]]
