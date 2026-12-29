"""Durable job batches and administrative commands for SQLite and Redis."""

import json

from . import redis

# A submission has an immutable idempotency key. The first submission uses the
# empty token. SQLite applies each new submission and creates its jobs atomically.
SCHEMA = (
    "CREATE INDEX IF NOT EXISTS _vx_batch_members ON _vx_jobs(batch_key,id) WHERE batch_key IS NOT NULL",
    """CREATE TABLE IF NOT EXISTS _vx_batches(
        batch_key TEXT PRIMARY KEY NOT NULL CHECK(length(CAST(batch_key AS BLOB)) BETWEEN 1 AND 160 AND instr(batch_key,char(0))=0),
        mode TEXT NOT NULL CHECK(mode IN ('chain','parallel','continue')),
        total INTEGER NOT NULL DEFAULT 0 CHECK(total BETWEEN 0 AND 100000),
        completed INTEGER NOT NULL DEFAULT 0, failed INTEGER NOT NULL DEFAULT 0,
        cancelled INTEGER NOT NULL DEFAULT 0, created_at INTEGER NOT NULL DEFAULT (unixepoch()),
        finished_at INTEGER
    )""",
    """CREATE VIEW IF NOT EXISTS _vx_batch_status AS
        SELECT batch_key, mode, total, completed, failed, cancelled,
               total-completed-failed-cancelled AS pending, created_at, finished_at,
               CASE WHEN cancelled>0 THEN 'cancelled'
                    WHEN completed=total THEN 'done'
                    WHEN failed>0 AND (mode!='continue' OR completed+failed=total) THEN 'failed'
                    ELSE 'running' END AS state FROM _vx_batches""",
    """CREATE TABLE IF NOT EXISTS _vx_batch_parts(
        batch_key TEXT NOT NULL, token TEXT NOT NULL CHECK(length(CAST(token AS BLOB))<=160),
        plan TEXT NOT NULL CHECK(length(CAST(plan AS BLOB))<=1048576 AND json_valid(plan)
            AND json_type(plan)='array' AND json_array_length(plan) BETWEEN 1 AND 1000),
        PRIMARY KEY(batch_key,token)
    )""",
    """CREATE VIEW IF NOT EXISTS _vx_batch_submit AS
        SELECT batch_key,mode,token,plan FROM _vx_batch_parts JOIN _vx_batches USING(batch_key)""",
    """CREATE TRIGGER IF NOT EXISTS _vx_batch_push INSTEAD OF INSERT ON _vx_batch_submit BEGIN
        SELECT CASE WHEN NEW.token='' AND EXISTS(SELECT 1 FROM _vx_batches
                WHERE batch_key=NEW.batch_key AND mode IS NOT NEW.mode)
            THEN RAISE(ABORT,'Batch mode changed') END;
        INSERT INTO _vx_batches(batch_key,mode) SELECT NEW.batch_key,NEW.mode WHERE NEW.token=''
            ON CONFLICT(batch_key) DO NOTHING;
        SELECT CASE WHEN NEW.token!='' AND NOT EXISTS(SELECT 1 FROM _vx_batch_status
                WHERE batch_key=NEW.batch_key AND state='running')
            THEN RAISE(ABORT,'Expected a running batch') END;
        INSERT INTO _vx_batch_parts(batch_key,token,plan) VALUES(NEW.batch_key,NEW.token,NEW.plan)
            ON CONFLICT(batch_key,token) DO UPDATE SET plan=excluded.plan WHERE plan!=excluded.plan;
    END""",
    """CREATE TRIGGER IF NOT EXISTS _vx_batch_immutable BEFORE UPDATE ON _vx_batch_parts
        BEGIN SELECT RAISE(ABORT,'Batch submission changed'); END""",
    """CREATE TRIGGER IF NOT EXISTS _vx_batch_create AFTER INSERT ON _vx_batch_parts BEGIN
        SELECT CASE WHEN EXISTS(
            SELECT 1 FROM json_each(NEW.plan) AS j WHERE j.type!='object'
                OR json_type(j.value,'$.name') IS NOT 'text'
                OR instr(json_extract(j.value,'$.name'),char(0))>0
                OR instr(json_extract(j.value,'$.payload'),char(0))>0
                OR EXISTS(SELECT 1 FROM json_each(j.value) AS field
                          WHERE CASE field.key WHEN 'name' THEN field.type!='text'
                                WHEN 'payload' THEN field.type!='text'
                                WHEN 'tries' THEN field.type!='integer'
                                WHEN 'timeout' THEN field.type!='integer' ELSE 1 END)
                OR EXISTS(SELECT 1 FROM json_each(j.value) GROUP BY key HAVING count(*)>1))
            THEN RAISE(ABORT,'Invalid batch job') END;
        UPDATE _vx_batches SET total=total+json_array_length(NEW.plan) WHERE batch_key=NEW.batch_key;
        INSERT INTO _vx_jobs(batch_key,name,payload,tries,timeout)
            SELECT NEW.batch_key,json_extract(value,'$.name'),coalesce(json_extract(value,'$.payload'),''),
                   coalesce(json_extract(value,'$.tries'),3),coalesce(json_extract(value,'$.timeout'),30)
            FROM json_each(NEW.plan) ORDER BY key;
    END""",
    """CREATE TRIGGER IF NOT EXISTS _vx_batch_completed AFTER DELETE ON _vx_jobs
        WHEN OLD.batch_key IS NOT NULL BEGIN
            UPDATE _vx_batches SET completed=completed+1,
                finished_at=CASE WHEN total=completed+failed+1 THEN unixepoch() END
                WHERE batch_key=OLD.batch_key AND cancelled=0;
        END""",
    """CREATE TRIGGER IF NOT EXISTS _vx_batch_failure AFTER UPDATE OF failed_at ON _vx_jobs
        WHEN NEW.batch_key IS NOT NULL AND OLD.failed_at IS NULL AND NEW.failed_at IS NOT NULL BEGIN
            UPDATE _vx_batches SET failed=failed+1,
                finished_at=CASE WHEN total=completed+failed+1 THEN unixepoch() END
                WHERE batch_key=NEW.batch_key;
        END""",
    """CREATE TRIGGER IF NOT EXISTS _vx_batch_cancel AFTER UPDATE OF cancelled ON _vx_batches
        WHEN NEW.cancelled>0 BEGIN DELETE FROM _vx_jobs WHERE batch_key=NEW.batch_key; END""",
    """CREATE TRIGGER IF NOT EXISTS _vx_batch_retry AFTER UPDATE OF failed ON _vx_batches
        WHEN OLD.failed>0 AND NEW.failed=0 BEGIN
            UPDATE _vx_jobs SET failed_at=NULL, error=NULL, attempts=0,
                   available_at=unixepoch(), generation=generation+1
                WHERE batch_key=NEW.batch_key AND failed_at IS NOT NULL;
        END""",
    """CREATE TABLE IF NOT EXISTS _vx_batch_hooks(
        batch_key TEXT NOT NULL, event TEXT NOT NULL CHECK(event IN ('done','failed','cancelled')),
        name TEXT NOT NULL CHECK(length(name) BETWEEN 1 AND 80 AND name NOT GLOB '*[^A-Za-z0-9._-]*'),
        sent INTEGER NOT NULL DEFAULT 0, job_id INTEGER, PRIMARY KEY(batch_key,event,name)
    )""",
    """CREATE TRIGGER IF NOT EXISTS _vx_batch_check_hook BEFORE INSERT ON _vx_batch_hooks BEGIN
        SELECT CASE WHEN NOT EXISTS(SELECT 1 FROM _vx_batches WHERE batch_key=NEW.batch_key)
            THEN RAISE(ABORT,'Unknown batch') END;
    END""",
    """CREATE TRIGGER IF NOT EXISTS _vx_batch_late_hook AFTER INSERT ON _vx_batch_hooks BEGIN
        UPDATE _vx_batch_hooks SET sent=1 WHERE batch_key=NEW.batch_key AND event=NEW.event AND name=NEW.name
            AND event=(SELECT state FROM _vx_batch_status WHERE batch_key=NEW.batch_key);
    END""",
    """CREATE TRIGGER IF NOT EXISTS _vx_batch_notify AFTER UPDATE OF completed,failed,cancelled ON _vx_batches BEGIN
        UPDATE _vx_batch_hooks SET sent=1 WHERE batch_key=NEW.batch_key AND sent=0
            AND event=(SELECT state FROM _vx_batch_status WHERE batch_key=NEW.batch_key);
    END""",
    """CREATE TRIGGER IF NOT EXISTS _vx_batch_hook_job AFTER UPDATE OF sent ON _vx_batch_hooks
        WHEN NEW.sent=1 AND OLD.sent=0 BEGIN
        INSERT INTO _vx_jobs(name,payload) VALUES(NEW.name,NEW.batch_key);
        UPDATE _vx_batch_hooks SET job_id=last_insert_rowid()
            WHERE batch_key=NEW.batch_key AND event=NEW.event AND name=NEW.name;
    END""",
    # A hook receives the batch key as its payload. Keep it reserved until
    # every hook has completed or been cancelled, including retryable failures.
    """CREATE TRIGGER IF NOT EXISTS _vx_keep_hook_key BEFORE DELETE ON _vx_batches
        WHEN EXISTS(SELECT 1 FROM _vx_batch_hooks h JOIN _vx_jobs j ON j.id=h.job_id
                    WHERE h.batch_key=OLD.batch_key)
        BEGIN SELECT RAISE(IGNORE); END""",
    """CREATE TRIGGER IF NOT EXISTS _vx_batch_clean AFTER DELETE ON _vx_batches BEGIN
        DELETE FROM _vx_batch_hooks WHERE batch_key=OLD.batch_key;
        DELETE FROM _vx_batch_parts WHERE batch_key=OLD.batch_key;
        DELETE FROM _vx_jobs WHERE batch_key=OLD.batch_key;
    END""",
)

# Earlier chain entries stay in _vx_jobs through leases, backoff and failures.
ELIGIBLE = """(j.batch_key IS NULL OR EXISTS(
    SELECT 1 FROM _vx_batches AS b WHERE b.batch_key=j.batch_key
    AND (b.failed=0 OR b.mode='continue')
    AND (b.mode!='chain' OR NOT EXISTS(
        SELECT 1 FROM _vx_jobs AS prev WHERE prev.batch_key=j.batch_key AND prev.id<j.id))))"""


def commands(command):
    start = command('batch:start', 'dispatch a job batch', 'key', 'plan')
    flags = start.add_mutually_exclusive_group()
    flags.add_argument('--chain', action='store_true')
    flags.add_argument('--allow-failures', action='store_true')
    command('batch:add', 'append jobs once per token', 'key', 'token', 'plan')
    command('batch:after', 'enqueue a handler on done, failed or cancelled', 'key', 'event', 'name')
    command('batch:forget', 'forget a terminal batch and release its key', 'key')
    command('batch:status', 'inspect a batch without printing payloads', 'key')
    command('batch:cancel', 'cancel unfinished jobs', 'key')
    command('batch:retry', 'reset only exhausted jobs', 'key')
    command('batch:prune', 'remove completed or cancelled batches').add_argument('--hours', type=int, default=24)


def checked_fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError('Duplicate job field')
    for key in ('tries', 'timeout'):
        if key in fields and type(fields[key]) is not int:
            raise ValueError('Expected integer job limits')
    return fields


def run(args, db=None):
    op = args.command
    if op in ('batch:start', 'batch:add'):
        if len(args.plan.encode()) > 1048576:
            raise ValueError('Batch submission too large')
        try:
            json.loads(args.plan, object_pairs_hook=checked_fields)
        except RecursionError:
            raise ValueError('Invalid batch plan') from None
        token, mode = '', None
        if op == 'batch:start':
            mode = 'chain' if args.chain else 'continue' if args.allow_failures else 'parallel'
        elif not (token := args.token):
            raise ValueError('Expected a nonempty submission token')
        if db is None:
            return redis.call('batch:submit', args.key, mode or '', token, args.plan)
        db.execute('INSERT INTO _vx_batch_submit(batch_key,mode,token,plan) VALUES (?,?,?,?)',
                   (args.key, mode, token, args.plan))
    elif db is None:
        if op == 'batch:after':
            return redis.call(op, args.key, args.event, args.name)
        if op == 'batch:prune':
            cursor, count = "0", 0
            while True:
                page = json.loads(redis.call(op, args.hours, cursor))
                cursor = page["cursor"]
                count += page["removed"]
                if cursor == "0":
                    print(count)
                    return
        result = redis.call(op, args.key)
        if result:
            print(result)
    elif op == 'batch:after':
        db.execute("""INSERT INTO _vx_batch_hooks(batch_key,event,name) VALUES(?,?,?)
                   ON CONFLICT(batch_key,event,name) DO NOTHING""", (args.key, args.event, args.name))
    elif op == 'batch:forget':
        if not db.execute("""DELETE FROM _vx_batches WHERE batch_key=?
                          AND (completed+failed=total OR cancelled>0)""", (args.key,)).rowcount:
            raise ValueError('Expected a terminal batch without outstanding hooks')
    elif op == 'batch:status':
        cursor = db.execute('SELECT * FROM _vx_batch_status WHERE batch_key=?', (args.key,))
        row = cursor.fetchone()
        if not row:
            raise ValueError('Unknown batch')
        print(json.dumps(dict(zip((col[0] for col in cursor.description), row))))
    elif op == 'batch:prune':
        if not 1 <= args.hours <= 876000:
            raise ValueError('Expected retention in hours between 1 and 876000')
        print(db.execute("""DELETE FROM _vx_batches WHERE finished_at<=unixepoch()-?
                         AND (completed=total OR cancelled>0)""", (3600 * args.hours,)).rowcount)
    else:
        update = ("failed=0,finished_at=NULL WHERE failed>0 AND cancelled=0" if op == 'batch:retry' else
                  "cancelled=total-completed-failed,finished_at=unixepoch() WHERE completed+failed<total AND cancelled=0")
        if not db.execute("UPDATE _vx_batches SET " + update + " AND batch_key=?", (args.key,)).rowcount:
            raise ValueError('Invalid batch state')
