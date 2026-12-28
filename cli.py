"""Vela Web • application tools for the Vela launcher."""

import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile

import auth_rotate
import dbtools
import deployment
import development
import release
import services
from build import compile_app
import snapshots
from migrations import migrate

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
ROUTE_METHODS = ("GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS")
PACKAGED = HERE.name == "runtime" and (HERE.parent / "release.json").is_file()


def arguments():
    parser = argparse.ArgumentParser(prog="vela web", description=__doc__,
        epilog=None if PACKAGED else "Select a starter with vela web --framework new APP or vela web --portable new APP.")
    commands = parser.add_subparsers(dest="command", required=True)
    snapshots.register(commands)
    auth_rotate.add_commands(commands)
    if not PACKAGED:
        import frontend
        import api_tools
        import suite
        api_tools.add_commands(commands)
        suite.add_commands(commands)
        import generate
        new = commands.add_parser("new", aliases=["scaffold"], help="create a notes app in a new directory")
        new.add_argument("app", type=Path)
        new.add_argument("--frontend", choices=frontend.CLIENTS)
        new.add_argument("--teams", action="store_true", help="add team management and an invoice ledger")
        new.add_argument("--typed", action="store_true", help="add checked dependency injection")
        generate.add_commands(commands)
        upgrade = commands.add_parser("upgrade", help="preview changes to a locked framework scaffold")
        upgrade.add_argument("app", type=Path)
        upgrade.add_argument("--apply", action="store_true")
        for task in ("verify", "restore", "update"):
            command = commands.add_parser("package:" + task, help=task + " locked provider files")
            command.add_argument("app", type=Path)
            if task in ("restore", "update"):
                command.add_argument("directory", type=Path)
            if task == "update":
                command.add_argument("--apply", action="store_true", help="apply the reviewed package changes")
    import switch
    switch.add_commands(commands)
    deployment.add_commands(commands)
    dbtools.add_commands(commands, packaged=PACKAGED)
    development.add_commands(commands, packaged=PACKAGED)
    release.add_commands(commands, packaged=PACKAGED)
    services.add_commands(commands)
    routes = commands.add_parser("routes", aliases=["route:list"], help="list routes declared by the compiled application")
    routes.set_defaults(command="routes")
    routes.add_argument("app", nargs="?", type=Path, default=Path.cwd())
    routes.add_argument("--json", action="store_true", help="print a JSON array of method and path pairs")
    routes.add_argument("--method", action="append", type=str.upper, choices=ROUTE_METHODS,
                        help="include an HTTP method, repeat for more than one")
    routes.add_argument("--path", default="", help="match a literal substring of the declared path")
    for name, summary in (
        ("db:setup", "create the notebook table on VELA_DATABASE_URL"),
        ("build", "link the app and native host into one executable"),
        ("migrate", "apply pending SQLite migrations"),
        ("openapi", "describe compiled HTTP routes as OpenAPI JSON"),
        ("test", "run tests.json against a disposable SQLite database"),
        ("serve", "compile and serve on 127.0.0.1"),
    ):
        if PACKAGED and name in ("serve", "build", "test"):
            continue
        command = commands.add_parser(name, help=summary)
        command.add_argument("app", nargs="?", type=Path, default=Path.cwd())
        if name == "migrate":
            command.add_argument("--storage", type=Path)
        if name == "openapi":
            command.add_argument("-o", "--output", type=Path)
        if name == "build":
            command.add_argument("-o", "--output", type=Path, required=True)
        if name == "serve":
            command.add_argument("--inspect", action="store_true", help="enable local /__vela inspection")
            command.add_argument("--port", type=int, default=8000, help="use 0 for a free port")
    return parser.parse_args()


def scaffold(app, typed=False, *, quiet=False):
    import updates
    example = HERE / "starter"
    if app.exists() or app.is_symlink():
        raise ValueError(f"Destination already exists: {app}")
    app.mkdir(parents=True)
    for source in [*example.glob("*.vel"), example / "tests.json", example / ".gitignore"]:
        shutil.copyfile(source, app / source.name)
    (app / "migrations").mkdir()
    for source in (example / "migrations").glob("*.sql"):
        shutil.copyfile(source, app / "migrations" / source.name)
    for folder in ("database", "views", "lang", "public", "config"):
        if (example / folder).is_dir():
            shutil.copytree(example / folder, app / folder)
    if typed:
        for source in (HERE / "typed").glob("*.vel"):
            shutil.copyfile(source, app / source.name)
        main = app / "main.vel"
        route = """
    r = router.get(r, "/api/feed")
    if r.matched { return pipeline.inject(request, feed.resolve, feed.index) }
"""
        code = main.read_text().replace(
            "    r = router.start(request)\n", "    r = router.start(request)\n" + route, 1)
        code = code.replace("""    response = middleware.before(request)
    if response.status == 0 { response = dispatch(request) }
    if request.method != "--routes" { web.send(middleware.after(response)) }""",
                            "    pipeline.serve(request, middleware.before, dispatch, middleware.after)")
        main.write_text("import feed\nimport pipeline\n" + code)
    (app / updates.LOCK).write_bytes(updates.encode(updates.snapshot(app, typed)))
    if not quiet:
        print(f"Created {app}")


def list_routes(args, app, program):
    command = [program, "--routes"]
    if not (args.json or args.method or args.path):
        subprocess.run(command, cwd=app, check=True)
        return
    rows = []
    for line in subprocess.check_output(command, cwd=app, text=True).splitlines():
        method, _, path = line.partition("\t")
        if method not in ROUTE_METHODS or not path.startswith("/") or "\t" in path:
            raise ValueError(f"Invalid route listing: {line}")
        if (not args.method or method in args.method) and args.path in path:
            rows.append({"method": method, "path": path})
    if args.json:
        print(json.dumps(rows, ensure_ascii=False))
    else:
        for row in rows:
            print(row["method"], row["path"], sep="\t")


def main():
    args = arguments()
    if snapshots.dispatch(args):
        return
    if args.command in ("new", "scaffold"):
        scaffold(args.app.absolute(), args.typed)
        if args.teams:
            import teams
            teams.install(args.app.absolute())
        if args.frontend:
            import frontend
            frontend.install(args.app.absolute(), args.frontend)
        return
    if args.command in ("deploy:switch", "deploy:rollback"):
        import switch
        switch.run(args)
        return
    if args.command == "package:new":
        development.new_provider(args.directory.absolute(), args.service, args.lifetime)
        return
    if args.command == "key:generate":
        release.generate_key(args.path)
        return
    app = args.app.resolve()
    if PACKAGED and app != HERE.parent:
        raise ValueError("Use the release launcher from its own application directory")
    storage = getattr(args, "storage", None)
    database = (storage.absolute() if storage else app / "storage") / "app.sqlite3"
    bundle = (app / "release.json").is_file() and (app / "server").is_file()
    service = getattr(args, "service", False)
    bundled = bundle and (args.command in ("service:plan", "auth:rewrap", "call", "migrate", "start", "db:migrate", "db:status",
                                          "db:rollback", "db:seed", "db:setup", "routes", "openapi") or service)
    if args.command in ("start", "service:plan") or bundled:
        os.environ["VELA_ENV"] = "production"
        release.verify(app)
        if args.command == "service:plan":
            deployment.plan(args, app)
            return
        if args.command == "start":
            release.start(args, app, database)
            return
    if (not bundled and not (app / "main.vel").is_file()) or not (app / "migrations").is_dir():
        raise ValueError(f"Expected main.vel and migrations/ in {app}")
    if args.command == "auth:rewrap":
        auth_rotate.run(args, app, database, bundled)
        return
    if args.command == "package:update":
        import provider_update
        provider_update.run(app, args.directory.absolute(), args.apply)
        return
    if args.command in ("package:verify", "package:restore", "upgrade"):
        import updates
        if args.command == "upgrade":
            updates.upgrade(app, scaffold, args.apply)
        elif args.command == "package:restore":
            updates.restore(app, args.directory.absolute())
        else:
            print(f"Verified {len(updates.verify(app))} files")
        return
    if args.command in ("package:add", "package:discover", "package:list"):
        import providers
        if args.command == "package:list":
            for key, value in providers.read(app).items():
                print(key, value["version"])
        else:
            providers.install(app, args.directory.absolute(), args.command == "package:discover")
        return
    if bundled and args.command == "openapi":
        import openapi
        openapi.write(app, app / "server", args.output)
        return
    if bundled and args.command == "routes":
        list_routes(args, app, app / "server")
        return
    if bundled and args.command == "db:setup":
        subprocess.run([app / "server", "--setup-db"], cwd=app, check=True)
        return
    if getattr(args, "dbtool", False):
        dbtools.run(args, app, database, bundled)
        return
    if getattr(args, "generator", False):
        import generate
        generate.run(args, app)
        return
    if args.command == "release":
        release.build(app, args.output)
        return
    if args.command == "migrate":
        applied = migrate(app, database)
        services.prepare(database)
        print("\n".join(f"Applied {name}" for name in applied) or "No pending migrations")
        return
    if args.command == "build":
        compile_app(app, args.output)
        print(f"Built {args.output}")
        return
    if service:
        migrate(app, database, check=True)
        if bundle or args.command != "queue:work":
            services.run(args, app, database, app / "server" if bundle else None)
            return
    if args.command == "call":
        migrate(app, database, check=True)
        if bundled:
            development.call(args, app, app / "server", database)
            return
    if args.command in ("serve", "dev"):
        if args.inspect:
            os.environ["VELA_WEB_INSPECT"] = "1"
            os.environ.setdefault("VELA_LOG_LEVEL", "info")
        if not 0 <= args.port <= 65535:
            raise ValueError("Port must be between 0 and 65535")
        migrate(app, database, check=True)
    if args.command == "dev":
        development.watch(app, database, args.port)
        return
    scratch = ROOT / ".build"
    scratch.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="web-", dir=scratch) as work:
        program = Path(work) / "handler"
        compile_app(app, program)
        if args.command == "call":
            development.call(args, app, program, database)
        elif args.command == "db:setup":
            subprocess.run([program, "--setup-db"], cwd=app, check=True)
            print("External notes table ready")
        elif args.command == "queue:work":
            services.run(args, app, database, program)
        elif args.command == "suite":
            import suite
            suite.run(args, app, program)
        elif args.command in ("api:docs", "api:client"):
            import api_tools
            api_tools.run(args, app, program)
        elif args.command == "openapi":
            import openapi
            openapi.write(app, program, args.output)
        elif args.command == "routes":
            list_routes(args, app, program)
        elif args.command == "test":
            import checks
            checks.run(app, program, Path(work) / "test.sqlite3")
        else:
            # Replace the CLI process so signals go straight to the native host.
            key = sha256(program.read_bytes()).hexdigest()
            host = scratch / "web-objects" / f"server-{key}"
            program.replace(host)
    if args.command == "serve":
        os.chdir(app)
        os.execv(host, [host, "--serve", str(args.port), database])


def portable_mode():
    if PACKAGED:
        return False
    if sys.argv[1:2] == ["--framework"]:
        del sys.argv[1]
        return False
    if sys.argv[1:2] == ["--portable"]:
        del sys.argv[1]
        return True
    if "--concurrent" in sys.argv[2:] or sys.argv[1:2] == ["deploy:plan"]:
        return True
    command = sys.argv[1] if len(sys.argv) > 1 else ""
    if sys.platform == "linux" and command in ("new", "scaffold"):
        import linux_build
        if not any(arg in sys.argv[2:] for arg in ("--teams", "--typed", "--frontend")):
            return not linux_build.available()
    if command not in ("build", "serve", "test", "migrate", "routes", "api:docs", "api:client", "openapi"):
        return False
    if command in ("serve", "test") and "--native" in sys.argv[2:]:
        return True
    if command == "build" and "--target" in sys.argv[2:]:
        return True
    # Find the project even when options precede it. Consume option values
    # here, leaving validation and help to the selected CLI.
    probe = argparse.ArgumentParser(add_help=False, allow_abbrev=False, exit_on_error=False)
    probe.add_argument("--handler-timeout-ms", "-o", "--output", "--workers", "--port", "--sysroot", "--storage")
    if command == "routes":
        probe.add_argument("--method", "--path")
    probe.add_argument("app", nargs="?", type=Path, default=Path.cwd())
    try:
        options, _ = probe.parse_known_args(sys.argv[2:])
    except argparse.ArgumentError:
        return False
    app = options.app
    return app.resolve() == HERE / "example" or (app / ".vela-portable").is_file()


if __name__ == "__main__":
    try:
        if portable_mode():
            from portable import main
        main()
    except KeyboardInterrupt:
        if any(command in snapshots.COMMANDS for command in sys.argv[1:3]):
            sys.exit(130)
    except subprocess.CalledProcessError as error:
        sys.exit(error.returncode)
    except (OSError, ValueError, sqlite3.Error) as error:
        sys.exit(f"vela web: {error}")
