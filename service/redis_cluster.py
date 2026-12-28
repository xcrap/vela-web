"""Redis Cluster routing rules. Discovery never expands the trusted node list."""

from binascii import crc_hqx
import re
from threading import local


# Each thread remembers its last queue shard. ASK redirects are never cached.
last = local()


def slot(key):
    data = key.encode()
    start = data.find(b"{")
    end = data.find(b"}", start + 1)
    if start >= 0 and end > start + 1:
        data = data[start + 1:end]
    return crc_hqx(data, 0) % 16384


def endpoint(value):
    match = re.fullmatch(r"([a-zA-Z0-9.-]{1,253}):([0-9]{1,5})", value)
    if not match or not 1 <= int(match[2]) <= 65535:
        raise ValueError("Invalid Redis host or port")
    return match[1], int(match[2])


def nodes(host, port, peers):
    seed = endpoint(host + ":" + port)
    if not peers:
        return (seed,)
    if len(peers) > 8320 or peers.count(",") >= 32:
        raise ValueError("Too many Redis Cluster nodes")
    allowed = tuple(dict.fromkeys([seed, *map(endpoint, peers.split(","))]))
    if not 2 <= len(allowed) <= 32:
        raise ValueError("Use 2 to 32 Redis Cluster nodes")
    return allowed


class Redirect(ValueError):
    def __init__(self, value):
        super().__init__("Redis Cluster redirect rejected")
        self.reply = value

    def target(self, expected, source, allowed):
        match = re.fullmatch(rb"(MOVED|ASK) ([0-9]{1,5}) ([a-zA-Z0-9.-]{0,253}:[0-9]{1,5})", self.reply)
        if not match or int(match[2]) != expected:
            raise ValueError("Invalid Redis Cluster redirect")
        address = match[3].decode("ascii")
        node = endpoint(source[0] + address if address.startswith(":") else address)
        if node not in allowed:
            raise ValueError("Unapproved Redis Cluster redirect")
        return node, match[1] == b"ASK"


def primaries(reply, allowed):
    """Check all primaries and the full slot map before changing any library."""
    found = {}
    seen = bytearray(16384)
    if len(reply) > 524288 or reply.count("\n") > 256:
        raise ValueError("Oversized Redis Cluster topology")
    rows = reply.splitlines()
    if not 1 <= len(rows) <= 256:
        raise ValueError("Invalid Redis Cluster topology")
    for row in rows:
        parts = row.split()
        if len(parts) < 8 or not re.fullmatch("[0-9a-f]{40}", parts[0]):
            raise ValueError("Invalid Redis Cluster node")
        flags = set(parts[2].split(","))
        if "slave" in flags and "master" not in flags:
            continue
        if "master" not in flags or parts[7] != "connected" or flags & {"fail", "fail?", "handshake", "noaddr"}:
            raise ValueError("Expected connected Redis Cluster primaries")
        address, *aliases = parts[1].split(",")
        node = endpoint(address.split("@", 1)[0])
        if node not in allowed and aliases:
            node = (aliases[0], node[1])
        if node not in allowed or node in found or parts[0] in found.values():
            raise ValueError("Unapproved or duplicate Redis Cluster primary")
        found[node] = parts[0]
        for group in parts[8:]:
            limits = re.fullmatch(r"([0-9]{1,5})(?:-([0-9]{1,5}))?", group)
            if not limits:
                raise ValueError("Install only with a stable Redis Cluster slot map")
            start, end = int(limits[1]), int(limits[2] or limits[1])
            if not 0 <= start <= end < len(seen) or any(seen[start:end + 1]):
                raise ValueError("Invalid Redis Cluster slot range")
            seen[start:end + 1] = b"\x01" * (end - start + 1)
    if not all(seen):
        raise ValueError("Incomplete Redis Cluster slot map")
    return found
