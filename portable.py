"""Vela Web • local application tools for the Vela launcher."""

import argparse
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile

import portable_checks as checks
import pool
import worker
from migrations import migrate
from portable_transport import local_server

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]


def arguments():
    parser = argparse.ArgumentParser(prog="vela web", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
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
            mode.add_argument("--concurrent", action="store_true", help="use http.run in one process")
            command.add_argument("--workers", type=int, help="1..16 processes or 1..32 concurrent handlers")
        if name == "serve":
            command.add_argument("--port", type=int, default=8000, help="use 0 for a free port")
    args = parser.parse_args()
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
    (app / ".vela-portable").touch()
    if concurrent:
        (app / ".vela-concurrent").touch()
    print(f"Created {app}")


def main():
    args = arguments()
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
                worker.serve(app, program, args.port, database,
                             workers=args.workers, concurrent=args.concurrent)
            return
        subprocess.run([ROOT / "vela", "build", app / "main.vel", "-o", program],
                       stdout=subprocess.DEVNULL, check=True)
        if args.command == "routes":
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
