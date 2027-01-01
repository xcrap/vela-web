"""Vela Web • local application tools for the Vela launcher."""

import argparse
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile

import portable_checks as checks
import portable_plan
import pool
import worker
import snapshots
from web_compiler import compiler_environment, linux_sysroot
from migrations import migrate
from portable_transport import local_server

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]


def arguments():
    parser = argparse.ArgumentParser(prog="vela web", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    snapshots.register(commands)
    portable_plan.add_command(commands)
    import api_tools
    api_tools.add_commands(commands)
    schema = commands.add_parser("openapi", help="describe the compiled route list")
    schema.add_argument("app", type=Path, nargs="?", default=Path.cwd())
    schema.add_argument("-o", "--output", type=Path)
    new = commands.add_parser("new", aliases=["scaffold"], help="create a notes app in a new directory")
    new.add_argument("app", type=Path)
    new.add_argument("--concurrent", action="store_true", help="use http.run for this app")
    build = commands.add_parser("build", help="build a persistent server")
    build.add_argument("app", nargs="?", type=Path, default=Path.cwd())
    build.add_argument("--concurrent", action="store_true", help="use http.run")
    build.add_argument("--target", choices=["aarch64-linux-gnu"])
    build.add_argument("--sysroot", type=Path, help="Linux headers and libraries")
    build.add_argument("-o", type=Path, required=True, metavar="EXE")
    for name, summary in (
        ("migrate", "apply pending SQLite migrations"),
        ("routes", "list routes declared by the compiled application"),
        ("test", "run tests.json against a disposable SQLite database"),
        ("serve", "compile and serve on 127.0.0.1"),
    ):
        command = commands.add_parser(name, help=summary)
        command.add_argument("app", nargs="?", type=Path, default=Path.cwd())
        if name in ("test", "serve"):
            mode = command.add_mutually_exclusive_group()
            mode.add_argument("--native", action="store_true", help="use supervised native processes")
            mode.add_argument("--concurrent", action="store_true", help="use http.run with isolated handlers")
            command.add_argument("--workers", type=int, help="1..16 processes or 1..32 concurrent handlers")
        if name == "serve":
            command.add_argument("--port", type=int, default=8000, help="use 0 for a free port")
            command.add_argument("--handler-timeout-ms", type=int,
                                 help="native/concurrent handler deadline in milliseconds (default 5000)")
    args = parser.parse_args()
    if args.command == "deploy:plan" or (args.command == "build" and args.target):
        if args.sysroot is None:
            args.sysroot = linux_sysroot()
    if args.command == "build":
        if args.sysroot and not args.target:
            parser.error("--sysroot requires --target aarch64-linux-gnu")
    if args.command in ("serve", "test", "build"):
        if not getattr(args, "native", False) and (args.app / ".vela-concurrent").is_file():
            args.concurrent = True
    if args.command == "build" and sys.platform != "linux":
        if not args.sysroot and (args.target or not args.concurrent):
            parser.error("cross-building needs --target aarch64-linux-gnu and --sysroot DIR")
    if args.command in ("serve", "test"):
        if args.workers is None:
            args.workers = 4 if args.concurrent else 1
        elif args.concurrent:
            if not 1 <= args.workers <= 32:
                parser.error("--concurrent requires 1..32 workers")
        elif not args.native or not 1 <= args.workers <= pool.MAX_WORKERS:
            parser.error(f"--workers requires --native and a count in 1..{pool.MAX_WORKERS} or --concurrent")
    if args.command == "serve":
        if args.handler_timeout_ms is None:
            args.handler_timeout_ms = 5000
        elif not (args.native or args.concurrent):
            parser.error("--handler-timeout-ms requires --native or --concurrent")
        elif not 1 <= args.handler_timeout_ms <= 300000:
            parser.error("--handler-timeout-ms requires 1..300000 milliseconds")
    return args


def scaffold(app, concurrent=False):
    example = HERE / "example"
    if app.exists() or app.is_symlink():
        raise ValueError(f"Destination already exists: {app}")
    app.mkdir(parents=True)
    for source in [*example.glob("*.vel"), example / "tests.json", example / ".gitignore"]:
        shutil.copyfile(source, app / source.name)
    (app / "migrations").mkdir()
    for source in (example / "migrations").glob("*.sql"):
        shutil.copyfile(source, app / "migrations" / source.name)
    starter = HERE / "starter"
    for module in ("template", "fields", "validate", "i18n"):
        shutil.copyfile(starter / f"{module}.vel", app / f"{module}.vel")
    (app / "lang").mkdir()
    for catalog in (starter / "lang").glob("*.json"):
        shutil.copyfile(catalog, app / "lang" / catalog.name)
    (app / "views").mkdir()
    shutil.copyfile(HERE / "concurrent/summary.html", app / "views/summary.html")
    shutil.copyfile(HERE / "concurrent/summary.vel", app / "summary.vel")
    # Keep the matched notebook fixture unchanged. Only new projects get
    # the additional route and template resources.
    entry = app / "main.vel"
    route = '''    r = router.get(r, "/summary/{locale}")
    if r.matched { return summary.show(request, router.param(r, "locale")) }

'''
    fallback = "    return router.unmatched(r)"
    entry.write_text("import summary\n" + entry.read_text().replace(fallback, route + fallback))
    (app / ".vela-portable").touch()
    if concurrent:
        shutil.copyfile(HERE / "concurrent/parallel.vel", app / "parallel.vel")
        (app / ".vela-concurrent").touch()
    print(f"Created {app}")


def main():
    args = arguments()
    if snapshots.dispatch(args):
        return
    if args.command in ("new", "scaffold"):
        scaffold(args.app.absolute(), args.concurrent)
        return
    app = args.app.resolve()
    if not (app / "main.vel").is_file() or not (app / "migrations").is_dir():
        raise ValueError(f"Expected main.vel and migrations/ in {app}")
    database = app / "storage" / "app.sqlite3"
    if args.command == "migrate":
        applied = migrate(app, database)
        print("\n".join(f"Applied {name}" for name in applied) or "No pending migrations")
        return
    if args.command == "serve":
        if not 0 <= args.port <= 65535:
            raise ValueError("Port must be between 0 and 65535")
        migrate(app, database, check=True)
    scratch = ROOT / ".build"
    scratch.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="web-", dir=scratch) as work:
        if args.command == "deploy:plan":
            portable_plan.build(args, app, Path(work))
            return
        if args.command == "build":
            worker.build_linked(app, Path(work), args.sysroot, args.o, concurrent=args.concurrent)
            return
        program = Path(work) / "handler"
        if getattr(args, "native", False) or getattr(args, "concurrent", False):
            worker.build(app, program, concurrent=args.concurrent)
            if args.command == "test":
                checks.run(app, program, Path(work) / "test.sqlite3", native=True,
                           workers=args.workers, concurrent=args.concurrent)
            else:
                worker.serve(app, program, args.port, database, workers=args.workers,
                             concurrent=args.concurrent, handler_timeout_ms=args.handler_timeout_ms)
            return
        subprocess.run([ROOT / "vela", "build", os.path.relpath(app / "main.vel"), "-o", program],
                       env=compiler_environment(), stdout=subprocess.DEVNULL, check=True)
        if args.command in ("api:docs", "api:client"):
            import api_tools
            api_tools.run(args, app, program, portable=True)
        elif args.command == "openapi":
            import openapi
            openapi.write(app, program, args.output, portable=True)
        elif args.command == "routes":
            subprocess.run([program, "--routes"], cwd=app, check=True)
        elif args.command == "test":
            checks.run(app, program, Path(work) / "test.sqlite3")
        else:
            with local_server(app, program, database, args.port) as server:
                print(f"Serving http://127.0.0.1:{server.server_port}/", flush=True)
                server.serve_forever()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
    except subprocess.CalledProcessError as error:
        sys.exit(error.returncode)
    except (OSError, ValueError, sqlite3.Error) as error:
        sys.exit(f"vela web: {error}")
