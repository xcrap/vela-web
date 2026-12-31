"""Build and validate self-contained application releases for a private HTTPS proxy."""

import base64
import hashlib
import json
import os
from pathlib import Path
import secrets
import shutil
import stat
import tempfile

from build import HERE, compile_app
from migrations import migrate


def add_commands(commands, *, packaged=False):
    if not packaged:
        build = commands.add_parser("release", help="bundle a compiled app, templates, assets and migrations")
        build.add_argument("app", type=Path, nargs="?", default=Path.cwd())
        build.add_argument("-o", "--output", type=Path, required=True)
    key = commands.add_parser("key:generate", help="write a new private application key file")
    key.add_argument("path", type=Path)
    start = commands.add_parser("start", help="run a compiled release behind a trusted HTTPS proxy")
    start.add_argument("app", type=Path, nargs="?", default=Path.cwd())
    start.add_argument("--socket", type=Path, required=True)
    start.add_argument("--origin", help="https://host[:port]", required=True)
    start.add_argument("--key-file", type=Path)
    start.add_argument("--previous-key-file", type=Path, action="append", default=[])
    start.add_argument("--storage", type=Path)


def generate_key(path):
    encoded = base64.b64encode(secrets.token_bytes(32))
    with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb") as file:
        file.write(encoded + b"\n")
    print(f"Created private application key at {path}")


def load_key(path):
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as file:
        info = os.fstat(file.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError("Use a private key file owned by the current user (0600)")
        encoded = file.read(64).strip()
    if len(base64.b64decode(encoded, validate=True)) != 32:
        raise ValueError("Expected 32 base64-encoded random bytes")
    return encoded.decode("ascii")


CONTENT = ("migrations", "views", "public", "lang", "config", "database", "ssr")


def management(stage):
    runtime = stage / "runtime"
    runtime.mkdir()
    for module in ("auth_rotate", "build", "cli", "dbtools", "dbschema", "deployment", "development", "migrations", "openapi", "release",
                   "services", "snapshots", "switch", "trace_outbox", "transport", "web_compiler"):
        shutil.copyfile(HERE / (module + ".py"), runtime / (module + ".py"))
    (runtime / "service").mkdir()
    for pattern in ("*.py", "*.lua"):
        for module in (HERE / "service").glob(pattern):
            shutil.copyfile(module, runtime / "service" / module.name)
    launcher = stage / "web"
    launcher.write_text('#!/bin/sh\nset -eu\ncd -P -- "$(dirname -- "$0")"\n'
                        'exec /usr/bin/python3 -BsE runtime/cli.py "$@"\n')
    launcher.chmod(0o755)


def fingerprints(app):
    files = [app / "server", app / "web"]
    if any(p.is_symlink() or not p.is_file() for p in files):
        raise ValueError("Expected a regular release executable and launcher")
    for folder in (*CONTENT, "runtime"):
        root = app / folder
        if root.is_symlink():
            raise ValueError("Release content must not contain links")
        for path in root.rglob("*"):
            if path.is_symlink():
                raise ValueError("Release content must not contain links")
            if not path.is_dir():
                if not path.is_file():
                    raise ValueError("Release content must contain regular files")
                files.append(path)
    return {str(p.relative_to(app)): hashlib.sha256(p.read_bytes()).hexdigest() for p in files}


def build(app, output):
    if output.exists() or output.is_symlink():
        raise ValueError(f"Destination already exists: {output}")
    with tempfile.TemporaryDirectory(dir=output.parent) as tmp:
        stage = Path(tmp) / "bundle"
        stage.mkdir()
        compile_app(app, stage / "server")
        management(stage)
        for folder in CONTENT:
            source = app / folder
            if not source.exists():
                continue
            if source.is_symlink() or any(p.is_symlink() or not (p.is_dir() or p.is_file()) for p in source.rglob("*")):
                raise ValueError(f"Refusing a linked release input in {folder}")
            if folder == "config":
                # Never bundle environment files or arbitrary local credentials.
                (stage / folder).mkdir()
                for filename in ("processes.json", "openapi.json", "cors.json"):
                    commands = source / filename
                    if commands.is_file():
                        shutil.copyfile(commands, stage / folder / commands.name)
            else:
                shutil.copytree(source, stage / folder)
        manifest = json.dumps(fingerprints(stage), sort_keys=True, indent=2)
        (stage / "release.json").write_text(manifest + "\n")
        stage.rename(output)
    print(f"Built release {output}")


def verify(app):
    if not (app / "release.json").is_file() or (app / "server").is_symlink():
        raise ValueError("Expected a compiled release directory")
    actual = fingerprints(app)
    if json.loads((app / "release.json").read_text()) != actual:
        raise ValueError("Release content changed. Build a fresh release.")


def start(args, app, database):
    if args.key_file:
        os.environ["VELA_APP_KEY"] = load_key(args.key_file)
    if args.previous_key_file:
        os.environ["VELA_APP_PREVIOUS_KEYS"] = ",".join(load_key(p) for p in args.previous_key_file)
    migrate(app, database, check=True)
    path = args.socket.absolute()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    binary = app / "server"
    os.chdir(app)
    os.execv(binary, [binary, "--production", path, database, args.origin])
