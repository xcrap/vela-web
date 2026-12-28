"""Presence and cross-supervisor broadcast through a disposable TLS Redis."""

from contextlib import contextmanager, ExitStack
from http.cookies import SimpleCookie
import json
import os
from pathlib import Path
import socket
import tempfile
import unittest
from unittest.mock import patch

from build import HERE, SCRATCH, compile_app
from checks import request
from migrations import migrate
from services import prepare
from test_services_production import certificates, secure_redis
from transport import local_server


@contextmanager
def subscribed(address, path, jar):
    cookie = "; ".join(k + "=" + x.value for k, x in jar.items())
    with socket.create_connection(address, timeout=6) as conn, conn.makefile("rb") as stream:
        conn.sendall((f"GET {path} HTTP/1.1\r\nHost: 127.0.0.1:{address[1]}\r\nCookie: {cookie}\r\n"
                      "Upgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Version: 13\r\n"
                      "Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n\r\n").encode())
        line = stream.readline()
        if b" 101 " not in line:
            raise ValueError(f"Upgrade failed {line}")
        while stream.readline() not in (b"", b"\r\n"):
            pass

        def receive():
            head = stream.read(2)
            if not head or head[0] != 129:
                raise ValueError("Missing WebSocket text message")
            size = int.from_bytes(stream.read(2), "big") if head[1] == 126 else head[1]
            return json.loads(stream.read(size))

        def send(event, data):
            body = json.dumps({"event": event, "data": data}).encode()
            size = bytes([128 | len(body)]) if len(body) < 126 else b"\xfe" + len(body).to_bytes(2, "big")
            mask = b"abcd"
            conn.sendall(b"\x81" + size + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(body)))

        receive.send = send
        yield receive


class Broker(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        SCRATCH.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(prefix="broker-", dir=SCRATCH)
        cls.addClassCleanup(tmp.cleanup)
        cls.root = Path(tmp.name)
        cls.app = HERE / "starter"
        cls.exe = cls.root / "server"
        compile_app(cls.app, cls.exe)

    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.db = self.root / self._testMethodName
        migrate(self.app, self.db)
        prepare(self.db)
        env = {k: v for k, v in os.environ.items() if not k.startswith("VELA_") or k == "VELA_TEST_REDIS_SERVER"}
        self.stack.enter_context(patch.dict(os.environ, env, clear=True))

    def host(self):
        return self.stack.enter_context(local_server(self.app, self.exe, self.db))

    def join(self, host, user):
        cookies = SimpleCookie()
        _, body = request(host, cookies, "GET", "/auth/csrf")
        response, _ = request(host, cookies, "POST", "/auth/register",
                              {"email": f"member{user}@example.test", "password": "Synthetic test password",
                               "_token": json.loads(body)["csrf"]})
        self.assertEqual(response.status, 201)
        return cookies

    def test_local_members_and_authorization(self):
        host = self.host()
        self.assertEqual(request(host, SimpleCookie(), "GET", "/ws/team")[0].status, 401)
        one = self.join(host, 1)
        with subscribed(host, "/ws/team?id=forged", one) as first:
            self.assertEqual(first(), {"event": "presence", "members": ["1"]})
            with subscribed(host, "/ws/team", one) as duplicate:
                self.assertEqual(duplicate()["members"], ["1"])
                self.assertEqual(first()["members"], ["1"])

    @unittest.skipUnless(os.getenv("VELA_TEST_REDIS_SERVER"), "set VELA_TEST_REDIS_SERVER")
    def test_two_servers(self):
        certificates(self.root)
        port = self.stack.enter_context(secure_redis(self.root))
        os.environ.update(VELA_REDIS_PORT=port, VELA_REDIS_HOST="localhost",
                          VELA_REDIS_PASSWORD="only-this-test", VELA_REDIS_TLS="1",
                          VELA_REDIS_USER="default", VELA_REDIS_CA=str(self.root / "ca.pem"),
                          VELA_REDIS_NAMESPACE="fixture", VELA_BROADCAST_DRIVER="redis")
        left, right = self.host(), self.host()
        with subscribed(right, "/ws/notes", {}) as notes:
            response, _ = request(left, SimpleCookie(), "POST", "/api/notes", {"title": "Signal"})
            self.assertEqual(response.status, 201)
            self.assertEqual(notes(), {"event": "created"})
        with subscribed(left, "/ws/team", self.join(left, 1)) as first:
            self.assertEqual(first()["members"], ["1"])
            with subscribed(right, "/ws/team", self.join(right, 2)) as second:
                self.assertEqual(second()["members"], ["1", "2"])
                self.assertEqual(first()["members"], ["1", "2"])
            self.assertEqual(first()["members"], ["1"])

    def test_channels_subscriptions_and_signatures(self):
        os.environ.update(VELA_PUSHER_KEY="test-channel", VELA_PUSHER_SECRET="synthetic-secret-" * 3)
        host = self.host()
        path = "/app/test-channel?protocol=7&client=js"
        self.assertEqual(request(host, SimpleCookie(), "GET", "/app/bad?protocol=7")[0].status, 404)

        def subscribe(client, user, jar):
            _, text = request(host, jar, "GET", "/auth/csrf")
            payload = {"_token": json.loads(text)["csrf"], "socket_id": user, "channel_name": "presence-team"}
            reply, text = request(host, jar, "POST", "/broadcasting/auth", payload)
            self.assertEqual(reply.status, 200)
            signed = {"channel": "presence-team", **json.loads(text)}
            client.send("pusher:subscribe", signed)
            ack = client()
            self.assertEqual(ack["event"], "pusher_internal:subscription_succeeded")
            return signed, json.loads(ack["data"])["presence"]["ids"]

        with subscribed(host, path, {}) as first:
            opened = first()
            self.assertEqual(opened["event"], "pusher:connection_established")
            user = json.loads(opened["data"])["socket_id"]
            first.send("pusher:ping", {})
            self.assertEqual(first()["event"], "pusher:pong")
            first.send("pusher:subscribe", {"channel": "private-team"})
            self.assertEqual(first()["event"], "pusher:error")
            first.send("pusher:subscribe", {"channel": "notes"})
            self.assertEqual(first()["channel"], "notes")
            self.assertEqual(request(host, SimpleCookie(), "POST", "/api/notes", {"title": "Signal"})[0].status, 201)
            self.assertEqual(first()["event"], "note.created")
            first.send("pusher:unsubscribe", {"channel": "notes"})
            signed, members = subscribe(first, user, self.join(host, 1))
            self.assertEqual(members, ["1"])
            with subscribed(host, path, {}) as second:
                user = json.loads(second()["data"])["socket_id"]
                second.send("pusher:subscribe", signed)
                self.assertEqual(second()["event"], "pusher:error")
                _, members = subscribe(second, user, self.join(host, 2))
                self.assertEqual(members, ["1", "2"])
                self.assertEqual(first()["event"], "pusher_internal:member_added")
            self.assertEqual(first()["event"], "pusher_internal:member_removed")
