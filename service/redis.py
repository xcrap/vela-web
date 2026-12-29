"""Small bounded RESP2 transport for the CLI. Matches native/services_redis.m."""

from contextlib import ExitStack
import io
import os
from pathlib import Path
import re
import socket
import ssl
import time

from . import calendar_jobs, redis_cluster as cluster


def read_reply(stream, *, routing=False):
    line = stream.readline(4096)
    if not line.endswith(b"\r\n"):
        raise ValueError("Invalid Redis reply")
    marker, value = line[:1], line[1:-2]
    if marker == b"-":
        if routing and value.startswith((b"MOVED ", b"ASK ")):
            raise cluster.Redirect(value)
        if value.startswith(b"VX "):
            raise ValueError(value[3:].decode())
        if b"Function not found" in value:
            raise ValueError("Missing Vela queue functions. Run queue:install first.")
        raise ValueError("Redis rejected a command. Check ACLs, credentials and persistence.")
    if marker in (b"+", b":"):
        return value.decode()
    if marker == b"$" and value.isdigit() and 0 <= int(value) <= 4194304:
        size = int(value)
        data = stream.read(size)
        if len(data) == size and stream.read(2) == b"\r\n":
            return data.decode()
    raise ValueError("Invalid or oversized Redis reply")


def remaining(deadline):
    left = deadline - time.monotonic()
    if left <= 0:
        raise TimeoutError("Redis command timed out")
    return left


class Reader(io.RawIOBase):
    """Enforce one deadline even when a bulk reply arrives a few bytes at a time."""

    def __init__(self, sock, deadline):
        self.sock, self.deadline = sock, deadline

    def readable(self):
        return True

    def readinto(self, data):
        self.sock.settimeout(remaining(self.deadline))
        return self.sock.recv_into(data)


def connect(candidates, deadline):
    # Try another seed only if the TCP connection was never established.
    for index, node in enumerate(candidates):
        budget = remaining(deadline)
        try:
            timeout = min(3, budget) if index + 1 < len(candidates) else budget
            return node, socket.create_connection(node, timeout=timeout)
        except OSError:
            if index + 1 == len(candidates):
                raise


def send(sock, stream, deadline, parts, *, routing=False):
    wire = bytearray(b"*%d\r\n" % len(parts))
    for part in parts:
        data = str(part).encode()
        wire.extend(b"$%d\r\n" % len(data) + data + b"\r\n")
    sock.settimeout(remaining(deadline))
    sock.sendall(wire)
    return read_reply(stream, routing=routing)


class Client:
    def __init__(self):
        env = os.environ
        self.nodes = cluster.nodes(env.get("VELA_REDIS_HOST") or "127.0.0.1",
                                   env.get("VELA_REDIS_PORT", ""), env.get("VELA_REDIS_CLUSTER", ""))
        self.user, self.password = env.get("VELA_REDIS_USER"), env.get("VELA_REDIS_PASSWORD")
        ca = env.get("VELA_REDIS_CA")
        mode = env.get("VELA_REDIS_TLS")
        if mode not in (None, "", "0", "1"):
            raise ValueError("Invalid Redis TLS setting")
        restricted = len(self.nodes) > 1 or self.nodes[0][0] != "127.0.0.1" or env.get("VELA_ENV") == "production"
        if (restricted or self.user) and not self.password:
            raise ValueError("Redis authentication required")
        self.context = None
        if restricted or self.password or ca or mode == "1":
            if mode == "0":
                raise ValueError("Redis TLS required")
            self.context = ssl.create_default_context(cafile=ca or None)
            self.context.minimum_version = ssl.TLSVersion.TLSv1_2

    def execute(self, args, *, key=None, target=None):
        deadline = time.monotonic() + 5
        if target is not None and (target not in self.nodes or key is not None):
            raise ValueError("Invalid Redis Cluster installation target")
        slot = cluster.slot(key) if key and len(self.nodes) > 1 else None
        node = target or self.nodes[0]
        if slot is not None and getattr(cluster.last, "route", None) == (self.nodes, slot):
            node = cluster.last.node
        candidates = [node] if target else [node, *(n for n in self.nodes if n != node)]
        asking = False
        for _ in range(5):
            with ExitStack() as stack:
                node, sock = connect(candidates, deadline)
                stack.enter_context(sock)
                if self.context:
                    sock.settimeout(remaining(deadline))
                    sock = stack.enter_context(self.context.wrap_socket(sock, server_hostname=node[0]))
                stream = stack.enter_context(io.BufferedReader(Reader(sock, deadline)))
                if self.password:
                    auth = ["AUTH", self.user, self.password] if self.user else ["AUTH", self.password]
                    if send(sock, stream, deadline, auth) != "OK":
                        raise ValueError("Redis authentication failed")
                if asking and send(sock, stream, deadline, ["ASKING"]) != "OK":
                    raise ValueError("Redis Cluster rejected ASKING")
                try:
                    result = send(sock, stream, deadline, args, routing=slot is not None)
                except cluster.Redirect as redirect:
                    node, asking = redirect.target(slot, node, self.nodes)
                    candidates = [node]
                    continue
                if slot is not None and not asking:
                    cluster.last.route = (self.nodes, slot)
                    cluster.last.node = node
                return result
        raise ValueError("Too many Redis Cluster redirects")


def raw(*args, key=None):
    return Client().execute(args, key=key)


def install():
    root = Path(__file__).parent
    library = "\n".join((root / (name + ".lua")).read_text()
                        for name in ("queue", "calendar", "cache", "batches", "workflow", "dispatch"))
    client = Client()
    targets = client.nodes
    if len(targets) > 1:
        targets = cluster.primaries(client.execute(["CLUSTER", "NODES"]), client.nodes)
        for node, identity in targets.items():
            if client.execute(["CLUSTER", "MYID"], target=node) != identity:
                raise ValueError("Unexpected Redis Cluster primary identity")
    for node in targets:
        if client.execute(["FUNCTION", "LOAD", "REPLACE", library], target=node) != "vela_queue_v1":
            raise ValueError("Unexpected Redis function version")


def namespace():
    namespace = os.getenv("VELA_REDIS_NAMESPACE", "")
    queue = os.getenv("VELA_QUEUE") or "default"
    for value in (namespace, queue):
        if not re.fullmatch(r"[a-zA-Z0-9._-]{1,64}", value):
            raise ValueError("Set VELA_REDIS_NAMESPACE and optional VELA_QUEUE to simple names")
    return "vela:{" + namespace + ":" + queue + "}:"


def call(operation, *args):
    if operation == "schedule:run" and not args:
        return calendar_jobs.tick_remote(call)
    prefix = namespace()
    keys = [prefix + k for k in ("state", "ready", "reserved", "failed", "schedule", "runs", "history", "flags")]
    return raw("FCALL", "vela_queue_v1", len(keys), *keys, operation, *args, key=keys[0])
