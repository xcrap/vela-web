"""Repeat a registered application command after each completion."""

import os
import random
import signal
import subprocess
import sys
import time


def invoke(command, payload, app, timeout):
    with subprocess.Popen(command, cwd=app, stdin=subprocess.PIPE, start_new_session=True) as child:
        try:
            child.communicate(input=payload, timeout=timeout)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(child.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            child.wait()
            return "timed out"
        if child.returncode:
            return f"exited with status {child.returncode}"
    return None


def work(args, command, payload, app):
    if not 10 <= args.interval_ms <= 86400000 or not 0 <= args.jitter_ms <= args.interval_ms:
        raise ValueError("Use a tick interval of 10–86400000 ms and jitter no larger than the interval")
    if not 1 <= args.timeout_ms <= 3600000 or (args.max_runs is not None and args.max_runs < 1):
        raise ValueError("Use a tick timeout of 1–3600000 ms and a positive run count")

    stopping = False

    def stop(signum, frame):
        nonlocal stopping
        stopping = True

    def run():
        error = invoke(command, payload, app, args.timeout_ms / 1000)
        if error:
            print(f"Tick {args.name} {error}", file=sys.stderr, flush=True)
        return bool(error)

    handlers = {sig: signal.signal(sig, stop) for sig in (signal.SIGINT, signal.SIGTERM)}
    count = failures = 0
    try:
        while not stopping and (args.max_runs is None or count < args.max_runs):
            if count or not args.immediate:
                delay = args.interval_ms + random.randint(0, args.jitter_ms)
                end = time.monotonic() + delay / 1000
                while not stopping:
                    left = end - time.monotonic()
                    if left <= 0:
                        break
                    time.sleep(min(left, 0.1))
            if stopping:
                break
            failures += run()
            count += 1
        if stopping and args.on_shutdown:
            failures += run()
    finally:
        for sig, previous in handlers.items():
            signal.signal(sig, previous)
    if failures:
        raise ValueError(f"{failures} tick invocation(s) failed")
