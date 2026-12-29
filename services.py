"""Web service commands. The native request path talks to the same SQLite tables."""

from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import time

from service import batches, calendar_jobs, delivery, distributed, redis, workflows
from service.queue import finish, reserve, tick, work
from service.schema import prepare


def positive(value):
    n = int(value)
    if not 1 <= n < 2**63:
        raise ValueError("expected a positive SQLite integer")
    return n


def add_commands(subparsers):
    def command(name, summary, *fields):
        cmd = subparsers.add_parser(name, help=summary)
        cmd.set_defaults(service=True)
        cmd.add_argument("--storage", type=Path, help="override the app storage directory")
        cmd.add_argument("app", type=Path, nargs="?", default=Path.cwd())
        for field in fields:
            cmd.add_argument(field, type=positive if field == "id" else str)
        return cmd

    batches.commands(command)
    push = command("queue:push", "enqueue a registered handler", "name", "payload")
    push.add_argument("--delay", type=positive, default=0, metavar="SECONDS")
    push.add_argument("--unique", metavar="KEY")
    push.add_argument("--debounce", action="store_true", help="replace a unique job before it starts")
    push.add_argument("--tries", type=positive, help="attempts for local and Redis jobs (default 3)")
    push.add_argument("--timeout", type=positive, default=30)
    command("queue:push-many", "send up to ten SQS jobs in one request", "plan")
    command("queue:scheduled", "list delayed SQS submissions on this host")
    resolve = command("queue:resolve", "reconcile an uncertain delayed SQS submission", "id")
    choice = resolve.add_mutually_exclusive_group(required=True)
    choice.add_argument("--accepted", action="store_true", help="remove a confirmed delivery")
    choice.add_argument("--retry", action="store_true", help="confirm non-delivery and allow a new attempt")
    command("queue:unschedule", "cancel a pending delayed SQS submission", "id")
    redrive = command("queue:redrive", "move failed SQS jobs from a dedicated dead-letter queue")
    redrive.add_argument("--rate", type=positive, default=10, help="messages per second, up to 500")
    command("queue:redrive-status", "show recent SQS redrive tasks")
    command("queue:redrive-cancel", "stop the running SQS redrive task")
    queue = command("queue:work", "run queued jobs and workflow steps")
    queue.add_argument("--concurrency", type=positive, default=1, help="execute up to 32 jobs concurrently")
    command("queue:install", "install the configured Redis queue functions")
    command("queue:pause", "pause new job and workflow reservations")
    command("queue:resume", "resume job and workflow reservations")
    command("queue:restart", "ask workers to drain and exit")
    command("queue:cancel", "remove a job and cancel its current attempt", "id")
    command("queue:failed", "list exhausted jobs")
    command("queue:retry", "release a failed job", "id")
    command("queue:stats", "count ready, reserved, delayed and failed jobs")
    schedule = command("schedule:add", "register a recurring handler", "name", "payload")
    schedule.add_argument("--every", type=positive, required=True, metavar="SECONDS")
    calendar = command("schedule:at", "register a local wall time", "task", "name", "payload", "clock")
    calendar.add_argument("--timezone", default="UTC")
    calendar.add_argument("--days", default="1234567", help="ISO weekdays, e.g. 12345")
    calendar.add_argument("--day-of-month", type=positive, default=0)
    command("schedule:remove-at", "remove a calendar job", "task")
    command("schedule:remove", "remove a recurring handler", "name")
    command("schedule:run", "enqueue due recurring handlers once")
    command("schedule:work", "check recurring handlers every second")
    command("schedule:list", "list recurring handlers")
    command("workflow:start", "start an immutable JSON workflow once", "key", "plan")
    command("workflow:resume", "deliver a named workflow signal", "key", "name", "payload")
    command("workflow:status", "inspect progress without revealing step output", "key")
    command("workflow:list", "list recent workflows")
    command("workflow:retry", "retry a failed step without replaying prior steps", "key")
    command("workflow:pause", "pause a run between steps", "key")
    command("workflow:continue", "continue a paused run", "key")
    command("workflow:forget", "delete a finished run and all its data", "key")
    command("workflow:cancel", "stop further steps", "key")
    command("event:listen", "connect an event to a queued handler", "event", "name")
    command("event:forget", "remove a listener", "event", "name")
    command("event:emit", "queue registered listeners", "event", "payload")
    command("event:list", "list registered listeners")
    flag = command("flag:set", "set a scoped JSON feature value", "name", "value")
    flag.add_argument("--percent", type=int, default=100)
    forget = command("flag:forget", "clear a feature override", "name")
    for cmd in (flag, forget):
        cmd.add_argument("--scope", default="")
    command("flag:list", "list feature values")
    command("cache:clear", "clear the local SQLite cache")
    command("notifications:list", "read one recipient's inbox", "recipient")
    command("mail:list", "list outbox metadata")
    command("mail:show", "show one non-sensitive local outbox message", "id")
    command("mail:send", "send one message to the configured TLS SMTP relay", "id")
    retry = command("mail:retry", "release a failed or reconciled outbox item", "id")
    retry.add_argument("--confirmed", action="store_true", help="the relay did not accept the previous request")
    outgoing = command("mail:work", "deliver pending messages on one configured channel")
    outgoing.add_argument("--channel", choices=("mail", "slack", "sms"), default="mail")
    for cmd in (queue, outgoing):
        cmd.add_argument("--limit", type=positive, default=100, help="operations per batch (default 100)")
        cmd.add_argument("--watch", action="store_true", help="keep checking once a second")


def listing(cursor, *, single=False):
    columns = [column[0] for column in cursor.description]
    rows = [dict(zip(columns, row)) for row in cursor]
    if single and not rows:
        raise ValueError("Unknown mail ID or private message")
    print(json.dumps(rows[0] if single else rows, ensure_ascii=False))


def mail(args, db):
    cmd = args.command
    production = os.getenv("VELA_ENV") == "production"
    if cmd == "mail:list":
        listing(db.execute("""SELECT id,channel,CASE WHEN private=0 THEN recipient END AS recipient,
                CASE WHEN private=0 THEN subject END AS subject,state,attempts,created_at
                FROM _vx_mail ORDER BY id DESC LIMIT 100"""))
    elif cmd == "mail:show":
        if production:
            raise ValueError("Outbox body inspection is disabled in production")
        listing(db.execute("""SELECT id,recipient,subject,body,state,created_at FROM _vx_mail
                           WHERE id=? AND private=0 AND state<>'private'""", (args.id,)), single=True)
    elif cmd == "mail:work":
        delivery.worker(db, args.channel, args.limit, args.watch)
    elif cmd == "mail:send":
        if delivery.deliver(db, args.id) != "sent":
            raise ValueError("Delivery unconfirmed. Verify with the relay before retrying.")
    elif cmd == "mail:retry":
        delivery.recover(db)
        changed = db.execute("""UPDATE _vx_mail SET state='pending',next_at=0 WHERE id=?
                            AND (state='failed' OR (state='uncertain' AND ?))""", (args.id, args.confirmed))
        if not changed.rowcount:
            raise ValueError("Only failed items or uncertain items reconciled with --confirmed can be retried")


def schedule(command, db=None):
    while True:
        count = tick(db) if db is not None else int(redis.call("schedule:run"))
        if count or command == "schedule:run":
            print(f"Queued {count} scheduled job(s)", flush=True)
        if command == "schedule:run":
            return
        time.sleep(1)


def run(args, app, database, program=None):
    cmd = args.command
    driver = os.getenv("VELA_QUEUE_DRIVER") or "sqlite"
    if driver not in ("sqlite", "redis", "sqs"):
        raise ValueError("Expected VELA_QUEUE_DRIVER=sqlite, redis or sqs")
    if driver != "sqs" and (cmd in ("queue:push-many", "queue:scheduled", "queue:resolve", "queue:unschedule") or
                            cmd.startswith("queue:redrive")):
        raise ValueError("Set VELA_QUEUE_DRIVER=sqs for this command")
    if driver == "sqs" and cmd.startswith("batch:"):
        raise ValueError("Job batches require the SQLite or Redis queue")
    if driver == "redis" and cmd.startswith("batch:"):
        return batches.run(args)
    if driver == "sqs" and cmd.startswith(("queue:", "schedule:", "workflow:", "event:", "flag:")):
        from service import sqs
        return sqs.run(args, app, database, program)
    if cmd == "queue:push" and args.tries is None:
        args.tries = 3
    remote = driver == "redis"
    if cmd == "queue:install" and not remote:
        raise ValueError("Set VELA_QUEUE_DRIVER=redis before installing queue functions")
    if cmd == "queue:push" and (args.unique == "" or (args.debounce and not args.unique)):
        raise ValueError("Debouncing requires a nonempty --unique key")
    if cmd == "queue:work":
        return work(app, database, program, args, remote)
    if remote and cmd.startswith(("queue:", "schedule:", "workflow:", "event:", "flag:")):
        if cmd in ("schedule:run", "schedule:work"):
            return schedule(cmd)
        return distributed.action(args)
    with closing(sqlite3.connect(database)) as db, db:
        if cmd.startswith("batch:"):
            batches.run(args, db)
        elif cmd.startswith("workflow:"):
            workflows.command(args, db)
        elif cmd.startswith("mail:"):
            mail(args, db)
        elif cmd in ("queue:pause", "queue:resume"):
            db.execute("UPDATE _vx_queue_control SET paused=? WHERE id=1", (cmd == "queue:pause",))
        elif cmd == "queue:restart":
            db.execute("UPDATE _vx_queue_control SET generation=generation+1 WHERE id=1")
        elif cmd == "queue:cancel":
            if not db.execute("DELETE FROM _vx_jobs WHERE id=? AND batch_key IS NULL", (args.id,)).rowcount:
                raise ValueError("Unknown job")
        elif cmd == "queue:push":
            if args.delay > 31536000 or args.unique == "":
                raise ValueError("Expected a delay up to one year and a nonempty job key")
            conflict = ("UPDATE SET payload=excluded.payload,available_at=excluded.available_at "
                        "WHERE attempts=0 AND name=excluded.name" if args.debounce else "NOTHING")
            cursor = db.execute("""INSERT INTO _vx_jobs(name,payload,available_at,dedupe,tries,timeout)
                                 VALUES (?,?,unixepoch()+?,?,?,?) ON CONFLICT DO """ + conflict + " RETURNING id",
                                (args.name, args.payload, args.delay,
                                 "job:" + args.unique if args.unique else None, args.tries, args.timeout))
            row = cursor.fetchone()
            print(f"Queued job {row[0]}" if row else "Job already pending")
        elif cmd == "queue:failed":
            listing(db.execute("SELECT id,name,attempts,failed_at,error FROM _vx_jobs "
                               "WHERE failed_at IS NOT NULL ORDER BY id"))
        elif cmd == "queue:stats":
            listing(db.execute(f"""SELECT CASE WHEN failed_at IS NOT NULL THEN 'failed'
                WHEN NOT {batches.ELIGIBLE} THEN 'blocked'
                WHEN available_at<=unixepoch() THEN 'ready'
                WHEN attempts>0 AND error IS NULL THEN 'reserved' ELSE 'delayed' END state,
                count(*) count FROM _vx_jobs AS j GROUP BY state ORDER BY state"""))
        elif cmd == "queue:retry":
            result = db.execute("UPDATE _vx_jobs SET failed_at=NULL, error=NULL, available_at=unixepoch(), "
                                "attempts=0, generation=generation+1 WHERE id=? AND failed_at IS NOT NULL AND batch_key IS NULL",
                                (args.id,))
            if not result.rowcount:
                raise ValueError("Expected a failed job ID")
        elif cmd == "schedule:add":
            db.execute("INSERT INTO _vx_schedules(name,payload,period) VALUES (?,?,?) ON CONFLICT(name) "
                       "DO UPDATE SET payload=excluded.payload, period=excluded.period",
                       (args.name, args.payload, args.every))
        elif cmd == "schedule:at":
            calendar_jobs.register(args, db)
        elif cmd == "schedule:remove-at":
            db.execute("DELETE FROM _vx_calendar WHERE task=?", (args.task,))
        elif cmd == "schedule:remove":
            db.execute("DELETE FROM _vx_schedules WHERE name=?", (args.name,))
        elif cmd == "schedule:list":
            if db.execute("SELECT 1 FROM _vx_calendar LIMIT 1").fetchone():
                listing(db.execute("""SELECT name,period,next_at,NULL task,NULL clock,NULL zone,NULL days,
                                   NULL monthday,NULL last_day FROM _vx_schedules UNION ALL
                                   SELECT name,NULL,NULL,task,clock,zone,days,monthday,last_day FROM _vx_calendar
                                   ORDER BY name, task"""))
            else:
                listing(db.execute("SELECT name, period, next_at FROM _vx_schedules ORDER BY name"))
        elif cmd in ("schedule:run", "schedule:work"):
            schedule(cmd, db)
        elif cmd == "event:listen":
            db.execute("INSERT INTO _vx_listeners VALUES (?,?) ON CONFLICT DO NOTHING", (args.event, args.name))
        elif cmd == "event:forget":
            db.execute("DELETE FROM _vx_listeners WHERE event=? AND handler=?", (args.event, args.name))
        elif cmd == "event:emit":
            db.execute("INSERT INTO _vx_jobs(name,payload) SELECT handler,? FROM _vx_listeners "
                       "WHERE event=? ORDER BY handler", (args.payload, args.event))
        elif cmd == "event:list":
            listing(db.execute("SELECT event,handler FROM _vx_listeners ORDER BY event,handler"))
        elif cmd == "flag:set":
            db.execute("INSERT INTO _vx_features VALUES (?,?,?,?) ON CONFLICT(name,scope) DO UPDATE SET "
                       "value=excluded.value,percent=excluded.percent", (args.name,args.scope,args.value,args.percent))
        elif cmd == "flag:forget":
            db.execute("DELETE FROM _vx_features WHERE name=? AND scope=?", (args.name, args.scope))
        elif cmd == "flag:list":
            listing(db.execute("SELECT name,scope,value,percent FROM _vx_features ORDER BY name,scope"))
        elif cmd == "cache:clear":
            db.execute("DELETE FROM _vx_cache")
            for table in ("_vx_swr", "_vx_cache_counters"):
                if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone():
                    db.execute(f"DELETE FROM {table}")
        elif cmd == "notifications:list":
            listing(db.execute("SELECT id, message, created_at, read_at FROM _vx_notifications "
                               "WHERE recipient=? ORDER BY id DESC LIMIT 100", (args.recipient,)))
        else:
            raise ValueError(f"Unknown service command: {cmd}")
