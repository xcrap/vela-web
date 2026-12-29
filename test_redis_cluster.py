"""Private Redis Cluster with three TLS primaries and explicit bus ports."""

from contextlib import contextmanager, ExitStack
import os
from pathlib import Path
import socket
import subprocess
import sys
import time
import unittest
from unittest.mock import patch

from service import redis, redis_cluster
from test_services import Relay


def on(port, *args):
    with patch.dict(os.environ, VELA_REDIS_CLUSTER="", VELA_REDIS_PORT=port):
        return redis.raw(*args)


def stop(server):
    if server.poll() is None:
        server.terminate()
        try:
            server.wait(timeout=5)
        except subprocess.TimeoutExpired:
            server.kill()
            server.wait()


@contextmanager
def cluster(root):
    binary = Path(os.environ["VELA_TEST_REDIS_SERVER"]).absolute()
    with ExitStack() as ports, ExitStack() as servers:
        def reserve():
            sock = ports.enter_context(socket.socket())
            sock.bind(("127.0.0.1", 0))
            return sock, str(sock.getsockname()[1])

        nodes = [(reserve(), reserve()) for _ in range(3)]
        clients = [client[1] for client, _ in nodes]
        for (client, port), (bus, busport) in nodes:
            home = root / port
            home.mkdir()
            log = home / "cluster.log"
            command = [binary, "--bind", "127.0.0.1", "--port", "0", "--tls-port", port,
                       "--tls-cert-file", root / "server.pem", "--tls-key-file", root / "server.key",
                       "--tls-ca-cert-file", root / "ca.pem", "--tls-auth-clients", "optional",
                       "--requirepass", "only-this-test", "--masterauth", "only-this-test",
                       "--cluster-enabled", "yes", "--cluster-port", busport, "--tls-cluster", "yes",
                       "--cluster-announce-ip", "127.0.0.1", "--cluster-node-timeout", "3000",
                       "--save", "", "--dir", home, "--logfile", log]
            if sys.platform == "darwin":
                # Apple's libcurl with LibreSSL 3.3.6 fails the TLS 1.3 handshake
                # when Redis requests an optional client certificate.
                command.extend(["--tls-protocols", "TLSv1.2"])
            client.close()
            bus.close()
            server = subprocess.Popen(command, cwd=home, env={"HOME": str(home), "TMPDIR": str(home)})
            servers.callback(stop, server)
            for _ in range(500):
                if server.poll() is not None:
                    raise RuntimeError(log.read_text() if log.exists() else "Cluster startup failed")
                if log.exists() and "Ready to accept connections" in log.read_text():
                    break
                time.sleep(0.01)
            else:
                raise RuntimeError("Cluster node did not become ready")

        for index, port in enumerate(clients):
            on(port, "CLUSTER", "ADDSLOTSRANGE", 16384 * index // 3, 16384 * (index + 1) // 3 - 1)
            if index:
                on(clients[0], "CLUSTER", "MEET", "127.0.0.1", port, nodes[index][1][1])
        for _ in range(200):
            if all("cluster_state:ok" in on(port, "CLUSTER", "INFO") for port in clients):
                break
            time.sleep(0.05)
        else:
            raise RuntimeError("Redis cluster did not converge: " + on(clients[0], "CLUSTER", "NODES"))
        peers = ",".join("127.0.0.1:" + p for p in clients[1:])
        with patch.dict(os.environ, VELA_REDIS_PORT=clients[0], VELA_REDIS_CLUSTER=peers):
            yield clients


class Fault(Relay):
    """Record command names only. Simulate a lost reply after accepting a write."""

    def handle(self):
        for command in range(2):
            line = self.rfile.readline()
            if not line:
                return
            fields = []
            for _ in range(int(line[1:])):
                size = int(self.rfile.readline()[1:])
                fields.append(self.rfile.read(size))
                self.rfile.read(2)
            self.server.commands.append(fields[0])
            if not command:
                self.wfile.write(b"+OK\r\n")
            elif self.server.reply:
                self.wfile.write(self.server.reply)


class Topology(unittest.TestCase):
    def test_streaming_read_has_one_deadline(self):
        reader, writer = socket.socketpair()
        with reader, writer:
            writer.sendall(b"ok")
            stream = redis.Reader(reader, 100)
            with patch.object(redis.time, "monotonic", side_effect=[99, 101]):
                self.assertEqual(stream.read(1), b"o")
                with self.assertRaises(TimeoutError):
                    stream.read(1)

    def test_hash_tags_and_checksum(self):
        slot = redis_cluster.slot
        self.assertEqual(slot("123456789"), 0x31c3)
        self.assertEqual(slot("vela:{demo:default}:ready"), 15166)
        self.assertEqual(slot("x{demo:default}:flags"), 15166)
        self.assertNotEqual(slot("x{}{a}"), slot("a"))
        self.assertNotEqual(slot("x{a"), slot("a"))

    def test_endpoint_and_slot_map_validation(self):
        allowed = redis_cluster.nodes("a", "1", "b:2")
        first = "a"*40 + " a:1@10001 myself,master - 0 0 1 connected 0-8191"
        second = "b"*40 + " b:2@10002 master - 0 0 2 connected 8192-16383"
        replica = "c"*40 + " c:3@10003 slave " + "b"*40 + " 0 0 2 connected"
        valid = "\n".join([first, second, replica])
        self.assertEqual(tuple(redis_cluster.primaries(valid, allowed)), allowed)
        for malformed in (first, valid.replace("8192-", "8191-"), valid.replace("8192-", "8193-"),
                          valid.replace("connected", "disconnected"), valid.replace("b:2", "b:9"),
                          valid.replace("8191", "8191 [1->-pending]"), valid.replace("16383", "16384")):
            with self.assertRaises(ValueError):
                redis_cluster.primaries(malformed, allowed)
        for peers in ("a:1", "b:0", "b:1,", "user@b:2", "b:65536", "b:1,"*32 + "b:2"):
            with self.assertRaises(ValueError):
                redis_cluster.nodes("a", "1", peers)

    def test_redirects_require_the_key_slot_and_an_approved_target(self):
        peers = redis_cluster.nodes("a", "1", "a:2,b:3")
        redirect = redis_cluster.Redirect
        self.assertEqual(redirect(b"ASK 0 :2").target(0, peers[0], peers), (peers[1], True))
        self.assertEqual(redirect(b"MOVED 0 b:3").target(0, peers[0], peers), (peers[2], False))
        for bad in (b"MOVED 1 a:2", b"ASK 0 a:9", b"MOVED 0 c:3", b"ASK 0 a:2 extra", b"ASK 0 :0"):
            with self.assertRaises(ValueError):
                redirect(bad).target(0, peers[0], peers)
