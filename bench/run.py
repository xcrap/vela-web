#!/usr/bin/env python3
"""Compare persistent GET /api/notes workers using the real loopback transport."""
import argparse
import datetime
import hashlib
from itertools import permutations
import json
import os
from pathlib import Path
import random
import resource
import subprocess
import sys
import tempfile
import time

sys.dont_write_bytecode = True
from build import APP, LANGS, build, cpu_sampler, environment, sha, worker
from fixture import ROWS, clients, expected, preflight
from bench.run import MARGIN, ROUNDS, compare, stats

ALPHA = 0.05 / (len(LANGS) - 1)
BATCH = 64
WARMUP = 4


def orderings():
    # Every language occupies each position equally often. Shuffle the six
    # permutations within each block to spread load drift across the workers.
    rng = random.Random(504)
    orders = list(permutations(LANGS))
    if ROUNDS % len(orders):
        raise ValueError("Worker schedule must end on a balanced block")
    for _ in range(ROUNDS // len(orders)):
        rng.shuffle(orders)
        yield from orders


def measure(exe, db, output, cpu, workers):
    start = time.perf_counter_ns()
    with worker.running(APP, exe, db, workers=workers) as server:
        ready = time.perf_counter_ns() - start
        pids = [proc.pid for proc in server.processes]
        startup = sum(cpu(pid) for pid in pids)
        with clients(server, output) as send:
            send(WARMUP * workers)
            before = [cpu(pid) for pid in pids]
            begin = time.perf_counter_ns()
            send(BATCH)
            wall = time.perf_counter_ns() - begin
            deltas = [cpu(pid) - initial for pid, initial in zip(pids, before)]
        if min(deltas) < 0 or min(wall, sum(deltas)) <= 0:
            raise ValueError("Missing or nonpositive worker clock reading")
    return {"startup_wall_ns": ready, "startup_cpu_ns": startup,
            "wall_ns": wall, "cpu_ns": sum(deltas), "worker_cpu_ns": deltas}


def benchmark(work, db, programs, builds, count, workers):
    cpu = cpu_sampler(work)
    # Detect a wrong Mach scale or CPU counter interpretation independently
    # using the driver's own accumulated user + system resource usage.
    usage = resource.getrusage(resource.RUSAGE_SELF)
    own_ns = (usage.ru_utime + usage.ru_stime) * 1e9
    if not 0.8 <= cpu(os.getpid()) / own_ns <= 1.2:
        raise ValueError("Darwin CPU counter scale disagrees with getrusage")
    output = expected(ROWS)
    samples = []
    digest = sha(db)
    for i, order in enumerate(orderings()):
        results = {lang: measure(programs[lang], db, output, cpu, workers) for lang in order}
        if sha(db) != digest:
            raise ValueError("GET modified the synthetic database")
        samples.append({"round": i, "order": order, "results": results})
    case = {
        "builds": builds, "preflight_cases": count, "fixture_rows": len(ROWS),
        "database_sha256": digest, "output_bytes": len(output),
        "output_sha256": hashlib.sha256(output).hexdigest(),
        "requests_per_batch": BATCH, "warmup_per_client": WARMUP, "samples": samples,
        "workers": workers, "concurrent_clients": workers,
    }
    for metric in ("startup_wall_ns", "startup_cpu_ns", "wall_ns", "cpu_ns"):
        divisor = 1 if metric.startswith("startup") else BATCH
        times = {lang: [s["results"][lang][metric] / divisor for s in samples] for lang in LANGS}
        case[metric] = {lang: stats(values) for lang, values in times.items()}
        if metric == "cpu_ns":
            case["vs"] = {lang: compare(times["vela"], times[lang], alpha=ALPHA)
                          for lang in LANGS[1:]}
    return case


def display(case, passed):
    print(f"Medians for persistent GET /api/notes with {case['workers']} process(es). Startup is separate.")
    print("Worker       CPU µs/req   Wall µs/req   Startup CPU ms    Startup wall ms")
    for lang in LANGS:
        cells = [case[m][lang]["median"] / d for m, d in (
            ("cpu_ns", 1e3), ("wall_ns", 1e3), ("startup_cpu_ns", 1e6), ("startup_wall_ns", 1e6))]
        print(f"{lang:<10}{cells[0]:12.3f}{cells[1]:14.3f}{cells[2]:17.3f}{cells[3]:19.3f}")
    for lang, result in case["vs"].items():
        print(f"Vela vs {lang} {result['verdict']} (CPU ratio {result['vela_time_over_rival']:.3f})")
    print("Strict performance gate", "PASS" if passed else "FAIL")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="only run untimed preflight")
    mode.add_argument("--strict", action="store_true", help="exit 2 unless both comparisons win")
    parser.add_argument("--json", type=Path, help="new report path")
    parser.add_argument("--workers", type=int, default=1, choices=(1, 2, 4, 8, 16),
                        help="equal numbers of server processes and client threads")
    args = parser.parse_args()
    if args.json and (args.json.exists() or args.check):
        parser.error("--json requires a fresh path and a timed run")
    os.environ["PATH"] += os.pathsep + os.pathsep.join([
        str(Path.home() / ".cargo/bin"), str(Path.home() / "Library/Developer/Blood/bin"),
        "/opt/homebrew/opt/lld@22/bin",
    ])
    env = environment()
    with tempfile.TemporaryDirectory(prefix="vela-notes-") as directory:
        work = Path(directory)
        programs, builds = build(work, args.check)
        db = work / "notes.sqlite3"
        count = preflight(db, programs, args.workers)
        print(f"GET /api/notes passed {count} preflight cases per implementation.", flush=True)
        if args.check:
            return 0
        case = benchmark(work, db, programs, builds, count, args.workers)
    passed = all(v["verdict"] == "win" for v in case["vs"].values())
    report = {
        "time_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "environment": env, "rounds": ROUNDS, "preflight_cases": count,
        "primary_clock": "server process user + system CPU ns per request via proc_pid_rusage",
        "minimum_fraction": MARGIN, "per_comparison_alpha": ALPHA, "strict_pass": passed,
        "cases": {("web_notes" if args.workers == 1 else f"web_notes_{args.workers}"): case},
    }
    display(case, passed)
    if args.json:
        with args.json.open("x", encoding="utf-8") as file:
            json.dump(report, file, indent=2)
            file.write("\n")
    return 2 if args.strict and not passed else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        sys.exit(f"Worker comparison failed: {error}")
