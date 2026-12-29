"""Development tools for source reload and provider packages."""

from contextlib import ExitStack
from hashlib import sha256
import json
from pathlib import Path
import re
import signal
import subprocess
import sys
import tempfile
import time

from build import SCRATCH, compile_app
from transport import local_server


def add_commands(commands, *, packaged=False):
    if not packaged:
        watch = commands.add_parser("dev", help="recompile .vel changes and serve the latest successful build")
        watch.add_argument("app", type=Path, nargs="?", default=Path.cwd())
        watch.add_argument("--inspect", action="store_true", help="enable local /__vela inspection")
        watch.add_argument("--port", type=int, default=8000)
        package = commands.add_parser("package:new", help="create a local Vela provider")
        package.add_argument("directory", type=Path)
        package.add_argument("--service", metavar="TYPE", help="generate a typed service record and factory")
        package.add_argument("--lifetime", choices=("scoped", "singleton", "transient"))
    call = commands.add_parser("call", help="invoke a command registered in commands.vel")
    tick = commands.add_parser("tick:work", help="repeat a Vela command in isolated, non-overlapping processes")
    for parser in (call, tick):
        parser.add_argument("app", type=Path, nargs="?", default=Path.cwd())
        parser.add_argument("name")
        parser.add_argument("--input", type=Path)
        parser.add_argument("--storage", type=Path)
    tick.add_argument("--interval-ms", type=int, required=True)
    tick.add_argument("--jitter-ms", type=int, default=0)
    tick.add_argument("--timeout-ms", type=int, default=30000)
    tick.add_argument("--max-runs", type=int)
    tick.add_argument("--immediate", action="store_true")
    tick.add_argument("--on-shutdown", action="store_true")


def call(args, app, program, database):
    payload = args.input.read_bytes() if args.input else b"{}"
    if len(payload) > 16384 or b"\0" in payload:
        raise ValueError("Command input must be NUL-free UTF-8 of at most 16 KiB")
    payload.decode()
    command = [program, "--command", args.name, database]
    if args.command == "tick:work":
        from service import ticks
        ticks.work(args, command, payload, app)
    else:
        subprocess.run(command, input=payload, cwd=app, check=True)


def signature(app):
    return [(p.name, sha256(p.read_bytes()).digest()) for p in sorted(app.glob("*.vel"))]


def watch(app, database, port):
    def stop(signum, frame):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, stop)
    SCRATCH.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="reload-", dir=SCRATCH) as tmp, ExitStack() as live:
        previous = None
        slot = 0
        while True:
            changed = signature(app)
            if changed != previous:
                previous = changed
                binary = Path(tmp) / f"server-{slot}"
                try:
                    compile_app(app, binary)
                except subprocess.CalledProcessError:
                    print("Build failed. Watching for the next edit.", file=sys.stderr, flush=True)
                else:
                    # An existing process must never spawn a worker from a different build.
                    live.close()
                    address, port = live.enter_context(local_server(app, binary, database, port))
                    print(f"Serving http://{address}:{port}/", flush=True)
                    slot = 1 - slot
            time.sleep(0.35)


def provider_name(name):
    if not re.fullmatch(r"[a-z][a-z_0-9]{0,47}", name):
        raise ValueError("Use a lowercase provider name with letters, digits and underscores")
    return name


def new_provider(directory, service=None, lifetime=None):
    name = provider_name(directory.name)
    manifest = {"provider": name, "version": "1.0.0", "requires": {}}
    if service is not None:
        import provider_services
        spec = {"type": service, "lifetime": lifetime or "scoped"}
        code = provider_services.scaffold(name, provider_services.service(spec, {}))
        manifest["service"] = spec
    elif lifetime is not None:
        raise ValueError("Use --lifetime with --service TYPE")
    else:
        code = f'''import context

fn register() -> Result {{
    return context.bind("{name}", context.configValue("{name.upper()}", "ready"))
}}
'''
    directory.mkdir(parents=True)
    (directory / "vela-web.json").write_text(json.dumps(manifest) + "\n")
    (directory / f"{name}.vel").write_text(code)
    print(f"Created {directory}")
