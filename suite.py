"""Run independent files against isolated hosts and count router matches."""

from argparse import ArgumentTypeError
from base64 import b64decode
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal, InvalidOperation
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import tempfile

import checks
from build import compile_app
import source_coverage
from migrations import migrate
from services import prepare
from transport import local_server


def percentage(value):
    try:
        floor = Decimal(value)
        if floor.is_finite() and 0 <= floor <= 100:
            return floor
    except InvalidOperation:
        pass
    raise ArgumentTypeError("expected a percentage from 0 to 100")


def add_commands(commands):
    suite = commands.add_parser("suite", help="run isolated HTTP suites and measure route coverage")
    suite.add_argument("app", type=Path, nargs="?", default=Path.cwd())
    suite.add_argument("--jobs", type=int, default=1, choices=range(1, 9), help="parallel files (default 1)")
    suite.add_argument("--coverage", type=Path, metavar="OUT", help="write route coverage to a new JSON file")
    suite.add_argument("--min-coverage", type=percentage, metavar="PERCENT", help="require this route coverage")
    source_coverage.arguments(suite, percentage)
    suite.add_argument("--browser", action="store_true", help="also run tests/browser/*.json in Chromium")


def discover(app, browser):
    folder = app / "tests"
    if folder.is_symlink() or (browser and (folder / "browser").is_symlink()):
        raise ValueError("Suite directories must not be symbolic links")
    default = app / "tests.json"
    files = [default] if default.exists() or default.is_symlink() else []
    files.extend(sorted(folder.glob("*.json")))
    clients = sorted((folder / "browser").glob("*.json")) if browser else []
    for path in files + clients:
        if path.is_symlink() or not path.is_file():
            raise ValueError(f"Expected a regular suite file: {path.relative_to(app)}")
    if not files and not browser:
        raise ValueError("Expected tests.json or tests/*.json")
    suites = [(path, False) for path in files]
    if browser:
        suites.extend((path, True) for path in clients or [None])
    return suites


def isolated_env():
    return dict({k: v for k, v in os.environ.items() if not k.startswith("VELA_")}, VELA_ENV="testing")


def inventory(app, program):
    text = subprocess.check_output([program, "--routes"], cwd=app, env=isolated_env(), text=True, timeout=30)
    routes = {}
    for line in text.splitlines():
        method, _, pattern = line.partition("\t")
        key = f"{method} {pattern}"
        if not method.isupper() or not pattern.startswith("/") or key in routes:
            raise ValueError(f"Invalid or duplicate route: {line}")
        routes[key] = (method, pattern)
    if not routes:
        raise ValueError("No routes declared by --routes")
    return routes


def chromium(app, address, steps, observe, scratch):
    script = Path(__file__).with_name("suite_browser.cjs")
    base = f"http://{address[0]}:{address[1]}/"
    executable = os.getenv("VELA_TEST_CHROMIUM", "")
    env = dict(isolated_env(), TMPDIR=str(scratch))
    try:
        result = subprocess.run(["node", script, base, executable], input=json.dumps(steps), text=True,
                                capture_output=True, timeout=90, cwd=app, env=env)
    except FileNotFoundError as error:
        raise ValueError("--browser needs Node and Playwright installed") from error
    if result.returncode:
        raise ValueError(result.stderr.strip()[:1200] or "Browser test failed")
    for value in json.loads(result.stdout):
        observe(value)


def execute(app, program, routes, fixture, counters=None):
    path, browser = fixture
    name = str(path.relative_to(app)) if path else "browser smoke"
    hits = Counter()

    def observe(value):
        if value is not None:
            route = b64decode(value, validate=True).decode("utf-8")
            if route not in routes:
                raise ValueError("Matched route missing from --routes")
            hits[route] += 1

    try:
        cases = checks.read_cases(path) if path else [{"visit": "/", "status": 200}]
        with tempfile.TemporaryDirectory(prefix="suite-", dir=program.parent) as temp:
            database = Path(temp) / "app.sqlite3"
            migrate(app, database)
            prepare(database)
            with local_server(app, program, database, isolated=True, counters=counters) as address:
                if browser:
                    chromium(app, address, cases, observe, database.parent)
                else:
                    checks.run_cases(address, cases, observe=observe, database=database)
        return name, len(cases), hits, None
    except (ValueError, OSError, sqlite3.Error, subprocess.SubprocessError) as error:
        return name, 0, hits, str(error)


def run(args, app, program):
    files = discover(app, args.browser)
    if args.coverage and (args.coverage.exists() or args.coverage.is_symlink()):
        raise ValueError(f"Coverage destination already exists: {args.coverage}")
    instrumentation = source_coverage.prepare(args, app, program.parent)
    counters = None
    if instrumentation:
        tree, counters, _ = instrumentation
        compile_app(tree, program, instrumented=True)
    else:
        compile_app(app, program)
    routes = inventory(app, program)
    totals, failures, results = Counter(), [], []
    with ThreadPoolExecutor(max_workers=args.jobs) as pool:
        for name, count, hits, error in pool.map(lambda f: execute(app, program, routes, f, counters), files):
            if error is not None:
                failures.append(f"{name} {error}")
            else:
                print(f"PASS  {name}  ({count})")
            totals.update(hits)
            results.append({"file": name, "passed": error is None, "matches": sum(hits.values())})

    covered, total = len(totals), len(routes)
    percent = 100 * covered / total
    print(f"Route coverage: {covered}/{total} ({percent:.2f}%)")
    if args.coverage:
        report = {"files": results, "covered": covered, "total": total, "percent": round(percent, 6),
                  "routes": [{"method": verb, "path": path, "hits": totals[key]}
                             for key, (verb, path) in routes.items()]}
        with args.coverage.open("x", encoding="utf-8") as output:
            json.dump(report, output, ensure_ascii=False, indent=2)
            output.write("\n")
    if args.min_coverage is not None and 100 * covered < args.min_coverage * total:
        failures.append(f"Route coverage {covered}/{total} is below {args.min_coverage}%")
    if instrumentation:
        source_coverage.report(args, instrumentation, failures)
    if failures:
        raise ValueError("\n".join(failures))
