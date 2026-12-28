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
    build = commands.add_parser("build", help="cross-build the persistent Linux ARM64 worker")
    build.add_argument("app", nargs="?", type=Path, default=Path.cwd())
    build.add_argument("--target", choices=["aarch64-linux-gnu"], required=True)
    build.add_argument("--sysroot", type=Path, required=True, help="Linux headers and libraries")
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
            command.add_argument("--native", action="store_true", help="use the persistent native server")
            command.add_argument("--workers", type=int, help=f"native processes, 1..{pool.MAX_WORKERS} (default 1)")
        if name == "serve":
            command.add_argument("--port", type=int, default=8000, help="use 0 for a free port")
    args = parser.parse_args()
    if getattr(args, "workers", None) is not None:
        if not args.native or not 1 <= args.workers <= pool.MAX_WORKERS:
            parser.error(f"--workers requires --native and a count in 1..{pool.MAX_WORKERS}")
    else:
        args.workers = 1
    return args


def scaffold(app):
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
    print(f"Created {app}")


def main():
    args = arguments()
    if args.command in ("new", "scaffold"):
        scaffold(args.app.absolute())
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
            worker.build_linux(app, Path(work), args.sysroot, args.o)
            return
        program = Path(work) / "handler"
        if getattr(args, "native", False):
            worker.build(app, program)
            if args.command == "test":
                checks.run(app, program, Path(work) / "test.sqlite3", native=True, workers=args.workers)
            else:
                worker.serve(app, program, args.port, database, workers=args.workers)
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
