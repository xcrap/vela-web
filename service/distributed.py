"""Remote workers execute only registered local app handlers, never Redis-supplied code."""

from base64 import b64encode
from hashlib import sha256
import json
import os
from . import calendar_jobs, redis, workflows
from .queue import execute
from .steps import perform


def action(args):
    cmd = args.command
    if cmd == "queue:install":
        redis.namespace()
        redis.install()
        print("Installed Redis queue and workflow functions")
    elif cmd == "queue:push":
        value = redis.call(cmd, args.name, args.payload, args.delay, args.unique or "",
                           args.tries, args.timeout, int(args.debounce))
        print(f"Queued job {value}" if value else "Job already pending")
    elif cmd in ("queue:retry", "queue:cancel"):
        redis.call(cmd, args.id)
    elif cmd == "schedule:add":
        redis.call(cmd, args.name, args.payload, args.every)
    elif cmd == "schedule:remove":
        redis.call(cmd, args.name)
    elif cmd == "schedule:at":
        calendar_jobs.timezone(args.timezone)
        config = [args.clock, args.timezone, args.days, args.day_of_month]
        redis.call(cmd, args.task, args.name, args.payload, json.dumps(config))
    elif cmd == "schedule:remove-at":
        redis.call(cmd, args.task)
    elif cmd == "workflow:start":
        redis.call(cmd, args.key, workflows.canonical(args.plan))
    elif cmd == "workflow:resume":
        redis.call(cmd, args.key, args.name, args.payload)
    elif cmd == "workflow:status":
        state = json.loads(redis.call(cmd, args.key))
        state.setdefault("completed", [])
        print(json.dumps(state))
    elif cmd in ("workflow:retry", "workflow:cancel", "workflow:pause", "workflow:continue", "workflow:forget"):
        redis.call(cmd, args.key)
    elif cmd in ("event:listen", "event:forget"):
        redis.call(cmd, args.event, args.name)
    elif cmd == "event:emit":
        redis.call(cmd, args.event, args.payload)
    elif cmd == "flag:list":
        cursor, seen = "0", set()
        print("[", end="")
        while True:
            page = json.loads(redis.call(cmd, cursor))
            for row in page["rows"]:
                identity = (row["name"], row["scope"])
                if identity not in seen:
                    print(("," if seen else "") + json.dumps(row), end="")
                    seen.add(identity)
            cursor = page["cursor"]
            if cursor == "0":
                break
        print("]")
    elif cmd == "flag:set":
        redis.call(cmd, args.name, args.scope, args.value, args.percent)
    elif cmd == "flag:forget":
        redis.call(cmd, args.name, args.scope)
    else:
        output = redis.call(cmd)
        if output:
            print(output)


def step(app, database, program, raw):
    if raw in ("advanced", "failed"):
        return False, raw == "failed"
    run = json.loads(raw)
    key, pos, lease = run["run_key"], run["position"], run["lease"]
    try:
        job = workflows.validate(json.loads(run["plan"]))[pos]
    except (ValueError, RecursionError):
        redis.call("workflow:finish", key, lease, "invalid workflow plan", "")
        return False, True
    def current():
        return redis.call("workflow:current", key, lease) == "1"

    def previous(index):
        return redis.call("workflow:result", key, index)

    def saved(index):
        raw = redis.call("workflow:branch", key, lease, index)
        return raw[1:] if raw else None

    def store(index, value):
        redis.call("workflow:store", key, lease, index, value)

    token = f"{redis.namespace()}workflow:{run['serial']}:{pos}"
    result, error = perform(app, database, program, job, token, run["attempts"], current, previous, saved, store)
    accepted = redis.call("workflow:finish", key, lease, error or "", result) == "1"
    return False, accepted and bool(error)


def run_attempt(app, database, program, prefer_flow):
    # Publish only a digest with this reservation. A retried job receives a
    # fresh grant. A cancelled job has no live lease to claim.
    grant = None
    if os.getenv("VELA_SLACK_JOB_RESPONSES") == "1":
        grant = f"1:{os.getpid()}:{os.urandom(32).hex()}"

    def reserve():
        if not grant:
            return redis.call("queue:reserve")
        return redis.call("queue:reserve", b64encode(sha256(grant.encode()).digest()).decode())

    raw = "" if prefer_flow else reserve()
    if not raw:
        run = redis.call("workflow:claim")
        if run:
            return step(app, database, program, run)
        if not prefer_flow or not (raw := reserve()):
            return None
    job = json.loads(raw)
    number, lease = job["id"], job["lease"]

    def current():
        return redis.call("queue:current", number, lease) == "1"

    _, error = execute(app, database, program, job["name"], job["payload"], job["timeout"],
                       token=f"{redis.namespace()}job:{number}", current=current, attempt=job["attempts"],
                       reply_lease=grant if job.get("slack_response") else None)
    accepted = redis.call("queue:finish", number, lease, error or "") == "1"
    if accepted:
        print(f"Job {number} {job['name']} attempt {job['attempts']}: {error or 'completed'}", flush=True)
    return True, accepted and bool(error)
