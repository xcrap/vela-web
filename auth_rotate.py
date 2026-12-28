"""Rewrap the framework's stored authenticator secrets with the current app key."""

import json
import os
from pathlib import Path
import subprocess
import tempfile

from build import SCRATCH, compile_app
from release import load_key


def add_commands(commands):
    parser = commands.add_parser("auth:rewrap", help="check or migrate stored authenticator seeds to the current key")
    parser.add_argument("app", type=Path, nargs="?", default=Path.cwd())
    parser.add_argument("--storage", type=Path)
    parser.add_argument("--key-file", type=Path)
    parser.add_argument("--previous-key-file", type=Path, action="append", default=[])
    parser.add_argument("--apply", action="store_true", help="commit changes after validating every seed")


def run(args, app, database, bundled):
    env = os.environ.copy()
    if args.key_file:
        env["VELA_APP_KEY"] = load_key(args.key_file)
    if args.previous_key_file:
        env["VELA_APP_PREVIOUS_KEYS"] = ",".join(load_key(path) for path in args.previous_key_file)
    if "VELA_AUTH_DATABASE_URL" not in env and (not database.is_file() or database.is_symlink()):
        raise ValueError(f"Expected an existing SQLite database at {database}")
    mode = "--apply" if args.apply else "--plan"

    def invoke(program):
        result = subprocess.run([program, "--auth-rewrap", database, mode], env=env, cwd=app,
                                text=True, stdout=subprocess.PIPE)
        if result.returncode:
            raise ValueError("Authenticator key migration failed. Check the store and key files.")
        report = json.loads(result.stdout)
        if not isinstance(report, dict) or report.get("mode") != mode[2:]:
            raise ValueError("Expected a web server with authenticator key migration support")
        print(json.dumps(report, sort_keys=True))

    if bundled:
        invoke(app / "server")
    else:
        SCRATCH.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="auth-rewrap-", dir=SCRATCH) as scratch:
            program = Path(scratch) / "server"
            compile_app(app, program)
            invoke(program)
