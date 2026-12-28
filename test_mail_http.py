"""Resend and Postmark delivery against loopback TLS endpoints with synthetic credentials only."""

import argparse
from contextlib import ExitStack, redirect_stdout
import io
import json
import os
from pathlib import Path
import socket
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import services
from service import mail_http
from test_services import fixture, Relay, SCRATCH
from test_services_production import certificates

KEY, TOKEN = "re_test_only_4f1c", "pm-test-only-9a2e"
RESEND_OK = '{"id":"4ef9a417-02e9-4d39-ad75-9611e0fcc33c"}'
POSTMARK_OK = ('{"To":"ana@example.test","SubmittedAt":"2026-12-28T10:00:00Z","ErrorCode":0,'
               '"Message":"OK","MessageID":"b7bc2f4a-e38e-4336-af7d-e6c392c2f817"}')


def closed_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class Provider(Relay):
    """Answer by request path. A missing reply closes the connection after the request arrives."""

    def setup(self):
        self.refused = False
        try:
            super().setup()
        except OSError:
            # The client rejected the certificate before sending any request bytes.
            self.refused = True
            self.rfile = self.wfile = io.BytesIO()
            self.server.refused += 1

    def handle(self):
        line = "" if self.refused else self.rfile.readline().decode()
        if not line:
            return
        headers = {}
        for raw in self.rfile:
            if raw == b"\r\n":
                break
            key, value = raw.decode().split(":", 1)
            headers[key.lower()] = value.strip()
        path = line.split()[1]
        self.server.commands.append((path, headers, json.loads(self.rfile.read(int(headers["content-length"])))))
        reply = self.server.replies.get(path)
        if reply is None:
            return
        data = reply[1].encode()
        try:
            self.wfile.write(f"HTTP/1.1 {reply[0]} Test\r\nContent-Type: application/json\r\n"
                             f"Content-Length: {len(data)}\r\nConnection: close\r\n\r\n".encode() + data)
        except OSError:
            pass  # The client may stop reading an oversized reply.


class MailProviders(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        SCRATCH.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(prefix="mail-http-", dir=SCRATCH)
        cls.addClassCleanup(tmp.cleanup)
        cls.root = Path(tmp.name)
        cls.context = certificates(cls.root)
        cls.ca = str(cls.root / "ca.pem")
        cls.parser = argparse.ArgumentParser()
        services.add_commands(cls.parser.add_subparsers(dest="command"))

    def setUp(self):
        self.database = self.root / (self._testMethodName + ".sqlite3")
        services.prepare(self.database)
        self.db = sqlite3.connect(self.database)
        self.addCleanup(self.db.close)
        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.dict(os.environ, {"VELA_ENV": "production", "HOME": str(self.root),
                                                    "TMPDIR": str(self.root)}, clear=True))
        self.server = stack.enter_context(fixture(Provider))
        self.server.context, self.server.replies, self.server.refused = self.context, {}, 0
        self.url = f"https://127.0.0.1:{self.server.server_address[1]}"
        os.environ.update(VELA_MAIL_FROM="app@example.test", VELA_RESEND_URL=self.url + "/emails",
                          VELA_RESEND_KEY=KEY, VELA_RESEND_CA=self.ca, VELA_POSTMARK_URL=self.url + "/email",
                          VELA_POSTMARK_TOKEN=TOKEN, VELA_POSTMARK_CA=self.ca)

    def cli(self, name, *args):
        values = self.parser.parse_args([name, str(self.root), *args])
        with redirect_stdout(io.StringIO()) as output:
            services.run(values, self.root, self.database)
        return output.getvalue()

    def queue(self, recipient="ana@example.test", body="São Jorge", state="pending"):
        with self.db:
            return self.db.execute("INSERT INTO _vx_mail(recipient,subject,body,state) VALUES (?,?,?,?)",
                                   (recipient, "Código", body, state)).lastrowid

    def outbox(self, number):
        return self.db.execute("SELECT state,attempts,body FROM _vx_mail WHERE id=?", (number,)).fetchone()

    def send(self, number, error=None):
        if not error:
            return self.cli("mail:send", str(number))
        with self.assertRaisesRegex(ValueError, error) as caught:
            self.cli("mail:send", str(number))
        self.assertNotIn(KEY, str(caught.exception))
        self.assertNotIn(TOKEN, str(caught.exception))
        return ""

    def test_resend_request_and_idempotent_retry(self):
        os.environ["VELA_MAIL_PROVIDERS"] = "resend"
        number = self.queue(state="private")
        self.server.replies["/emails"] = (429, '{"name":"rate_limit_exceeded"}')
        self.send(number, error="unconfirmed")
        self.assertEqual(self.outbox(number), ("pending", 1, "São Jorge"))
        self.server.replies["/emails"] = (200, RESEND_OK)
        self.assertIn("sent via resend", self.send(number))
        self.assertEqual(self.outbox(number), ("sent", 2, ""))
        envelope = self.db.execute("SELECT envelope FROM _vx_mail WHERE id=?", (number,)).fetchone()[0]
        (path, first, message), (_, second, again) = self.server.commands
        self.assertEqual((path, first["authorization"], first["idempotency-key"]),
                         ("/emails", "Bearer " + KEY, envelope))
        self.assertEqual((second["idempotency-key"], again), (envelope, message))
        self.assertNotIn("x-postmark-server-token", first)
        self.assertEqual(message, {"from": "app@example.test", "to": ["ana@example.test"], "subject": "Código",
                                   "text": "São Jorge", "tags": [{"name": "vela_outbox", "value": str(number)}]})

    def test_postmark_reply_validation(self):
        os.environ["VELA_MAIL_PROVIDERS"] = "postmark"
        cases = [((200, POSTMARK_OK), "sent"),
                 ((200, '{"ErrorCode":false,"MessageID":"x"}'), "uncertain"),
                 ((200, RESEND_OK), "uncertain"),
                 ((200, "not json"), "uncertain"),
                 ((200, "[" * 60000), "uncertain"),
                 ((200, " " * mail_http.REPLY_LIMIT + POSTMARK_OK), "uncertain"),
                 ((202, ""), "uncertain"),
                 ((422, '{"ErrorCode":406,"Message":"Inactive recipient"}'), "failed"),
                 ((401, '{"ErrorCode":10}'), "failed"),
                 ((307, ""), "failed"),
                 ((409, "{}"), "uncertain"),
                 ((503, ""), "uncertain")]
        for reply, state in cases:
            with self.subTest(status=reply[0], state=state):
                number = self.queue()
                self.server.replies["/email"] = reply
                self.send(number, error=None if state == "sent" else "unconfirmed")
                self.assertEqual(self.outbox(number)[:2], (state, 1))
        self.assertEqual(len(self.server.commands), len(cases))
        path, headers, message = self.server.commands[0]
        self.assertEqual((path, headers["x-postmark-server-token"], headers["accept"]),
                         ("/email", TOKEN, "application/json"))
        self.assertNotIn("idempotency-key", headers)
        self.assertNotIn("authorization", headers)
        self.assertEqual(message, {"From": "app@example.test", "To": "ana@example.test", "Subject": "Código",
                                   "TextBody": "São Jorge", "MessageStream": "outbound", "TrackOpens": False,
                                   "TrackLinks": "None", "Metadata": {"vela_outbox": "1"}})

    def test_failover_only_before_submission(self):
        os.environ["VELA_MAIL_PROVIDERS"] = "resend,postmark"
        self.server.replies["/email"] = (200, POSTMARK_OK)
        # System trust rejects the private loopback certificate during the handshake.
        del os.environ["VELA_RESEND_CA"]
        output = self.send(self.queue())
        self.assertIn("resend unreachable", output)
        self.assertIn("sent via postmark", output)
        self.assertEqual(self.server.refused, 1)
        os.environ["VELA_RESEND_URL"] = f"https://127.0.0.1:{closed_port()}/emails"
        self.assertIn("sent via postmark", self.send(self.queue()))
        # Once the request reaches Resend, no outcome moves the message to Postmark.
        os.environ.update(VELA_RESEND_URL=self.url + "/emails", VELA_RESEND_CA=self.ca)
        for reply, state in ((None, "uncertain"), ((503, ""), "uncertain"), ((429, "{}"), "pending"),
                             ((422, "{}"), "failed"), ((200, "{}"), "uncertain")):
            with self.subTest(reply=reply, state=state):
                number = self.queue()
                self.server.replies["/emails"] = reply
                self.send(number, error="unconfirmed")
                self.assertEqual(self.outbox(number)[:2], (state, 1))
        self.assertEqual([command[0] for command in self.server.commands], ["/email"] * 2 + ["/emails"] * 5)
        with self.assertRaisesRegex(ValueError, "confirmed"):
            self.cli("mail:retry", "3")
        os.environ.update(VELA_RESEND_URL=f"https://127.0.0.1:{closed_port()}/emails",
                          VELA_POSTMARK_URL=f"https://127.0.0.1:{closed_port()}/email")
        number = self.queue()
        self.send(number, error="unconfirmed")
        self.assertEqual(self.outbox(number)[:2], ("pending", 1))
        self.assertEqual(len(self.server.commands), 7)

    def test_smtp_default_and_chain(self):
        number = self.queue()
        self.send(number, error="VELA_SMTP_HOST")
        self.server.replies["/emails"] = (200, RESEND_OK)
        with fixture(Relay) as relay:
            relay.context = self.context
            os.environ.update(VELA_MAIL_PROVIDERS="smtp, resend", VELA_SMTP_HOST="127.0.0.1",
                              VELA_SMTP_PORT=str(closed_port()), VELA_SMTP_CA=self.ca)
            self.assertIn("sent via resend", self.send(number))
            os.environ["VELA_SMTP_PORT"] = str(relay.server_address[1])
            self.assertIn("sent via smtp", self.send(self.queue(body="Relay body")))
        self.assertIn(b"Relay body\r\n", relay.commands)
        self.assertEqual(len(self.server.commands), 1)

    def test_configuration_guards(self):
        os.environ["VELA_MAIL_PROVIDERS"] = "resend,postmark"
        number = self.queue()
        cases = [({"VELA_MAIL_PROVIDERS": "resend,resend"}, "VELA_MAIL_PROVIDERS"),
                 ({"VELA_MAIL_PROVIDERS": "resend,sendgrid"}, "VELA_MAIL_PROVIDERS"),
                 ({"VELA_RESEND_KEY": ""}, "VELA_RESEND_KEY"),
                 ({"VELA_POSTMARK_TOKEN": TOKEN + "\r\nBcc: x"}, "VELA_POSTMARK_TOKEN"),
                 ({"VELA_RESEND_URL": "http://127.0.0.1/emails"}, "HTTPS"),
                 ({"VELA_RESEND_URL": f"https://user:{KEY}@127.0.0.1/emails"}, "HTTPS"),
                 ({"VELA_POSTMARK_URL": "https://127.0.0.1/email#token"}, "HTTPS"),
                 ({"VELA_POSTMARK_URL": "https://127.0.0.1:0/email"}, "HTTPS"),
                 ({"VELA_POSTMARK_URL": "https://127.0.0.1:70000/email"}, "HTTPS"),
                 ({"VELA_RESEND_URL": "https://127.0.0.1/e mails"}, "HTTPS"),
                 ({"VELA_MAIL_FROM": "App <app@example.test>"}, "VELA_MAIL_FROM"),
                 ({"VELA_POSTMARK_STREAM": "out bound"}, "VELA_POSTMARK_STREAM"),
                 ({"VELA_RESEND_CA": str(self.root / "missing.pem")}, "VELA_RESEND_CA")]
        for change, error in cases:
            with self.subTest(change=change), patch.dict(os.environ, change):
                self.send(number, error=error)
        self.assertEqual(self.outbox(number)[:2], ("pending", 0))
        invalid = self.queue(recipient="ana@example.test\r\nBcc: other@example.test")
        self.send(invalid, error="unconfirmed")
        self.assertEqual(self.outbox(invalid)[:2], ("failed", 1))
        self.assertEqual((self.server.commands, self.server.refused), ([], 0))

    def test_reply_rules(self):
        for provider, status, body, state in (("resend", 200, b'{"id":""}', "uncertain"),
                                              ("resend", 201, b'{"id":7}', "uncertain"),
                                              ("resend", 200, b'["id"]', "uncertain"),
                                              ("resend", 200, b'\xff', "uncertain"),
                                              ("resend", 200, RESEND_OK.encode(), "sent"),
                                              ("postmark", 200, b'{"ErrorCode":0,"MessageID":""}', "uncertain"),
                                              ("postmark", 429, b"", "retry"),
                                              ("postmark", 408, b"", "uncertain"),
                                              ("postmark", 100, b"", "uncertain"),
                                              ("resend", 451, b"{}", "failed")):
            self.assertEqual(mail_http.outcome(provider, status, body), state, (provider, status, body))


if __name__ == "__main__":
    unittest.main()
