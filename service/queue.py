"""SQLite reservations, bounded child processes and the shared worker loop."""

from collections import namedtuple
from hashlib import sha256
import os
import selectors
import signal
import sqlite3
import subprocess
import time

from . import calendar_jobs
from .batches import ELIGIBLE

Job = namedtuple("Job", "number name payload attempt generation timeout")


def tick(db, now=None):
    """Advance the clock even if a previous occurrence is still pending."""
    with db:
        db.execute("BEGIN IMMEDIATE")
        if now is None:
            now, = db.execute("SELECT unixepoch()").fetchone()
        jobs = db.execute("""INSERT INTO _vx_jobs(name,payload,dedupe)
            SELECT name,payload,'schedule:'||name FROM _vx_schedules
            WHERE next_at<=? ORDER BY next_at,name ON CONFLICT DO NOTHING""", (now,))
        db.execute("""UPDATE _vx_schedules SET next_at=next_at+((?-next_at)/period+1)*period
                   WHERE next_at<=?""", (now, now))
        return jobs.rowcount + calendar_jobs.dispatch(db, now)


def reserve(db):
    with db:
        db.execute("BEGIN IMMEDIATE")
        if db.execute("SELECT paused FROM _vx_queue_control WHERE id=1").fetchone()[0]:
            return
        db.execute("""UPDATE _vx_jobs SET failed_at=unixepoch(),error='lease expired'
                   WHERE failed_at IS NULL AND attempts>=tries AND available_at<=unixepoch()""")
        row = db.execute(f"""SELECT id,name,payload,attempts+1,generation+1,timeout FROM _vx_jobs AS j
                         WHERE failed_at IS NULL AND attempts<tries AND available_at<=unixepoch()
                         AND {ELIGIBLE} ORDER BY available_at,id LIMIT 1""").fetchone()
        if row:
            db.execute("""UPDATE _vx_jobs SET available_at=unixepoch()+timeout+30,attempts=attempts+1,
                       generation=generation+1,error=NULL WHERE id=?""", (row[0],))
            return Job(*row)


def backoff(attempt):
    return min(3600, 2 ** min(attempt, 12))


def finish(db, job, error):
    with db:
        if error:
            result = db.execute("""UPDATE _vx_jobs SET error=?,available_at=unixepoch()+?,
                failed_at=CASE WHEN attempts>=tries THEN unixepoch() END
                WHERE id=? AND generation=? AND failed_at IS NULL""",
                (error, backoff(job.attempt), job.number, job.generation))
        else:
            result = db.execute("DELETE FROM _vx_jobs WHERE id=? AND generation=? AND failed_at IS NULL",
                                (job.number, job.generation))
        if not result.rowcount:
            raise ValueError(f"Job {job.number} lease expired")
    print(f"Job {job.number} {job.name} attempt {job.attempt}: {error or 'completed'}", flush=True)


def step_output(command, app, env, payload, timeout, capture, current):
    """Bound both pipes and elapsed time even if a handler writes continuously."""
    deadline = time.monotonic() + timeout
    probe = time.monotonic() + 0.5
    with subprocess.Popen(command, cwd=app, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, bufsize=0) as child, \
            selectors.DefaultSelector() as streams:
        output = bytearray()
        try:
            if payload:
                streams.register(child.stdin, selectors.EVENT_WRITE)
            else:
                child.stdin.close()
            streams.register(child.stdout, selectors.EVENT_READ)
            while streams.get_map() or child.poll() is None:
                now = time.monotonic()
                if now >= deadline:
                    raise subprocess.TimeoutExpired(command, timeout)
                if current and now >= probe:
                    if not current():
                        return "", "cancelled"
                    probe = time.monotonic() + 0.5
                remaining = (min(deadline, probe) if current else deadline) - time.monotonic()
                if remaining <= 0:
                    continue
                if not streams.get_map():
                    try:
                        child.wait(timeout=remaining)
                    except subprocess.TimeoutExpired:
                        pass
                    continue
                for key, _ in streams.select(remaining):
                    pipe = key.fileobj
                    if pipe == child.stdin:
                        try:
                            payload = payload[pipe.write(payload[:512]):]
                        except BrokenPipeError:
                            payload = b""
                        if payload:
                            continue
                    else:
                        data = pipe.read(4096)
                        if data:
                            if not capture:
                                continue
                            output.extend(data)
                            if len(output) > 16385 or b"\x00" in data:
                                return "", "invalid step result"
                            continue
                    streams.unregister(pipe)
                    pipe.close()
            code = child.returncode
            if code:
                return "", f"exit status {code}"
            raw = output.removesuffix(b"\n")
            if len(raw) > 16384:
                return "", "invalid step result"
            return raw.decode("utf-8"), None
        finally:
            if child.poll() is None:
                child.kill()


def execute(app, database, program, name, payload, timeout, *, result=False, token=None, current=None,
            attempt=1, private=False, reply_lease=None):
    """Run the registered handler. Production and workflow payloads travel on stdin."""
    env = os.environ.copy()
    if private:
        # A registered job does not need the worker's SQS receive/delete privileges.
        env = {k: v for k, v in env.items() if not k.startswith(("AWS_", "VELA_SQS_"))}
    env["VELA_JOB_ATTEMPT"] = str(attempt)
    env["VELA_JOB_ID"] = token or ""
    env.pop("VELA_SLACK_JOB_LEASE", None)
    if reply_lease:
        env["VELA_SLACK_JOB_LEASE"] = reply_lease
    use_pipe = private or result or bool(reply_lease) or env.get("VELA_ENV") == "production"
    command = [program, "--job-stdin" if use_pipe else "--job", name, "" if use_pipe else payload, database]
    try:
        data = payload.encode() if use_pipe else b""
        return step_output(command, app, env, data, timeout, result, current)
    except subprocess.TimeoutExpired:
        return "", "handler timed out"
    except (OSError, ValueError):
        return "", "handler execution failed"


def _slack_lease(db, job):
    """Bind this child to one current SQLite reservation. Keep only the digest on disk."""
    if os.getenv("VELA_SLACK_JOB_RESPONSES") != "1":
        return
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='_vx_slack_replies'").fetchone():
        return
    # Ordinary jobs need neither a random grant nor a second write transaction.
    if not db.execute("""SELECT 1 FROM _vx_slack_replies WHERE job_id=? AND lease IS NULL
                         AND expires_at>unixepoch()""", (job.number,)).fetchone():
        return
    lease = f"{job.generation}:{os.getpid()}:{os.urandom(32).hex()}"
    with db:
        grant = db.execute("""UPDATE _vx_slack_replies SET lease=? WHERE job_id=? AND lease IS NULL AND expires_at>unixepoch()
                AND EXISTS (SELECT 1 FROM _vx_jobs WHERE id=job_id AND generation=? AND attempts=?
                    AND name=? AND payload=? AND failed_at IS NULL AND error IS NULL
                    AND available_at>unixepoch()+30)""",
                (sha256(lease.encode()).digest(), job.number, job.generation, job.attempt,
                 job.name, job.payload))
        if grant.rowcount != 1:
            raise sqlite3.IntegrityError("Slack response lease not granted")
    return lease


def local_attempt(db, app, database, program, prefer_flow):
    from .workflows import advance
    job = None if prefer_flow else reserve(db)
    if not job:
        result = advance(db, app, database, program)
        if result is not None:
            return False, result
        if not prefer_flow or not (job := reserve(db)):
            return None

    def current():
        return db.execute("SELECT 1 FROM _vx_jobs WHERE id=? AND generation=? AND failed_at IS NULL",
                          (job.number, job.generation)).fetchone()

    try:
        lease = _slack_lease(db, job)
    except (sqlite3.Error, OSError):
        # Fail this reservation before running the handler. Keep provider and
        # database details out of job errors and let the next job proceed.
        error = "Slack response lease unavailable"
    else:
        _, error = execute(app, database, program, job.name, job.payload, job.timeout,
                           token=f"job:{job.number}", current=current, attempt=job.attempt, reply_lease=lease)
    try:
        finish(db, job, error)
    except ValueError:
        if current():
            raise
        return True, False
    return True, bool(error)


def work(app, database, program, args, remote, *, external=None):
    """Use a separate SQLite connection per thread. Drain on restart or SIGTERM."""
    from concurrent.futures import ThreadPoolExecutor
    from contextlib import closing
    import threading
    from . import distributed, redis

    if not program or args.limit < 1 or args.concurrency > 32:
        raise ValueError("Expected a compiled program, positive job limit and up to 32 workers")
    stop = threading.Event()

    def generation():
        if external:
            return None
        if remote:
            return redis.call("queue:generation")
        with closing(sqlite3.connect(database)) as db:
            return db.execute("SELECT generation FROM _vx_queue_control WHERE id=1").fetchone()[0]

    def attempt(prefer_flow):
        if external:
            return external()
        if remote:
            return distributed.run_attempt(app, database, program, prefer_flow)
        with closing(sqlite3.connect(database)) as db:
            return local_attempt(db, app, database, program, prefer_flow)

    initial = generation()
    previous = None
    if threading.current_thread() is threading.main_thread():
        previous = signal.signal(signal.SIGTERM, lambda *_: stop.set())
    try:
        with ThreadPoolExecutor(max_workers=args.concurrency) as pool:
            prefer_flow = False
            while not stop.is_set():
                failures, remaining = 0, args.limit
                while remaining and not stop.is_set():
                    if generation() != initial:
                        return
                    width = min(args.concurrency, remaining)
                    results = list(pool.map(attempt, (prefer_flow ^ bool(i % 2) for i in range(width))))
                    if not any(results):
                        break
                    for result in results:
                        if result is not None:
                            prefer_flow, error = result
                            failures += bool(error)
                            remaining -= 1
                if not args.watch:
                    if failures:
                        raise ValueError(f"{failures} job attempt(s) failed")
                    return
                if remaining:
                    stop.wait(1)
    finally:
        if previous is not None:
            signal.signal(signal.SIGTERM, previous)
