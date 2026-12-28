"""Initialize durable state and replace this process with the isolated server."""
import argparse
import json
import os
from pathlib import Path
import sqlite3
import sys

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
from migrations import migrate


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", type=Path, default=Path("/var/lib/vela-web"))
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--migrate-only", action="store_true")
    modes.add_argument("--check", action="store_true")
    args = parser.parse_args()
    settings = json.loads((ROOT / "plan.json").read_text(encoding="utf-8"))
    os.umask(0o077)
    database = args.state.resolve() / "app.sqlite3"
    for name in migrate(ROOT, database, check=args.check):
        print(f"Applied {name}", flush=True)
    if args.check or args.migrate_only:
        print("Database is up to date")
        return
    os.chdir(ROOT)
    program = ROOT / "server"
    os.execv(program, [str(program), str(settings["port"]), str(database),
                       str(settings["workers"]), str(settings["handler_timeout_ms"])])


if __name__ == "__main__":
    try:
        main()
    except (OSError, sqlite3.Error, ValueError) as error:
        sys.exit(f"vela-web: {error}")
