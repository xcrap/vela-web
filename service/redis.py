"""Small bounded RESP2 transport for the CLI. Matches native/services_redis.m."""

from contextlib import ExitStack
import os
from pathlib import Path
import re
import socket
import ssl


def read_reply(stream):
    line = stream.readline(4096)
    if not line.endswith(b"\r\n"):
        raise ValueError("Invalid Redis reply")
    marker, value = line[:1], line[1:-2]
    if marker == b"-":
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


def raw(*args):
    env = os.environ
    host = env.get("VELA_REDIS_HOST") or "127.0.0.1"
    port = env.get("VELA_REDIS_PORT", "")
    user, password = env.get("VELA_REDIS_USER"), env.get("VELA_REDIS_PASSWORD")
    ca = env.get("VELA_REDIS_CA")
    mode = env.get("VELA_REDIS_TLS")
    if (not re.fullmatch(r"[a-zA-Z0-9.-]{1,253}", host) or not re.fullmatch(r"[0-9]{1,5}", port)
            or not 1 <= int(port) <= 65535 or mode not in (None, "", "0", "1")):
        raise ValueError("Invalid Redis host, port or TLS setting")
    restricted = host != "127.0.0.1" or env.get("VELA_ENV") == "production"
    if (restricted or user) and not password:
        raise ValueError("Redis authentication required")
    secure = restricted or password or ca or mode == "1"
    if secure and mode == "0":
        raise ValueError("Redis TLS required")
    with ExitStack() as stack:
        sock = stack.enter_context(socket.create_connection((host, int(port)), timeout=5))
        if secure:
            context = ssl.create_default_context(cafile=ca or None)
            context.minimum_version = ssl.TLSVersion.TLSv1_2
            sock = stack.enter_context(context.wrap_socket(sock, server_hostname=host))
        stream = stack.enter_context(sock.makefile("rb"))

        def exchange(parts):
            wire = bytearray(b"*%d\r\n" % len(parts))
            for part in parts:
                data = str(part).encode()
                wire.extend(b"$%d\r\n" % len(data) + data + b"\r\n")
            sock.sendall(wire)
            return read_reply(stream)

        if password and exchange(["AUTH", user, password] if user else ["AUTH", password]) != "OK":
            raise ValueError("Redis authentication failed")
        return exchange(args)


def install():
    root = Path(__file__).parent
    library = "\n".join((root / (name + ".lua")).read_text()
                        for name in ("queue", "workflow", "dispatch"))
    if raw("FUNCTION", "LOAD", "REPLACE", library) != "vela_queue_v1":
        raise ValueError("Unexpected Redis function version")


def namespace():
    namespace = os.getenv("VELA_REDIS_NAMESPACE", "")
    queue = os.getenv("VELA_QUEUE") or "default"
    for value in (namespace, queue):
        if not re.fullmatch(r"[a-zA-Z0-9._-]{1,64}", value):
            raise ValueError("Set VELA_REDIS_NAMESPACE and optional VELA_QUEUE to simple names")
    return "vela:{" + namespace + ":" + queue + "}:"


def call(operation, *args):
    prefix = namespace()
    keys = [prefix + k for k in ("state", "ready", "reserved", "failed", "schedule", "runs", "history", "flags")]
    return raw("FCALL", "vela_queue_v1", len(keys), *keys, operation, *args)
