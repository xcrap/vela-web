"""One disposable Vela program per provider, with only local test settings."""

import argparse
from contextlib import contextmanager, redirect_stdout
import io
import json
import os
from pathlib import Path
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
from unittest.mock import patch

HERE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HERE))

from build import SCRATCH, compile_app
import services
from test_services_production import certificates


def require(condition, detail):
    if not condition:
        raise RuntimeError(detail)


def tool(variable, executable=True):
    path = Path(os.environ.get(variable, ""))
    require(path.is_absolute() and path.is_file() and (not executable or os.access(path, os.X_OK)),
            f"Set {variable} to an absolute path. See the provider guide under integrations/.")
    return path


def port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def ports():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1], port()


def wait(probe, message, process=None):
    until = time.monotonic() + 30
    while time.monotonic() < until:
        if process and process.poll() is not None:
            raise RuntimeError(f"{message} (process exited with {process.returncode})")
        try:
            if probe():
                return
        except (OSError, EOFError):
            pass
        time.sleep(0.05)
    raise RuntimeError(message)


@contextmanager
def server(home, command, **settings):
    env = {"HOME": str(home), "TMPDIR": str(home), **settings}
    with (home / (Path(command[0]).name + ".log")).open("wb") as log, subprocess.Popen(
            command, cwd=home, env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=log) as process:
        try:
            yield process
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()


@contextmanager
def workspace(name, *modules):
    SCRATCH.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=SCRATCH, prefix=f"live-{name}-") as tmp:
        home = Path(tmp)
        for module in modules:
            shutil.copyfile(HERE / "starter" / (module + ".vel"), home / (module + ".vel"))
        shutil.copyfile(HERE / "integrations" / name / "main.vel", home / "main.vel")
        compile_app(home, home / "compiled")
        env = {"HOME": str(home), "TMPDIR": str(home), "PATH": os.environ["PATH"], "VELA_ENV": "production"}
        with patch.dict(os.environ, env, clear=True):
            tls = certificates(home)
            yield home, tls


def vela(home, *args, rejected=False, **settings):
    result = subprocess.run([home / "compiled", *args], cwd=home, capture_output=True, timeout=60,
                            env={**os.environ, **settings}, encoding="utf-8")
    require(result.returncode == (1 if rejected else 0), f"Vela {args[0]} returned {result.returncode}")
    return result.stdout.strip()


def command(home, action, *options):
    parser = argparse.ArgumentParser()
    services.add_commands(parser.add_subparsers(dest="command"))
    args = parser.parse_args([action, str(home), *options])
    with redirect_stdout(io.StringIO()) as output:
        services.run(args, home, home / "app.sqlite3", home / "compiled")
    return output.getvalue()


def report(provider, backend, checks):
    print(json.dumps(dict(provider=provider, backend=backend, status="passed", checks=checks)))


def main(provider, backend, run):
    def stop(signum, frame):
        raise SystemExit(128 + signum)

    previous = signal.signal(signal.SIGTERM, stop)
    try:
        run()
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError, sqlite3.Error) as error:
        # A subprocess command may include private, temporary request data.
        detail = type(error).__name__ if isinstance(error, subprocess.SubprocessError) else str(error)
        print(json.dumps(dict(provider=provider, backend=backend, status="failed", error=detail)))
        raise SystemExit(1) from None
    finally:
        signal.signal(signal.SIGTERM, previous)
