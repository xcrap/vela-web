"""Channels client messages, app boundaries and independently signed HTTP calls."""

from base64 import b64encode
from contextlib import ExitStack, closing
import hashlib
import hmac
from http.client import HTTPConnection
from http.cookies import SimpleCookie
import json
import os
from pathlib import Path
import shutil
import socket
import tempfile
import time
import unittest
from unittest.mock import patch
from urllib.parse import urlencode

from build import HERE, SCRATCH, compile_app
from checks import request
from migrations import migrate
from services import prepare
from test_services_production import certificates, secure_redis
from transport import local_server


PRIMARY = "fixture-secret-one-" * 2
OTHER = "fixture-secret-two-" * 2
VAULT = "private-encrypted-vault"
# Generated offline by libsodium crypto_secretbox_easy for {"ok":true}
# with a synthetic sequential 32-byte key and sequential 24-byte nonce.
BOX = {"nonce": "AAECAwQFBgcICQoLDA0ODxAREhMUFRYX", "ciphertext": "DJPcBbdPhULtQO5/5jaW9iXdVyTl8NZizlny"}


def signature(secret, text):
    return hmac.new(secret.encode(), text.encode(), hashlib.sha256).hexdigest()


class Connection:
    def __init__(self, stack, host, channel, key, secret, user):
        self.socket = stack.enter_context(socket.create_connection(host, timeout=5))
        self.stream = stack.enter_context(self.socket.makefile("rb"))
        self.socket.sendall((f"GET /app/{key}?protocol=7 HTTP/1.1\r\nHost: 127.0.0.1:{host[1]}\r\n"
                             "Upgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Version: 13\r\n"
                             "Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n\r\n").encode())
        if b" 101 " not in self.stream.readline():
            raise ValueError("Expected a WebSocket connection")
        while self.stream.readline() not in (b"", b"\r\n"):
            pass
        self.id = json.loads(self.read()["data"])["socket_id"]
        self.channel = channel
        data = {"channel": channel}
        if channel.startswith(("presence-", "private-")):
            value = self.id + ":" + channel
            if channel.startswith("presence-"):
                data["channel_data"] = json.dumps({"user_id": user})
                value += ":" + data["channel_data"]
            data["auth"] = key + ":" + signature(secret, value)
        self.send(event="pusher:subscribe", data=data)
        self.ack = self.read()

    def read(self):
        head = self.stream.read(2)
        if not head or head[0] != 129:
            raise ValueError("Expected a text message")
        size = int.from_bytes(self.stream.read(2), "big") if head[1] == 126 else head[1]
        return json.loads(self.stream.read(size))

    def send(self, **frame):
        payload = json.dumps(frame).encode()
        size = bytes([128 | len(payload)]) if len(payload) < 126 else b"\xfe" + len(payload).to_bytes(2, "big")
        mask = os.urandom(4)
        self.socket.sendall(b"\x81" + size + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(payload)))

    def next_after_ping(self):
        self.send(event="pusher:ping", data={})
        return self.read()["event"]


class Channels(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        SCRATCH.mkdir(exist_ok=True)
        work = tempfile.TemporaryDirectory(prefix="channels-", dir=SCRATCH)
        cls.addClassCleanup(work.cleanup)
        cls.root = Path(work.name)
        cls.app = cls.root / "app"
        shutil.copytree(HERE / "starter", cls.app)
        main = cls.app / "main.vel"
        routes = """
    if request.path == "/broadcasting/user-auth" { return channels.identify(request, "") }
    if request.path == "/fixture/others" {
        sent = channels.toOthers("notes", "saved", "{}")
        if !sent.ok { return web.error(422, "Invalid socket") }
        return web.data(200, sent.value)
    }
    if request.path == "/fixture/user" {
        sent = channels.sendUser("", "1", "inbox", "[]")
        if !sent.ok { return web.error(422, "Invalid member") }
        return web.data(200, sent.value)
    }
    if request.path == "/fixture/encrypted" {
        sent = channels.send("private-encrypted-vault", "sealed", request.body)
        if !sent.ok { return web.error(422, "Invalid frame") }
        return web.data(200, sent.value)
    }
    if request.path == "/fixture/sign" {
        signed = channels.channelsSignFor("", web.query("socket"), "private-encrypted-vault", "one")
        if !signed.ok { return web.error(422, "Invalid subscription") }
        return web.data(200, signed.value)
    }
    if request.path == "/fixture/raw" {
        sent = web.publish("pusher:primary:private-encrypted-vault", request.body)
        if !sent.ok { return web.error(422, "Invalid frame") }
        return web.data(200, sent.value)
    }
"""
        marker = "    r = router.start(request)"
        main.write_text(main.read_text().replace(marker, routes + marker, 1))
        cls.exe = cls.root / "host"
        compile_app(cls.app, cls.exe)

    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.db = self.root / self._testMethodName
        migrate(self.app, self.db)
        prepare(self.db)
        env = {k: v for k, v in os.environ.items() if not k.startswith("VELA_") or k == "VELA_TEST_REDIS_SERVER"}
        env.update(VELA_PUSHER_KEY="primary", VELA_PUSHER_SECRET=PRIMARY, VELA_PUSHER_APP_ID="42",
                   VELA_PUSHER_CLIENT_EVENTS="1",
                   VELA_PUSHER_APPS=json.dumps({"secondary": {"id": "43", "secret": OTHER}}))
        self.stack.enter_context(patch.dict(os.environ, env, clear=True))

    def host(self):
        return self.stack.enter_context(local_server(self.app, self.exe, self.db))

    def join(self, host, channel, key="primary", secret=PRIMARY, user="one"):
        return Connection(self.stack, host, channel, key, secret, user)

    def call(self, host, path, status=200, *, data=None, key="primary", secret=PRIMARY, app="42",
             substitute=None, **options):
        method = "POST" if data is not None else "GET"
        body = json.dumps(data).encode() if data is not None else None
        target = f"/apps/{app}/{path}"
        params = dict(auth_key=key, auth_version="1.0", auth_timestamp=str(int(time.time())))
        if body:
            params["body_md5"] = hashlib.md5(body).hexdigest()
        params.update(options)
        query = "&".join(f"{k}={params[k]}" for k in sorted(params))
        params["auth_signature"] = signature(secret, f"{method}\n{target}\n{query}")
        with closing(HTTPConnection(*host, timeout=8)) as client:
            client.request(method, target + "?" + urlencode(params), substitute or body,
                           {"Content-Type": "application/json"})
            reply = client.getresponse()
            result = json.loads(reply.read())
            self.assertEqual(reply.status, status, result)
            return result

    def test_signed_publish(self):
        host = self.host()
        first = self.join(host, "notes")
        second = self.join(host, "notes")
        data = dict(channel="notes", name="note.saved", data='{"number":1}', socket_id=first.id)
        self.assertEqual(self.call(host, "events", data=data), {})
        self.assertEqual(second.read(), dict(channel="notes", event="note.saved", data=data["data"]))
        self.assertEqual(first.next_after_ping(), "pusher:pong")

    def test_encrypted_relay_requires_opt_in_and_signed_subscription(self):
        os.environ["VELA_PUSHER_ENCRYPTED_CHANNELS"] = "1"
        host = self.host()
        sender, peer = self.join(host, VAULT), self.join(host, VAULT)
        self.assertEqual(sender.ack["event"], "pusher_internal:subscription_succeeded")
        newcomer = self.join(host, "private-encrypted-")
        for rejected in (self.join(host, VAULT, secret=OTHER), self.join(host, VAULT, "secondary", OTHER), newcomer):
            self.assertEqual(rejected.ack["event"], "pusher:error")
        # An application can authorize a socket without giving a shared key
        # to the relay. The client must remove it from its subscription.
        reply, response = request(host, {}, "GET", "/fixture/sign?socket=" + newcomer.id)
        self.assertEqual(reply.status, 200)
        signed = json.loads(response)
        self.assertEqual(signed, {"auth": "primary:" + signature(PRIMARY, newcomer.id + ":" + VAULT)})
        newcomer.send(event="pusher:subscribe", data=dict(signed, channel=VAULT, shared_secret="fixture"))
        self.assertEqual(newcomer.read()["event"], "pusher:error")
        sender.send(event="client-whisper", channel=VAULT, data=BOX)
        self.assertEqual(sender.read()["event"], "pusher:error")
        data = dict(name="sealed", channel=VAULT, data=json.dumps(BOX), socket_id=sender.id)
        self.call(host, "events", data=data)
        self.assertEqual(peer.read(), dict(channel=VAULT, event="sealed", data=data["data"]))
        self.assertEqual(sender.next_after_ping(), "pusher:pong")
        self.assertEqual(self.call(host, "channels/" + VAULT, info="subscription_count")["subscription_count"], 2)
        self.call(host, "events", 400, key="secondary", secret=OTHER, app="43", data=data)
        reply, _ = request(host, {}, "POST", "/fixture/encrypted", BOX)
        self.assertEqual(reply.status, 200)
        self.assertEqual(json.loads(sender.read()["data"]), BOX)
        self.assertEqual(json.loads(peer.read()["data"]), BOX)
        newcomer.send(event="pusher:subscribe", data=dict(signed, channel=VAULT))
        self.assertEqual(newcomer.read()["event"], "pusher_internal:subscription_succeeded")

    def test_encrypted_app_isolation_and_batch_validation(self):
        os.environ["VELA_PUSHER_ENCRYPTED_CHANNELS"] = "1"
        os.environ["VELA_PUSHER_APPS"] = json.dumps({
            "secondary": {"id": "43", "secret": OTHER, "encrypted_channels": True}})
        host = self.host()
        first, second = self.join(host, VAULT), self.join(host, VAULT, "secondary", OTHER)
        self.assertEqual(second.ack["event"], "pusher_internal:subscription_succeeded")
        sealed = dict(channel=VAULT, name="sealed", data=json.dumps(BOX))
        self.call(host, "events", key="secondary", secret=OTHER, app="43", data=sealed)
        self.assertEqual(second.read()["event"], "sealed")
        self.assertEqual(first.next_after_ping(), "pusher:pong")
        for malformed in ("plain", "{}", "[]", json.dumps(dict(BOX, nonce="AA==")),
                          json.dumps(dict(BOX, ciphertext="AA==")), json.dumps(dict(BOX, nonce="!" * 32)),
                          json.dumps(dict(BOX, nonce=0)), json.dumps(dict(BOX, ciphertext=" " + BOX["ciphertext"])),
                          json.dumps(dict(BOX, shared_secret="fixture")),
                          '{"nonce":"duplicate",' + json.dumps(BOX)[1:]):
            self.call(host, "batch_events", 400, data={"batch": [sealed, dict(sealed, data=malformed)]})
        self.call(host, "events", 400, data=dict(channels=["notes", VAULT], name="sealed", data=sealed["data"]))
        self.call(host, "events", 413, data=dict(sealed, data="." * 10241))
        for path, body in (("encrypted", {"message": "plain"}), ("raw", {"data": sealed["data"]}),
                           ("raw", {"channel": VAULT, "event": "sealed", "data": sealed["data"], "shared_secret": "fixture"}),
                           ("raw", {"channel": "notes", "event": "sealed", "data": sealed["data"]}),
                           ("raw", {"channel": VAULT, "event": "sealed", "data": "{}"})):
            self.assertEqual(request(host, {}, "POST", "/fixture/" + path, body)[0].status, 422)
        self.assertEqual(first.next_after_ping(), "pusher:pong")
        # A structurally valid 10 KiB envelope is the maximum. The broker
        # has no decryption key and cannot establish the authenticity of data.
        maximum = json.dumps(dict(BOX, ciphertext=b64encode(b"a" * 7620).decode())).ljust(10240)
        self.assertEqual(len(maximum), 10240)
        self.call(host, "events", data=dict(sealed, data=maximum))
        self.assertEqual(first.read()["data"], maximum)
        self.assertEqual(second.next_after_ping(), "pusher:pong")

    def test_authentication_and_validation_before_publish(self):
        host = self.host()
        subscriber = self.join(host, "notes")
        valid = dict(name="saved", channel="notes", data="{}")
        for options in (dict(auth_version="2.0"), dict(auth_timestamp="123"), dict(key="secondary"),
                        dict(secret=OTHER), dict(substitute=json.dumps(valid).encode() + b" ")):
            self.call(host, "events", 401, data=valid, **options)
        for changes in (dict(channel=None), dict(name="client-saved"), dict(socket_id="not-a-socket"),
                        dict(channels=["other"]), dict(info="user_count"), dict(data={}),
                        dict(channel="private-encrypted-vault"), dict(name="pusher:ping")):
            self.call(host, "events", 400, data={**valid, **changes})
        self.call(host, "events", 413, data=dict(valid, data="." * 10241))
        self.call(host, "batch_events", 400, data={"batch": [valid, dict(valid, channel="../invalid")]})
        self.call(host, "batch_events", 400, data={"batch": [valid] * 11})
        self.assertEqual(subscriber.next_after_ping(), "pusher:pong")

    def test_multiple_channels_batch_and_inventory(self):
        host = self.host()
        first = self.join(host, "notes")
        second = self.join(host, "private-team")
        self.assertEqual(self.call(host, "channels/unused", info="subscription_count"),
                         {"occupied": False, "subscription_count": 0})
        self.assertEqual(self.call(host, "channels"), {"channels": {"notes": {}, "private-team": {}}})
        multi = dict(name="added", channels=["notes", "private-team"], data="5", info="subscription_count")
        self.assertEqual(self.call(host, "events", data=multi),
                         {"channels": {name: {"subscription_count": 1} for name in multi["channels"]}})
        self.assertEqual(first.read()["data"], "5")
        self.assertEqual(second.read()["event"], "added")
        batch = [dict(channel="private-team", name="first", data="{}", info="subscription_count"),
                 dict(channel="notes", name="second", data="[]")]
        self.assertEqual(self.call(host, "batch_events", data={"batch": batch}),
                         {"batch": [{"subscription_count": 1}, {}]})
        self.assertEqual(first.read()["event"], "second")
        self.assertEqual(second.read()["event"], "first")
        self.call(host, "channels/notes/users", 400)
        self.call(host, "channels", 400, info="user_count")

    def test_client_events_require_subscription_and_opt_in(self):
        host = self.host()
        sender = self.join(host, "private-team")
        peer = self.join(host, "private-team")
        for name in ("notes", "private-other"):
            sender.send(event="client-typing", channel=name, data={})
            self.assertEqual(sender.read()["event"], "pusher:error")
        sender.send(event="client-typing", channel="private-team", data={"typing": True}, user_id="fake")
        event = peer.read()
        self.assertEqual(event["event"], "client-typing")
        self.assertEqual(json.loads(event["data"]), {"typing": True})
        self.assertNotIn("user_id", event)
        self.assertEqual(sender.next_after_ping(), "pusher:pong")
        sender.send(event="pusher:unsubscribe", data={"channel": "private-team"})
        sender.send(event="client-typing", channel="private-team", data={})
        self.assertEqual(sender.read()["event"], "pusher:error")
        public = self.join(host, "notes")
        public.send(event="client-write", channel="notes", data="text")
        self.assertEqual(public.read()["event"], "pusher:error")
        disabled = self.join(host, "private-team", "secondary", OTHER)
        disabled.send(event="client-typing", channel="private-team", data={})
        self.assertEqual(disabled.read()["event"], "pusher:error")
        self.assertEqual(peer.next_after_ping(), "pusher:pong")

    def test_presence_identity_and_app_boundaries(self):
        host = self.host()
        room = "presence-team"
        primary = self.join(host, room)
        same = self.join(host, room)
        secondary = self.join(host, room, "secondary", OTHER, "two")
        self.assertEqual(json.loads(secondary.ack["data"])["presence"]["ids"], ["two"])
        self.assertEqual(self.call(host, "channels", filter_by_prefix="presence-",
                                   info="subscription_count,user_count"),
                         {"channels": {room: {"subscription_count": 2, "user_count": 1}}})
        self.assertEqual(self.call(host, "channels/presence-team/users"), {"users": [{"id": "one"}]})
        self.assertEqual(self.call(host, "channels/presence-team/users", key="secondary", secret=OTHER,
                                   app="43"), {"users": [{"id": "two"}]})
        self.call(host, "channels/presence-team/users", 401, app="43")
        primary.send(event="client-x", channel=room, data={"from": 2}, user_id="two")
        received = same.read()
        self.assertEqual(received["user_id"], "one")
        self.assertEqual(json.loads(received["data"]), {"from": 2})
        self.assertEqual(primary.next_after_ping(), "pusher:pong")
        self.assertEqual(secondary.next_after_ping(), "pusher:pong")
        other = dict(channel=room, name="updated", data="{}")
        self.call(host, "events", key="secondary", secret=OTHER, app="43", data=other)
        self.assertEqual(secondary.read()["event"], "updated")
        self.assertEqual(primary.next_after_ping(), "pusher:pong")
        wrong = self.join(host, "private-team", "secondary", PRIMARY)
        self.assertEqual(wrong.ack["event"], "pusher:error")

    def test_client_frame_limits(self):
        host = self.host()
        sender = self.join(host, "private-team")
        peer = self.join(host, "private-team")
        sender.send(event="client-typing", channel="private-team", data="." * 10241)
        self.assertEqual(sender.read()["event"], "pusher:error")
        for index in range(11):
            sender.send(event="client-typing", channel="private-team", data={"i": index})
        self.assertEqual(sender.read()["event"], "pusher:error")
        self.assertEqual([json.loads(peer.read()["data"])["i"] for _ in range(10)], list(range(10)))
        self.assertEqual(peer.next_after_ping(), "pusher:pong")

    @unittest.skipUnless(os.getenv("VELA_TEST_REDIS_SERVER"), "set VELA_TEST_REDIS_SERVER")
    def test_redis_publish_and_inventory(self):
        certificates(self.root)
        port = self.stack.enter_context(secure_redis(self.root))
        os.environ.update(VELA_REDIS_PORT=port, VELA_REDIS_HOST="localhost",
                          VELA_REDIS_PASSWORD="only-this-test", VELA_REDIS_TLS="1",
                          VELA_REDIS_USER="default", VELA_REDIS_CA=str(self.root / "ca.pem"),
                          VELA_REDIS_NAMESPACE="fixture", VELA_BROADCAST_DRIVER="redis",
                          VELA_PUSHER_ENCRYPTED_CHANNELS="1")
        left, right = self.host(), self.host()
        room = "presence-team"
        first = self.join(left, room)
        second = self.join(right, room, user="two")
        self.assertEqual(first.read()["event"], "pusher_internal:member_added")
        self.assertEqual(self.call(left, "channels/presence-team/users"),
                         {"users": [{"id": "one"}, {"id": "two"}]})
        first.send(event="client-whisper", channel=room, data="hello")
        self.assertEqual(second.read()["user_id"], "one")
        self.call(left, "events", data=dict(channel=room, name="edited", data="{}", socket_id=first.id))
        self.assertEqual(second.read()["event"], "edited")
        self.assertEqual(first.next_after_ping(), "pusher:pong")
        receiver = self.join(right, VAULT)
        reply, _ = request(left, {}, "POST", "/fixture/encrypted", {"plain": "rejected"})
        self.assertEqual(reply.status, 422)
        self.call(left, "events", data=dict(channel=VAULT, name="sealed", data=json.dumps(BOX)))
        self.assertEqual(json.loads(receiver.read()["data"]), BOX)

    def test_vela_to_others(self):
        host = self.host()
        first = self.join(host, "notes")
        second = self.join(host, "notes")
        for value, status in (("bad", 422), (first.id, 200)):
            reply, text = request(host, SimpleCookie(), "POST", "/fixture/others", {}, {"X-Socket-ID": value})
            self.assertEqual(reply.status, status)
        self.assertEqual(json.loads(text), 1)
        self.assertEqual(second.read()["event"], "saved")
        self.assertEqual(first.next_after_ping(), "pusher:pong")

    def test_signed_user_connection_and_termination(self):
        host = self.host()
        first = self.join(host, "notes")
        other = self.join(host, "notes")
        jar = SimpleCookie()
        route = "/broadcasting/user-auth"
        self.assertEqual(request(host, jar, "POST", route, {"socket_id": first.id})[0].status, 403)
        _, token = request(host, jar, "GET", "/auth/csrf")
        response, _ = request(host, jar, "POST", "/auth/register",
                              {"email": "member@example.test", "password": "Synthetic test password",
                               "_token": json.loads(token)["csrf"]})
        self.assertEqual(response.status, 201)
        _, token = request(host, jar, "GET", "/auth/csrf")
        response, text = request(host, jar, "POST", route,
                                 {"socket_id": first.id, "_token": json.loads(token)["csrf"], "id": "999"})
        self.assertEqual(response.status, 200)
        data = json.loads(text)
        self.assertEqual(data["auth"], "primary:" + signature(PRIMARY, first.id + "::user::" + data["user_data"]))
        self.assertEqual(json.loads(data["user_data"]), {"id": "1"})
        other.send(event="pusher:signin", data=data)
        self.assertEqual(other.read()["event"], "pusher:error")
        first.send(event="pusher:signin", data=data)
        self.assertEqual(first.read()["event"], "pusher:signin_success")
        for client, event in ((first, "pusher_internal:subscription_succeeded"), (other, "pusher:error")):
            client.send(event="pusher:subscribe", data={"channel": "#server-to-user-1"})
            self.assertEqual(client.read()["event"], event)
        self.assertEqual(request(host, jar, "POST", "/fixture/user", {})[1], "1")
        self.assertEqual(first.read()["event"], "inbox")
        self.call(host, "events", data=dict(channel="#server-to-user-1", name="notice", data="{}"))
        self.assertEqual(first.read()["event"], "notice")
        self.call(host, "users/1/terminate_connections", 401, data={}, secret=OTHER)
        self.assertEqual(first.next_after_ping(), "pusher:pong")
        self.call(host, "users/1/terminate_connections", data={})
        self.assertEqual(first.stream.read(4), b"\x88\x02" + (4009).to_bytes(2, "big"))
        self.assertEqual(other.next_after_ping(), "pusher:pong")
