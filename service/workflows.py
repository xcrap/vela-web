"""One ordered, immutable plan per run key. The next step is a durable cursor."""

import json
import re
import sqlite3
from .queue import backoff
from .steps import payload_text, perform


def bounded(value, maximum):
    return type(value) is int and 1 <= value <= maximum


def validate_job(job, index):
    if (not isinstance(job, dict) or set(job) - {"job", "payload", "from"} or
            not isinstance(job.get("job"), str) or not re.fullmatch(r"[A-Za-z0-9._-]{1,80}", job["job"])):
        raise ValueError(f"Invalid operation at step {index}")
    if "from" in job:
        if "payload" in job or type(job["from"]) is not int or not 0 <= job["from"] < index:
            raise ValueError(f"Expected a previous result index at step {index}")
    else:
        payload_text(job.get("payload", ""))


def validate(plan):
    if not isinstance(plan, list) or not 1 <= len(plan) <= 100:
        raise ValueError("Expected 1 to 100 workflow steps")
    waits = set()
    for i, step in enumerate(plan):
        if not isinstance(step, dict):
            raise ValueError("Expected a workflow step object")
        if set(step) == {"sleep"} and bounded(step["sleep"], 31536000):
            continue
        if ("wait" in step and set(step) <= {"wait", "timeout"} and isinstance(step["wait"], str)
                and bounded(step.get("timeout", 1), 31536000)):
            name = step["wait"]
            if re.fullmatch(r"[a-zA-Z0-9._-]{1,100}", name) and name not in waits:
                waits.add(name)
                continue
        if not bounded(step.get("timeout", 30), 3600) or not bounded(step.get("tries", 3), 100):
            raise ValueError(f"Invalid retries or timeout at step {i}")
        op = {key: value for key, value in step.items() if key not in ("timeout", "tries")}
        if set(op) == {"parallel"}:
            branches = op["parallel"]
            if not isinstance(branches, list) or not 1 <= len(branches) <= 8:
                raise ValueError(f"Expected 1 to 8 parallel jobs at step {i}")
            for job in branches:
                validate_job(job, i)
        else:
            validate_job(op, i)
    return plan


def canonical(raw):
    try:
        return json.dumps(validate(json.loads(raw)), sort_keys=True, separators=(",", ":"), allow_nan=False)
    except RecursionError:
        raise ValueError("Workflow exceeds nesting limit") from None


def checkpoint(db, key, position, total, name, result, attempts):
    db.execute("DELETE FROM _vx_branches WHERE run_key=? AND position=?", (key, position))
    db.execute("""INSERT INTO _vx_steps(run_key,position,name,result,attempts) VALUES (?,?,?,?,?)""",
               (key, position, name, result, attempts))
    db.execute("""UPDATE _vx_runs SET position=position+1,state=?,available_at=unixepoch(),
               attempts=0,waiting_for=NULL,error=NULL,deadline=NULL WHERE run_key=?""",
               ("done" if position + 1 == total else "ready", key))


def fail(db, key, reason):
    db.execute("UPDATE _vx_runs SET state='failed',error=? WHERE run_key=?", (reason, key))
    return True


def advance(db, app, database, program):
    """Return None if idle, otherwise whether this attempt failed."""
    with db:
        db.execute("BEGIN IMMEDIATE")
        if db.execute("SELECT paused FROM _vx_queue_control WHERE id=1").fetchone()[0]:
            return None
        row = db.execute("""SELECT run_key,plan,position,state,attempts,generation+1,execution FROM _vx_runs
            WHERE (state IN ('ready','running','sleeping') OR (state='waiting' AND deadline IS NOT NULL))
            AND available_at<=unixepoch()
            ORDER BY available_at,rowid LIMIT 1""").fetchone()
        if not row:
            return None
        key, raw, position, state, attempts, generation, execution = row
        try:
            plan = validate(json.loads(raw))
        except (ValueError, RecursionError):
            return fail(db, key, "invalid workflow plan")
        step = plan[position]
        if "sleep" in step:
            if state == "sleeping":
                checkpoint(db, key, position, len(plan), "sleep", "null", 1)
            else:
                db.execute("UPDATE _vx_runs SET state='sleeping',available_at=unixepoch()+? WHERE run_key=?",
                           (step["sleep"], key))
            return False
        if "wait" in step:
            signal = db.execute("SELECT payload FROM _vx_signals WHERE run_key=? AND name=?",
                                (key, step["wait"])).fetchone()
            if signal:
                checkpoint(db, key, position, len(plan), step["wait"], signal[0], 1)
                db.execute("DELETE FROM _vx_signals WHERE run_key=? AND name=?", (key, step["wait"]))
            elif state == "waiting":
                return fail(db, key, "signal timed out")
            else:
                timeout = step.get("timeout")
                db.execute("""UPDATE _vx_runs SET state='waiting',waiting_for=?,deadline=unixepoch()+?,
                           available_at=unixepoch()+? WHERE run_key=?""", (step["wait"], timeout, timeout or 0, key))
            return False
        tries = step.get("tries", 3)
        timeout = step.get("timeout", 30)
        if attempts >= tries:
            return fail(db, key, "final step lease expired")
        db.execute("""UPDATE _vx_runs SET state='running',attempts=attempts+1,generation=?,
                   available_at=unixepoch()+? WHERE run_key=?""", (generation, timeout + 30, key))

    def current():
        return db.execute("""SELECT 1 FROM _vx_runs WHERE run_key=? AND state='running'
                          AND generation=? AND execution IS ?""", (key, generation, execution)).fetchone()

    def previous(index):
        return db.execute("SELECT result FROM _vx_steps WHERE run_key=? AND position=?", (key, index)).fetchone()[0]

    def saved(branch):
        row = db.execute("SELECT result FROM _vx_branches WHERE run_key=? AND position=? AND branch=?",
                         (key, position, branch)).fetchone()
        return row[0] if row else None

    def store(branch, value):
        with db:
            db.execute("BEGIN IMMEDIATE")
            if current():
                db.execute("INSERT INTO _vx_branches VALUES (?,?,?,?)", (key, position, branch, value))

    result, error = perform(app, database, program, step, f"workflow:{execution or key}:{position}",
                            attempts + 1, current, previous, saved, store)
    with db:
        db.execute("BEGIN IMMEDIATE")
        if not current():
            return False  # Cancelled or another worker recovered the lease.
        if error:
            db.execute("UPDATE _vx_runs SET state=?,available_at=unixepoch()+?,error=? WHERE run_key=?",
                       ("failed" if attempts + 1 >= tries else "ready", backoff(attempts + 1), error, key))
            return True
        checkpoint(db, key, position, len(plan), step.get("job", "parallel"), result, attempts + 1)
        return False


def command(args, db):
    key = getattr(args, "key", None)
    if args.command == "workflow:start":
        db.execute("""INSERT INTO _vx_runs(run_key,plan) VALUES (?,?)
                   ON CONFLICT(run_key) DO UPDATE SET plan=excluded.plan""",
                   (key, canonical(args.plan)))
    elif args.command == "workflow:resume":
        db.execute("INSERT INTO _vx_signals(run_key,name,payload) VALUES (?,?,?)", (key, args.name, args.payload))
    elif args.command == "workflow:pause":
        if not db.execute("""UPDATE _vx_runs SET prior=state,state='paused' WHERE run_key=?
                          AND state IN ('ready','waiting','sleeping')""", (key,)).rowcount:
            raise ValueError("Expected a workflow between steps")
    elif args.command == "workflow:continue":
        if not db.execute("""UPDATE _vx_runs SET state=prior,prior=NULL WHERE run_key=?
                          AND state='paused'""", (key,)).rowcount:
            raise ValueError("Expected a paused workflow")
    elif args.command == "workflow:forget":
        if not db.execute("""DELETE FROM _vx_runs WHERE run_key=?
                          AND state IN ('done','cancelled','failed')""", (key,)).rowcount:
            raise ValueError("Expected a finished, cancelled or failed workflow")
        db.execute("DELETE FROM _vx_steps WHERE run_key=?", (key,))
        db.execute("DELETE FROM _vx_branches WHERE run_key=?", (key,))
        db.execute("DELETE FROM _vx_signals WHERE run_key=?", (key,))
    elif args.command == "workflow:cancel":
        if not db.execute("""UPDATE _vx_runs SET generation=generation+1,state='cancelled'
                          WHERE run_key=? AND state NOT IN ('cancelled','done')""", (key,)).rowcount:
            raise ValueError("Expected an unfinished workflow")
    elif args.command == "workflow:retry":
        if not db.execute("""UPDATE _vx_runs SET generation=generation+1,state='ready',attempts=0,
                          error=NULL,deadline=NULL,waiting_for=NULL,available_at=unixepoch()
                          WHERE run_key=? AND state='failed'""", (key,)).rowcount:
            raise ValueError("Expected a failed workflow")
    else:
        db.row_factory = sqlite3.Row
        rows = [dict(r) for r in db.execute("""SELECT run_key,state,position,attempts,available_at,
                waiting_for,deadline,error FROM _vx_runs WHERE (? IS NULL OR run_key=?) ORDER BY rowid DESC LIMIT 100""",
                (key, key))]
        if key is not None:
            if not rows:
                raise ValueError("Unknown workflow")
            rows[0]["completed"] = [dict(r) for r in db.execute("""SELECT position,name,attempts,completed_at
                FROM _vx_steps WHERE run_key=? ORDER BY position""", (key,))]
        print(json.dumps(rows if key is None else rows[0]))
