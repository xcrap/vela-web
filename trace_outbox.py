"""Forward the durable local OTLP trace outbox written by the server.

Layout under VELA_TRACES_OUTBOX: ``pending/``, ``leased/``, ``failed/`` and
the server's ``tmp/`` staging area. Each batch is ``ID.ATTEMPTS.STAMP.json``,
where STAMP is the due time in pending and the lease expiry in leased, both
in Unix milliseconds. Every state change is one rename, so concurrent
forwarders claim a batch at most once per lease. Delivery is at least once.
"""

import http.client
import json
import os
from pathlib import Path
import re
import time
import urllib.error
from urllib.parse import urlsplit
import urllib.request

NAME = re.compile(r"([0-9]{1,20}-[0-9a-f]{32})\.([0-9]{1,4})\.([0-9]{1,16})\.json")
ENDPOINTS = (re.compile(r"https://[a-zA-Z0-9.-]+(:[0-9]{1,5})?/[a-zA-Z0-9._/-]+"),
             re.compile(r"http://127[.]0[.]0[.]1:[0-9]{1,5}/[a-zA-Z0-9._/-]+"))
TOKEN = re.compile(r"[A-Za-z0-9!#$%&'*+.^_`|~-]{1,64}")
MAX_BYTES = 1 << 20
MAX_REPLY = 64 * 1024
STALE_MS = 3_600_000
COMMANDS = ("traces:forward", "traces:status", "traces:replay")


def clock():
    return int(time.time() * 1000)


class Outbox:
    def __init__(self, root):
        self.root = Path(root)
        if not self.root.is_absolute() or ".." in self.root.parts or len(str(self.root)) > 900:
            raise ValueError("Expected an absolute trace outbox path without '..' of at most 900 characters")
        for path in (self.root, *(self.root / name for name in ("pending", "leased", "failed", "tmp"))):
            if path.is_symlink():
                raise ValueError("Trace outbox directories must not be symbolic links")
            path.mkdir(mode=0o700, exist_ok=True)
            if path.stat().st_uid != os.geteuid():
                raise ValueError("Trace outbox must belong to the current user")

    def path(self, part, ident, tries, stamp):
        return self.root / part / f"{ident}.{tries}.{stamp}.json"

    def entries(self, part):
        found = []
        for path in (self.root / part).iterdir():
            match = NAME.fullmatch(path.name)
            if match and not path.is_symlink() and path.is_file():
                found.append((match[1], int(match[2]), int(match[3]), path))
        return sorted(found, key=lambda entry: (int(entry[0].split("-")[0]), entry[0]))

    @staticmethod
    def move(source, target):
        try:
            os.rename(source, target)
            return True
        except FileNotFoundError:
            return False  # Another forwarder settled or reclaimed it.

    def clean(self, now):
        staging = self.root / "tmp"
        if staging.is_symlink() or not staging.is_dir():
            return
        for path in staging.iterdir():
            if not NAME.fullmatch(path.name) or path.is_symlink():
                continue
            try:
                if path.is_file() and now - path.stat().st_mtime * 1000 > STALE_MS:
                    path.unlink()
            except FileNotFoundError:
                pass


def endpoint(url):
    if not url or not any(pattern.fullmatch(url) for pattern in ENDPOINTS):
        raise ValueError("Expected an https:// trace endpoint or http://127.0.0.1:PORT/PATH")
    if urlsplit(url).port == 0:  # Reading .port also rejects ports above 65535.
        raise ValueError("Expected a trace endpoint port from 1 to 65535")
    return url


def headers(text):
    # OTLP exporter convention: name=value pairs separated by commas.
    # Values are credentials, so errors never quote them.
    found = {}
    for item in filter(str.strip, (text or "").split(",")):
        name, equals, value = item.partition("=")
        name, value = name.strip(), value.strip()
        if (not equals or not TOKEN.fullmatch(name) or not value or not value.isascii() or not value.isprintable()
                or name.lower() in {"host", "content-length", "transfer-encoding", "content-type", "accept-encoding"}):
            raise ValueError("Invalid VELA_TRACES_HEADERS entry")
        found[name.lower()] = value
    return found


class Refuse(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def accepted(data):
    """Keep ambiguous replies and OTLP partial rejections for manual review."""
    if not data:
        return True
    if len(data) > MAX_REPLY:
        return False
    try:
        response = json.loads(data)
    except (ValueError, RecursionError):
        return False
    if not isinstance(response, dict):
        return False
    partial = response.get("partialSuccess", {})
    if not isinstance(partial, dict):
        return False
    rejected = partial.get("rejectedSpans", 0)
    return rejected == "0" or (type(rejected) is int and rejected == 0)


def sender(url, extra):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), Refuse)

    def send(data, timeout):
        message = urllib.request.Request(url, data=data, method="POST",
                                         headers={**extra, "Content-Type": "application/json"})
        try:
            with opener.open(message, timeout=timeout) as reply:
                data = reply.read(MAX_REPLY + 1)
                if reply.length or not accepted(data):
                    return None
                return reply.status
        except urllib.error.HTTPError as error:
            error.close()
            return error.code
    return send


def valid(data):
    try:
        batch = json.loads(data)
    except (ValueError, RecursionError):
        return False
    return isinstance(batch, dict) and isinstance(batch.get("resourceSpans"), list)


def deliver(path, send, timeout_ms):
    try:
        with open(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "rb") as file:
            data = file.read(MAX_BYTES + 1)
    except OSError:
        return "retry"
    if len(data) > MAX_BYTES or not valid(data):
        return "failed"
    try:
        status = send(data, timeout_ms / 1000)
    except (OSError, http.client.HTTPException):
        return "retry"  # Includes timeouts, refused connections and resets.
    if status is None:
        return "failed"
    if 200 <= status < 300:
        return "sent"
    return "retry" if status in (408, 429, 502, 503, 504) else "failed"


def settle(box, path, ident, tries, outcome, now, attempts, backoff_ms, max_backoff_ms):
    if outcome == "sent":
        try:
            path.unlink()
        except FileNotFoundError:
            return None  # Another forwarder reclaimed the expired lease.
        return "sent"
    if outcome == "failed" or tries >= attempts:
        return "failed" if box.move(path, box.path("failed", ident, tries, 0)) else None
    delay = min(backoff_ms << min(max(tries - 1, 0), 40), max_backoff_ms)
    return "retried" if box.move(path, box.path("pending", ident, tries, now + delay)) else None


def forward(box, send, *, now=clock, limit=100, attempts=8, timeout_ms=5000, backoff_ms=1000, max_backoff_ms=300_000):
    """Deliver at most ``limit`` due batches, oldest first, and return counts."""
    summary = {"sent": 0, "retried": 0, "failed": 0, "reclaimed": 0}
    lease_ms = 2 * timeout_ms + 1000
    options = (attempts, backoff_ms, max_backoff_ms)
    box.clean(now())
    for ident, tries, expiry, path in box.entries("leased"):
        if expiry <= now():
            # The holder exited during delivery. Its claim counts as an attempt.
            outcome = settle(box, path, ident, tries, "retry", now(), *options)
            if outcome:
                summary["reclaimed"] += 1
                if outcome == "failed":
                    summary["failed"] += 1
    due = [entry for entry in box.entries("pending") if entry[2] <= now()][:limit]
    for ident, tries, _, path in due:
        tries += 1
        leased = box.path("leased", ident, tries, now() + lease_ms)
        if not box.move(path, leased):
            continue
        outcome = settle(box, leased, ident, tries, deliver(leased, send, timeout_ms), now(), *options)
        if outcome:
            summary[outcome] += 1
    return summary


def replay(box, *, now=None, limit=None):
    stamp = clock() if now is None else now
    return sum(box.move(path, box.path("pending", ident, 0, stamp))
               for ident, _, _, path in box.entries("failed")[:limit])


def status(box, *, now=None):
    stamp = clock() if now is None else now
    pending = box.entries("pending")
    return {"pending": len(pending), "due": sum(entry[2] <= stamp for entry in pending),
            "leased": len(box.entries("leased")), "failed": len(box.entries("failed"))}


def bounded(low, high):
    def parse(text):
        value = int(text)
        if not low <= value <= high:
            raise ValueError(f"Expected a value from {low} to {high}")
        return value
    parse.__name__ = "integer"
    return parse


def register(commands):
    location = dict(nargs="?", type=Path, default=os.environ.get("VELA_TRACES_OUTBOX") or None,
                    help="outbox directory, default VELA_TRACES_OUTBOX")
    forward_parser = commands.add_parser("traces:forward", help="deliver a bounded batch from the local trace outbox")
    forward_parser.add_argument("outbox", **location)
    forward_parser.add_argument("--endpoint", default=os.environ.get("VELA_TRACES_ENDPOINT"),
                                help="OTLP/HTTP JSON endpoint, default VELA_TRACES_ENDPOINT")
    forward_parser.add_argument("--limit", type=bounded(1, 10000), default=100, help="batches per run")
    forward_parser.add_argument("--max-attempts", type=bounded(1, 1000), default=8)
    forward_parser.add_argument("--timeout-ms", type=bounded(100, 120_000), default=5000)
    forward_parser.add_argument("--backoff-ms", type=bounded(1, 3_600_000), default=1000)
    forward_parser.add_argument("--max-backoff-ms", type=bounded(1, 86_400_000), default=300_000)
    commands.add_parser("traces:status", help="count pending, leased and failed trace batches").add_argument(
        "outbox", **location)
    replay_parser = commands.add_parser("traces:replay", help="return failed trace batches to the outbox")
    replay_parser.add_argument("outbox", **location)
    replay_parser.add_argument("--limit", type=bounded(1, 1_000_000))


def dispatch(args):
    if args.command not in COMMANDS:
        return False
    if args.outbox is None:
        raise ValueError("Pass OUTBOX or set VELA_TRACES_OUTBOX")
    box = Outbox(args.outbox)
    if args.command == "traces:status":
        result = status(box)
    elif args.command == "traces:replay":
        result = {"replayed": replay(box, limit=args.limit)}
    else:
        send = sender(endpoint(args.endpoint), headers(os.environ.get("VELA_TRACES_HEADERS")))
        result = forward(box, send, limit=args.limit, attempts=args.max_attempts, timeout_ms=args.timeout_ms,
                         backoff_ms=args.backoff_ms, max_backoff_ms=args.max_backoff_ms)
    print(json.dumps({"event": args.command.replace(":", "."), **result}, sort_keys=True))
    return True
