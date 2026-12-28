"""One step lease owns its fan-out. Checkpoint each successful branch separately."""

from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
import json
import threading
from .queue import execute


def payload_text(value):
    text = value if isinstance(value, str) else json.dumps(value, separators=(",", ":"), allow_nan=False)
    if "\x00" in text or len(text.encode("utf-8")) > 16384:
        raise ValueError("Invalid step payload")
    return text


def perform(app, database, program, step, token, attempt, current, previous, saved, store):
    timeout = step.get("timeout", 30)

    def inputs(job):
        return previous(job["from"]) if "from" in job else payload_text(job.get("payload", ""))

    if "parallel" not in step:
        return execute(app, database, program, step["job"], inputs(step), timeout,
                       result=True, token=token, current=current, attempt=attempt)

    branches = step["parallel"]
    values = [None] * len(branches)
    errors = 0
    stopped = threading.Event()
    with ThreadPoolExecutor(max_workers=len(branches)) as pool:
        running = {}
        try:
            for i, job in enumerate(branches):
                values[i] = saved(i)
                if values[i] is None:
                    task = pool.submit(execute, app, database, program, job["job"], inputs(job), timeout,
                                       result=True, token=f"{token}:{i}", attempt=attempt,
                                       current=lambda: not stopped.is_set())
                    running[task] = i
            while running:
                completed, _ = wait(running, return_when=FIRST_COMPLETED, timeout=0.5)
                if not current():
                    return "", "cancelled"
                for task in completed:
                    index = running.pop(task)
                    result, error = task.result()
                    if error:
                        errors += 1
                    else:
                        store(index, result)
                        values[index] = result
        finally:
            stopped.set()
    if errors:
        return "", f"{errors} parallel branch(es) failed"
    output = json.dumps(values, separators=(",", ":"), ensure_ascii=False)
    if len(output.encode()) > 16384:
        return "", "parallel result exceeds 16 KiB"
    return output, None
