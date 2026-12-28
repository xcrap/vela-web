"""Health-checked cutover between two already running private web listeners."""

import fcntl
import json
import os
from pathlib import Path
import socket
import stat
import tempfile
from http.client import HTTPException, HTTPResponse
from urllib.parse import urlsplit

from deployment import proxy


def add_commands(commands):
    for name in ("switch", "rollback"):
        command = commands.add_parser("deploy:" + name, help="change the active release socket after health checks")
        command.add_argument("--origin", required=True, help="HTTPS origin as in web start")
        command.add_argument("--active", type=Path, required=True, help="stable private socket link for the proxy")
        if name == "switch":
            command.add_argument("--target", type=Path, required=True, help="running release socket")


def probe(path, origin):
    host = urlsplit(origin).netloc
    for route, status in (("/up", "ok"), ("/ready", "ready")):
        try:
            with socket.socket(socket.AF_UNIX) as sock:
                sock.settimeout(3)
                sock.connect(str(path))
                sock.sendall((f"GET {route} HTTP/1.1\r\nHost: {host}\r\nX-Forwarded-Proto: https\r\n"
                              "X-Forwarded-For: 127.0.0.1\r\nConnection: close\r\n\r\n").encode("ascii"))
                with HTTPResponse(sock) as response:
                    response.begin()
                    data = json.loads(response.read(4097))
                    if response.status != 200 or not isinstance(data, dict) or data.get("status") != status:
                        raise ValueError(f"{route} returned an unhealthy response")
        except (HTTPException, OSError, ValueError) as error:
            raise ValueError(f"{route} failed for {path}: {error}") from error


def private(path, kind):
    info = path.lstat()
    if not kind(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError(f"Expected a private path owned by this user: {path}")


def previous(path):
    if path.is_symlink():
        target = Path(os.readlink(path))
        if target.is_absolute():
            return target
    elif not path.exists():
        return None
    raise ValueError(f"Expected an absolute release link or missing path: {path}")


def link(path, value):
    if value is None:
        path.unlink(missing_ok=True)
        return
    with tempfile.TemporaryDirectory(dir=path.parent) as tmp:
        pending = Path(tmp) / "pending"
        pending.symlink_to(value)
        pending.replace(path)


def run(args):
    active = args.active
    proxy(args.origin, active)
    private(active.parent, stat.S_ISDIR)
    history = active.with_name(active.name + ".previous")
    # Serialize readers of the old/new pair across concurrent CLI invocations.
    fd = os.open(active.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        current, prior = previous(active), previous(history)
        target = args.target if args.command == "deploy:switch" else prior
        if not target:
            raise ValueError("No previous release socket")
        proxy(args.origin, target)
        private(target.parent, stat.S_ISDIR)
        private(target, stat.S_ISSOCK)
        probe(target, args.origin)
        if current == target:
            print(f"Already active: {target}")
            return
        link(history, current)
        try:
            link(active, target)
            probe(active, args.origin)
        except BaseException:
            link(active, current)
            link(history, prior)
            raise
        print(f"Active {target}")
        if current:
            print(f"Keep {current} running until connections drain and the rollback window ends.")
    finally:
        os.close(fd)
