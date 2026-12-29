"""Framework schema changes run without modifying the app's migration history."""

from contextlib import closing
import sqlite3

from . import batches

# All ALTER inputs are static framework declarations.
ADDITIONS = {
    "_vx_jobs": [
        "batch_key TEXT",
        "generation INTEGER NOT NULL DEFAULT 0",
        "timeout INTEGER NOT NULL DEFAULT 30 CHECK(timeout BETWEEN 1 AND 3600)",
        "tries INTEGER NOT NULL DEFAULT 3 CHECK(tries BETWEEN 1 AND 100)",
        "dedupe TEXT CHECK(length(dedupe) BETWEEN 1 AND 256)",
    ],
    "_vx_runs": ["prior TEXT", "deadline INTEGER", "execution TEXT"],
    "_vx_notifications": ["operation TEXT"],
    "_vx_mail": [
        "operation TEXT",
        "channel TEXT NOT NULL DEFAULT 'mail'",
        "private INTEGER NOT NULL DEFAULT 0",
        "attempts INTEGER NOT NULL DEFAULT 0",
        "next_at INTEGER NOT NULL DEFAULT 0",
        "envelope TEXT",
    ],
}

# The API in services.vel and the CLI share the same validation for job inputs.
JOB_FIELDS = """
    name TEXT NOT NULL CHECK(length(name) BETWEEN 1 AND 80 AND name NOT GLOB '*[^A-Za-z0-9._-]*'),
    payload TEXT NOT NULL CHECK(length(CAST(payload AS BLOB)) <= 16384)
"""


def prepare(database):
    """Framework tables have their own names, separate from app migration history."""
    with closing(sqlite3.connect(database)) as db, db:
        db.executescript(f"""
            BEGIN IMMEDIATE;
            CREATE TABLE IF NOT EXISTS _vx_queue_control (
                id INTEGER PRIMARY KEY, paused INTEGER NOT NULL DEFAULT 0, generation INTEGER NOT NULL DEFAULT 0
            );
            INSERT OR IGNORE INTO _vx_queue_control(id) VALUES(1);
            CREATE TABLE IF NOT EXISTS _vx_jobs (
                id INTEGER PRIMARY KEY AUTOINCREMENT, {JOB_FIELDS},
                available_at INTEGER NOT NULL DEFAULT (unixepoch()),
                attempts INTEGER NOT NULL DEFAULT 0, generation INTEGER NOT NULL DEFAULT 0,
                error TEXT, failed_at INTEGER
            );
            CREATE INDEX IF NOT EXISTS _vx_ready ON _vx_jobs(available_at) WHERE failed_at IS NULL;
            CREATE TABLE IF NOT EXISTS _vx_sqs_delays (
                id INTEGER PRIMARY KEY AUTOINCREMENT, destination TEXT NOT NULL, {JOB_FIELDS},
                timeout INTEGER NOT NULL CHECK(timeout BETWEEN 1 AND 3600),
                due INTEGER NOT NULL, claimed INTEGER, claim TEXT
            );
            CREATE INDEX IF NOT EXISTS _vx_sqs_due ON _vx_sqs_delays(destination,due) WHERE claimed IS NULL;
            CREATE TABLE IF NOT EXISTS _vx_schedules (
                {JOB_FIELDS}, period INTEGER NOT NULL CHECK(period BETWEEN 1 AND 31536000),
                next_at INTEGER NOT NULL DEFAULT (unixepoch()), PRIMARY KEY(name)
            );
            CREATE TABLE IF NOT EXISTS _vx_calendar (
                task TEXT PRIMARY KEY NOT NULL CHECK(length(task) BETWEEN 1 AND 160),
                {JOB_FIELDS},
                clock TEXT NOT NULL CHECK(clock GLOB '[0-2][0-9]:[0-5][0-9]' AND clock<='23:59'),
                zone TEXT NOT NULL CHECK(length(zone) BETWEEN 1 AND 128 AND zone NOT GLOB '*[^A-Za-z0-9_+./-]*'),
                days TEXT NOT NULL CHECK(length(days) BETWEEN 1 AND 7 AND days NOT GLOB '*[^1-7]*'),
                monthday INTEGER NOT NULL CHECK(monthday BETWEEN 0 AND 31), last_day TEXT
            );
            CREATE INDEX IF NOT EXISTS _vx_wall_time ON _vx_calendar(zone,clock);
            CREATE TABLE IF NOT EXISTS _vx_notifications (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                recipient TEXT NOT NULL CHECK(length(recipient) BETWEEN 1 AND 256),
                message TEXT NOT NULL CHECK(length(message) BETWEEN 1 AND 16384),
                created_at INTEGER NOT NULL DEFAULT (unixepoch()), read_at INTEGER
            );
            CREATE INDEX IF NOT EXISTS _vx_inbox ON _vx_notifications(recipient, id);
            CREATE TABLE IF NOT EXISTS _vx_mail (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                recipient TEXT NOT NULL CHECK(length(recipient) BETWEEN 1 AND 254),
                subject TEXT NOT NULL CHECK(length(subject) BETWEEN 1 AND 998),
                body TEXT NOT NULL CHECK(length(body) <= 1048576),
                state TEXT NOT NULL DEFAULT 'pending', created_at INTEGER NOT NULL DEFAULT (unixepoch())
            );
            CREATE TABLE IF NOT EXISTS _vx_locks (
                key TEXT PRIMARY KEY NOT NULL, owner TEXT NOT NULL, expires_at INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS _vx_counters (
                key TEXT PRIMARY KEY NOT NULL, n INTEGER NOT NULL CHECK(typeof(n)='integer'), expires_at INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS _vx_lock_expiry ON _vx_locks(expires_at);
            CREATE INDEX IF NOT EXISTS _vx_counter_expiry ON _vx_counters(expires_at);
            CREATE TRIGGER IF NOT EXISTS _vx_expire_locks BEFORE INSERT ON _vx_locks
            BEGIN DELETE FROM _vx_locks WHERE expires_at <= unixepoch(); END;
            CREATE TRIGGER IF NOT EXISTS _vx_expire_counters BEFORE INSERT ON _vx_counters
            BEGIN DELETE FROM _vx_counters WHERE expires_at <= unixepoch(); END;
            CREATE TABLE IF NOT EXISTS _vx_cache (
                key TEXT PRIMARY KEY NOT NULL CHECK(length(CAST(key AS BLOB)) BETWEEN 1 AND 1024),
                value TEXT NOT NULL CHECK(length(CAST(value AS BLOB)) <= 1048576),
                expires_at INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS _vx_expiry ON _vx_cache(expires_at);
            CREATE TRIGGER IF NOT EXISTS _vx_expire BEFORE INSERT ON _vx_cache
            BEGIN DELETE FROM _vx_cache WHERE expires_at <= unixepoch(); END;
            CREATE TABLE IF NOT EXISTS _vx_listeners (
                event TEXT NOT NULL CHECK(length(event) BETWEEN 1 AND 100),
                handler TEXT NOT NULL CHECK(length(handler) BETWEEN 1 AND 80 AND handler NOT GLOB '*[^A-Za-z0-9._-]*'),
                PRIMARY KEY(event, handler)
            );
            CREATE TABLE IF NOT EXISTS _vx_features (
                name TEXT NOT NULL CHECK(length(name) BETWEEN 1 AND 100),
                scope TEXT NOT NULL CHECK(length(scope)<=256),
                value TEXT NOT NULL CHECK(json_valid(value) AND length(value)<=16384),
                percent INTEGER NOT NULL CHECK(percent BETWEEN 0 AND 100),
                PRIMARY KEY(name, scope)
            );
            CREATE TABLE IF NOT EXISTS _vx_runs (
                run_key TEXT PRIMARY KEY NOT NULL CHECK(length(run_key) BETWEEN 1 AND 128),
                plan TEXT NOT NULL CHECK(length(plan)<=262144 AND json_valid(plan) AND json_array_length(plan) BETWEEN 1 AND 100),
                position INTEGER NOT NULL DEFAULT 0, state TEXT NOT NULL DEFAULT 'ready',
                available_at INTEGER NOT NULL DEFAULT (unixepoch()), attempts INTEGER NOT NULL DEFAULT 0,
                generation INTEGER NOT NULL DEFAULT 0, waiting_for TEXT, error TEXT,
                created_at INTEGER NOT NULL DEFAULT (unixepoch())
            );
            CREATE INDEX IF NOT EXISTS _vx_next_run ON _vx_runs(available_at) WHERE state IN ('ready','running','sleeping');
            CREATE TRIGGER IF NOT EXISTS _vx_immutable BEFORE UPDATE OF plan ON _vx_runs
                WHEN OLD.plan <> NEW.plan
                BEGIN SELECT RAISE(ABORT, 'Workflow key already has a different plan'); END;
            CREATE TABLE IF NOT EXISTS _vx_steps (
                run_key TEXT NOT NULL, position INTEGER NOT NULL, name TEXT NOT NULL, result TEXT NOT NULL,
                completed_at INTEGER NOT NULL DEFAULT (unixepoch()), attempts INTEGER NOT NULL,
                PRIMARY KEY(run_key, position)
            );
            CREATE TABLE IF NOT EXISTS _vx_branches (
                run_key TEXT NOT NULL, position INTEGER NOT NULL, branch INTEGER NOT NULL, result TEXT NOT NULL,
                PRIMARY KEY(run_key, position, branch)
            );
            CREATE TABLE IF NOT EXISTS _vx_signals (
                run_key TEXT NOT NULL, name TEXT NOT NULL CHECK(length(name) BETWEEN 1 AND 100),
                payload TEXT NOT NULL CHECK(length(CAST(payload AS BLOB)) <= 16384),
                PRIMARY KEY(run_key,name)
            );
        """)
        for table, definitions in ADDITIONS.items():
            existing = {row[1] for row in db.execute(f"PRAGMA table_info({table})")}
            for definition in definitions:
                if definition.split()[0] not in existing:
                    db.execute(f"ALTER TABLE {table} ADD COLUMN {definition}")
        db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS _vx_active_unique ON _vx_jobs(dedupe)
                      WHERE dedupe IS NOT NULL AND failed_at IS NULL""")
        db.execute("CREATE UNIQUE INDEX IF NOT EXISTS _vx_mail_once ON _vx_mail(operation)")
        db.execute("CREATE UNIQUE INDEX IF NOT EXISTS _vx_notify_once ON _vx_notifications(operation)")
        db.execute("""CREATE INDEX IF NOT EXISTS _vx_outbox ON _vx_mail(state, next_at)""")
        db.execute("""CREATE TRIGGER IF NOT EXISTS _vx_envelope AFTER INSERT ON _vx_mail
                      BEGIN UPDATE _vx_mail SET envelope=lower(hex(randomblob(16))),
                        private=(NEW.private=1 OR NEW.state='private') WHERE id=NEW.id; END""")
        db.execute("""UPDATE _vx_mail SET envelope=lower(hex(randomblob(16))),
                      private=(private=1 OR state='private') WHERE envelope IS NULL""")
        db.execute("""CREATE TRIGGER IF NOT EXISTS _vx_execution AFTER INSERT ON _vx_runs
                      BEGIN UPDATE _vx_runs SET execution=lower(hex(randomblob(16))) WHERE run_key=NEW.run_key; END""")
        db.execute("DROP TRIGGER IF EXISTS _vx_validate_signal")
        db.execute("DROP TRIGGER IF EXISTS _vx_wake")
        db.execute("""CREATE TRIGGER _vx_validate_signal BEFORE INSERT ON _vx_signals
            WHEN NOT EXISTS (
                SELECT 1 FROM _vx_runs AS r, json_each(r.plan) AS step
                WHERE r.run_key=NEW.run_key AND r.state IN ('ready','running','waiting','sleeping','paused')
                AND step.key>=r.position AND json_extract(step.value, '$.wait')=NEW.name
            )
            BEGIN SELECT RAISE(ABORT, 'Unknown or completed wait'); END""")
        db.execute("""CREATE TRIGGER _vx_wake AFTER INSERT ON _vx_signals
            BEGIN
                UPDATE _vx_runs SET state='ready',available_at=unixepoch()
                    WHERE run_key=NEW.run_key AND state='waiting' AND waiting_for=NEW.name;
                UPDATE _vx_runs SET prior='ready',available_at=unixepoch()
                    WHERE run_key=NEW.run_key AND state='paused' AND waiting_for=NEW.name;
            END""")
        for statement in batches.SCHEMA:
            db.execute(statement)
