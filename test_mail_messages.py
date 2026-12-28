"""Full outbox messages from starter/mail.vel through loopback TLS SMTP, Resend and Postmark endpoints."""

import argparse
import base64
from contextlib import ExitStack, redirect_stdout
from email import message_from_bytes, policy
import io
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import services
from build import compile_app
from service import mail_http
from test_mail_http import KEY, POSTMARK_OK, Provider, RESEND_OK, TOKEN, closed_port
from test_services import fixture, HERE, Relay, SCRATCH
from test_services_production import certificates

SUBJECT, TEXT, HTML = "Fatura n.º 42", "Olá Ana", "<p>Olá <b>Ana</b></p>"
TO, CC, BCC, REPLY = ["ana@example.test", "rui@example.test"], ["billing@example.test"], ["audit@example.test"], \
    ["help@example.test"]
PDF = b"%PDF-1.7\n" + bytes(range(256)) * 3 + b"\r\n.\r\n%%EOF\n"
NOTE = b"Line 1\r\n.Line 2\r\n"

PROGRAM = r"""
import mail

fn main() {
    op = arg(1)
    db = arg(2)
    if op == "full" {
        m = mail.message("ana@example.test", "Fatura n.º 42")
        m = mail.to(m, "rui@example.test")
        m = mail.cc(m, "billing@example.test")
        m = mail.bcc(m, "audit@example.test")
        m = mail.replyTo(m, "help@example.test")
        m = mail.plain(m, "Olá Ana")
        m = mail.html(m, "<p>Olá <b>Ana</b></p>")
        m = mail.attach(m, "fatura-ç.pdf", "application/pdf", readFile(arg(3))?)
        m = mail.attach(m, "notes.txt", "text/plain", arg(5))
        mail.queueOnce(db, m, arg(4))?
        return
    }
    kind = arg(3)
    value = arg(4)
    m = mail.plain(mail.message("ana@example.test", "Report"), "Ready")
    if kind == "subject" { m = mail.plain(mail.message("ana@example.test", value), "Ready") }
    if kind == "html" { m = mail.html(mail.message("ana@example.test", "Report"), value) }
    if kind == "empty" { m = mail.message("ana@example.test", "Report") }
    if kind == "to" { m = mail.to(m, value) }
    if kind == "cc" { m = mail.cc(m, value) }
    if kind == "bcc" { m = mail.bcc(m, value) }
    if kind == "replyTo" { m = mail.replyTo(m, value) }
    if kind == "filename" { m = mail.attach(m, value, "text/plain", "SGk=") }
    if kind == "type" { m = mail.attach(m, "a.txt", value, "SGk=") }
    if kind == "data" { m = mail.attach(m, "a.txt", "text/plain", value) }
    if kind == "file" { m = mail.attach(m, "a.bin", "application/octet-stream", readFile(value)?) }
    if kind == "files" {
        for i in 0..11 { m = mail.attach(m, "part" + text(i) + ".txt", "text/plain", "SGk=") }
    }
    if kind == "crowd" {
        for i in 0..50 { m = mail.cc(m, "c" + text(i) + "@example.test") }
    }
    if kind == "replies" {
        for i in 0..6 { m = mail.replyTo(m, "r" + text(i) + "@example.test") }
    }
    mail.queue(db, m)?
}
"""


def b64(data):
    return base64.b64encode(data).decode()


def transcript(commands):
    """Return the RCPT addresses and the unstuffed DATA of one SMTP session."""
    recipients = [re.search(rb"<(.*)>", line)[1].decode() for line in commands if line.lower().startswith(b"rcpt")]
    start = [line.lower() for line in commands].index(b"data\r\n") + 1
    return recipients, b"".join(line[1:] if line.startswith(b"..") else line for line in commands[start:-1])


class Picky(Relay):
    """The shared loopback relay, refusing RCPT for configured addresses with the configured code."""

    def handle(self):
        self.wfile.write(b"220 loopback.test ready\r\n")
        for line in self.rfile:
            self.server.commands.append(line)
            if line.lower() == b"data\r\n":
                self.wfile.write(b"354 Proceed\r\n")
                for data in self.rfile:
                    if data == b".\r\n":
                        break
                    self.server.commands.append(data)
            if line.upper() == b"QUIT\r\n":
                self.wfile.write(b"221 Bye\r\n")
                return
            refused = line.lower().startswith(b"rcpt") and any(address in line for address in self.server.refuse)
            self.wfile.write(self.server.code + b" Refused\r\n" if refused else b"250 OK\r\n")


class MailMessages(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        SCRATCH.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(prefix="mail-messages-", dir=SCRATCH)
        cls.addClassCleanup(tmp.cleanup)
        cls.root = Path(tmp.name)
        cls.context = certificates(cls.root)
        cls.ca = str(cls.root / "ca.pem")
        cls.program = cls.root / "compiled"
        for name in ("mail", "services"):
            shutil.copyfile(HERE / f"starter/{name}.vel", cls.root / f"{name}.vel")
        (cls.root / "main.vel").write_text(PROGRAM)
        compile_app(cls.root, cls.program)
        cls.pdf = cls.root / "invoice.b64"
        cls.pdf.write_text(b64(PDF))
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
        self.http = stack.enter_context(fixture(Provider))
        self.http.context, self.http.replies, self.http.refused = self.context, {}, 0
        self.smtp = stack.enter_context(fixture(Picky))
        self.smtp.context, self.smtp.refuse, self.smtp.code = self.context, (), b"550"
        self.url = f"https://127.0.0.1:{self.http.server_address[1]}"
        os.environ.update(VELA_MAIL_FROM="app@example.test", VELA_SMTP_HOST="127.0.0.1",
                          VELA_SMTP_PORT=str(self.smtp.server_address[1]), VELA_SMTP_CA=self.ca,
                          VELA_RESEND_URL=self.url + "/emails", VELA_RESEND_KEY=KEY, VELA_RESEND_CA=self.ca,
                          VELA_POSTMARK_URL=self.url + "/email", VELA_POSTMARK_TOKEN=TOKEN, VELA_POSTMARK_CA=self.ca)

    def vela(self, *args, error=None):
        p = subprocess.run([self.program, *map(str, args)], capture_output=True, timeout=15, text=True)
        self.assertEqual(p.returncode == 0, not error, p.stderr[:500])
        if error:
            self.assertIn(error, p.stderr)
        return self.db.execute("SELECT max(id) FROM _vx_mail").fetchone()[0]

    def full(self, operation=""):
        return self.vela("full", self.database, self.pdf, operation, b64(NOTE))

    def cli(self, name, *args):
        values = self.parser.parse_args([name, str(self.root), *args])
        with redirect_stdout(io.StringIO()) as output:
            services.run(values, self.root, self.database)
        return output.getvalue()

    def send(self, number, error=None):
        if not error:
            return self.cli("mail:send", str(number))
        with self.assertRaisesRegex(ValueError, error) as caught:
            self.cli("mail:send", str(number))
        self.assertNotIn(KEY, str(caught.exception))
        self.assertNotIn(TOKEN, str(caught.exception))
        return ""

    def outbox(self, number):
        return self.db.execute("SELECT state,attempts FROM _vx_mail WHERE id=?", (number,)).fetchone()

    def test_builder_checks_every_part(self):
        big, exact = self.root / "big.b64", self.root / "exact.b64"
        big.write_text(b64(bytes(mail_http.FILE_BYTES + 1)))
        exact.write_text(b64(bytes(mail_http.FILE_BYTES)))
        cases = [("subject", "Report\r\nBcc: eve@example.test", "subject"),
                 ("subject", "", "subject"),
                 ("subject", "x" * 999, "subject"),
                 ("to", "rui@example.test\r\nBcc: eve@example.test", "invalid mail to address"),
                 ("cc", "Rui <rui@example.test>", "invalid mail cc address"),
                 ("bcc", "eve@example.test\n", "invalid mail bcc address"),
                 ("bcc", "@example.test", "invalid mail bcc address"),
                 ("replyTo", "help@", "invalid mail reply-to address"),
                 ("bcc", "ANA@example.test", "duplicate mail recipient"),
                 ("crowd", "", "50 recipients"),
                 ("replies", "", "5 reply-to"),
                 ("empty", "", "plain or HTML body"),
                 ("filename", "a.txt\r\nContent-Type: text/html", "filename"),
                 ("filename", "../a.txt", "filename"),
                 ("filename", 'a".txt', "filename"),
                 ("filename", "", "filename"),
                 ("type", "text/plain; charset=utf-8", "content type"),
                 ("type", "multipart/mixed", "content type"),
                 ("type", "Message/rfc822", "content type"),
                 ("type", "text", "content type"),
                 ("type", "text/", "content type"),
                 ("data", "SGk", "base64"),
                 ("data", "SG=k", "base64"),
                 ("data", "SG k", "base64"),
                 ("data", "SGk=\n", "base64"),
                 ("data", "", "base64"),
                 ("files", "", "10 attachments"),
                 ("file", big, "512 KiB")]
        for kind, value, error in cases:
            with self.subTest(kind=kind, value=value):
                self.vela("queue", self.database, kind, value, error=error)
        self.assertEqual(self.db.execute("SELECT count(*) FROM _vx_mail").fetchone(), (0,))
        for kind, value in (("file", exact), ("html", "<p>Hi</p>"), ("type", "application/vnd.ms-excel"),
                            ("replyTo", "Help@example.test")):
            self.vela("queue", self.database, kind, value)
        rows = self.db.execute("SELECT channel,recipient,subject,body FROM _vx_mail ORDER BY id").fetchall()
        self.assertEqual({row[:3] for row in rows}, {("mail.v1", "ana@example.test", "Report")})
        for row in rows:
            mail_http.message(dict(zip(("channel", "recipient", "subject", "body"), row)))
        self.assertEqual(json.loads(rows[1][3]), {"v": 1, "to": ["ana@example.test"], "cc": [], "bcc": [],
                                                  "reply_to": [], "text": "", "html": "<p>Hi</p>", "attachments": []})

    def test_smtp_full_message(self):
        number = self.full("invoice-42")
        self.assertEqual(self.full("invoice-42"), number)
        envelope, body = self.db.execute("SELECT envelope,body FROM _vx_mail WHERE id=?", (number,)).fetchone()
        self.assertEqual(json.loads(body), {
            "v": 1, "to": TO, "cc": CC, "bcc": BCC, "reply_to": REPLY, "text": TEXT, "html": HTML,
            "attachments": [{"filename": "fatura-ç.pdf", "type": "application/pdf", "content": b64(PDF)},
                            {"filename": "notes.txt", "type": "text/plain", "content": b64(NOTE)}]})
        listing = self.cli("mail:list")
        self.assertEqual(json.loads(listing)[0]["recipient"], "ana@example.test")
        self.assertNotIn("audit@", listing)
        self.assertIn("sent via smtp", self.send(number))
        self.assertEqual(self.outbox(number), ("sent", 1))
        recipients, data = transcript(self.smtp.commands)
        self.assertEqual(recipients, TO + CC + BCC)
        self.assertTrue(any(line.lower().startswith(b"mail from:<app@example.test>") for line in self.smtp.commands))
        self.assertNotIn(b"audit@example.test", data)
        parsed = message_from_bytes(data, policy=policy.default)
        self.assertEqual((parsed["From"], parsed["To"], parsed["Cc"], parsed["Reply-To"], parsed["Subject"]),
                         ("app@example.test", ", ".join(TO), CC[0], REPLY[0], SUBJECT))
        self.assertIsNone(parsed["Bcc"])
        self.assertEqual(parsed["Message-ID"], f"<{envelope}@example.test>")
        self.assertEqual(parsed.get_content_type(), "multipart/mixed")
        self.assertEqual(parsed.get_body(("plain",)).get_content().replace("\r\n", "\n").removesuffix("\n"), TEXT)
        self.assertEqual(parsed.get_body(("html",)).get_content().replace("\r\n", "\n").removesuffix("\n"), HTML)
        self.assertEqual([(part.get_filename(), part.get_content_type(), part.get_payload(decode=True))
                          for part in parsed.iter_attachments()],
                         [("fatura-ç.pdf", "application/pdf", PDF), ("notes.txt", "text/plain", NOTE)])
        self.assertEqual(self.http.commands, [])

    def test_smtp_recipient_refusals(self):
        for refuse, code, state, accepted in (((b"<ana@", b"<eve@"), b"450", ("pending", 1), False),
                                              ((b"<eve@",), b"550", ("sent", 1), True),
                                              ((b"<ana@", b"<eve@"), b"550", ("failed", 1), False)):
            with self.subTest(refuse=refuse, code=code):
                number = self.vela("queue", self.database, "bcc", "eve@example.test")
                self.smtp.commands.clear()
                self.smtp.refuse, self.smtp.code = refuse, code
                output = self.send(number, error=None if accepted else "unconfirmed")
                self.assertEqual(self.outbox(number), state)
                self.assertEqual(b"data\r\n" in [line.lower() for line in self.smtp.commands], accepted)
                if accepted:
                    self.assertIn("refused 1 recipient", output)
                    self.assertNotIn("eve@", output)

    def test_resend_and_postmark_full_requests(self):
        os.environ["VELA_MAIL_PROVIDERS"] = "resend,postmark"
        files = [("fatura-ç.pdf", b64(PDF), "application/pdf"), ("notes.txt", b64(NOTE), "text/plain")]
        number = self.full()
        envelope = self.db.execute("SELECT envelope FROM _vx_mail WHERE id=?", (number,)).fetchone()[0]
        self.http.replies["/emails"] = (429, "{}")
        self.send(number, error="unconfirmed")
        self.assertEqual(self.outbox(number), ("pending", 1))
        self.http.replies["/emails"] = (200, RESEND_OK)
        self.assertIn("sent via resend", self.send(number))
        (path, first, message), (_, second, again) = self.http.commands
        self.assertEqual((path, first["idempotency-key"], second["idempotency-key"], again),
                         ("/emails", envelope, envelope, message))
        self.assertEqual(message, {
            "from": "app@example.test", "to": TO, "cc": CC, "bcc": BCC, "reply_to": REPLY, "subject": SUBJECT,
            "text": TEXT, "html": HTML, "tags": [{"name": "vela_outbox", "value": str(number)}],
            "attachments": [{"filename": name, "content": data, "content_type": kind} for name, data, kind in files]})
        # Resend is unreachable before submission, so Postmark receives the same message.
        os.environ["VELA_RESEND_URL"] = f"https://127.0.0.1:{closed_port()}/emails"
        self.http.replies["/email"] = (200, POSTMARK_OK)
        number = self.full()
        output = self.send(number)
        self.assertIn("resend unreachable", output)
        self.assertIn("sent via postmark", output)
        path, headers, message = self.http.commands[-1]
        self.assertEqual((path, headers["x-postmark-server-token"]), ("/email", TOKEN))
        self.assertEqual(message, {
            "From": "app@example.test", "To": ", ".join(TO), "Cc": CC[0], "Bcc": BCC[0], "ReplyTo": REPLY[0],
            "Subject": SUBJECT, "TextBody": TEXT, "HtmlBody": HTML, "MessageStream": "outbound",
            "TrackOpens": False, "TrackLinks": "None", "Metadata": {"vela_outbox": str(number)},
            "Attachments": [{"Name": name, "Content": data, "ContentType": kind} for name, data, kind in files]})
        number = self.vela("queue", self.database, "html", "<p>Hi</p>")
        self.assertIn("sent via postmark", self.send(number))
        message = self.http.commands[-1][2]
        self.assertEqual((message["HtmlBody"], "TextBody" in message, "Bcc" in message), ("<p>Hi</p>", False, False))
        # Once Resend receives the request, no reply moves the message to Postmark.
        os.environ["VELA_RESEND_URL"] = self.url + "/emails"
        self.http.replies["/emails"] = (503, "")
        number = self.full()
        count = len(self.http.commands)
        self.send(number, error="unconfirmed")
        self.assertEqual(self.outbox(number), ("uncertain", 1))
        self.assertEqual([command[0] for command in self.http.commands[count:]], ["/emails"])
        self.assertEqual(self.smtp.commands, [])

    def test_plain_rows_never_become_envelopes(self):
        forged = json.dumps({"v": 1, "to": ["ana@example.test"], "cc": [], "bcc": ["eve@example.test"],
                             "reply_to": [], "text": "x", "html": "<b>x</b>",
                             "attachments": [{"filename": "x.bin", "type": "application/octet-stream",
                                              "content": "SGk="}]})
        with self.db:
            number = self.db.execute("INSERT INTO _vx_mail(recipient,subject,body) VALUES (?,?,?)",
                                     ("ana@example.test", "Contact", forged)).lastrowid
        self.assertIn("sent via smtp", self.send(number))
        recipients, data = transcript(self.smtp.commands)
        self.assertEqual(recipients, ["ana@example.test"])
        parsed = message_from_bytes(data, policy=policy.default)
        self.assertEqual((parsed.get_content_type(), parsed.get_content().replace("\r\n", "\n").removesuffix("\n")), ("text/plain", forged))
        # The worker loop claims plain and versioned rows alike.
        self.smtp.commands.clear()
        number = self.vela("queue", self.database, "bcc", "eve@example.test")
        self.assertIn(f"Outbox {number} mail sent via smtp", self.cli("mail:work"))
        self.assertEqual(transcript(self.smtp.commands)[0], ["ana@example.test", "eve@example.test"])

    def test_worker_rechecks_stored_envelopes(self):
        good = {"v": 1, "to": ["ana@example.test"], "cc": [], "bcc": [], "reply_to": [], "text": "Hi", "html": "",
                "attachments": []}

        def file(**change):
            return [{"filename": "a.txt", "type": "text/plain", "content": "SGk=", **change}]
        changes = [{"cc": ["billing@example.test\r\nBcc: eve@example.test"]},
                   {"to": ["Ana <ana@example.test>"]},
                   {"to": ["other@example.test"]},
                   {"to": []},
                   {"bcc": ["ANA@example.test"]},
                   {"cc": [f"c{i}@example.test" for i in range(50)]},
                   {"reply_to": [f"r{i}@example.test" for i in range(6)]},
                   {"v": 2}, {"v": True}, {"extra": ""}, {"text": "", "html": ""}, {"html": None},
                   {"attachments": file(filename="a.txt\r\nContent-Type: text/html")},
                   {"attachments": file(filename="../a.txt")},
                   {"attachments": file(type="text/plain\r\nBcc: eve@example.test")},
                   {"attachments": file(type="multipart/mixed")},
                   {"attachments": file(content="SGk")},
                   {"attachments": file(content="S Gk=")},
                   {"attachments": file(content="")},
                   {"attachments": file(size=1)},
                   {"attachments": file() * 11},
                   {"attachments": file(type="application/octet-stream",
                                        content=b64(bytes(mail_http.FILE_BYTES + 1)))}]
        rows = [("Hi", json.dumps({**good, **change})) for change in changes]
        rows += [("Hi\r\nBcc: eve@example.test", json.dumps(good)), ("Hi", "not json"), ("Hi", "[" * 100000),
                 ("Hi", "[]"), ("Hi", json.dumps(good).encode()), ("é" * 500, json.dumps(good)),
                 ("Hi", json.dumps({**good, "text": "é" * 524288}, ensure_ascii=False))]
        os.environ["VELA_MAIL_PROVIDERS"] = "smtp,resend"
        for subject, body in rows:
            with self.subTest(subject=subject, body=body[:100]):
                with self.db:
                    number = self.db.execute("""INSERT INTO _vx_mail(channel,recipient,subject,body)
                        VALUES ('mail.v1','ana@example.test',?,?)""", (subject, body)).lastrowid
                self.send(number, error="unconfirmed")
                self.assertEqual(self.outbox(number), ("failed", 1))
        self.assertEqual((self.smtp.commands, self.http.commands), ([], []))
        with self.db:
            number = self.db.execute("""INSERT INTO _vx_mail(channel,recipient,subject,body)
                VALUES ('mail.v1','ana@example.test','Hi',?)""", (json.dumps(good),)).lastrowid
        self.assertIn("sent via smtp", self.send(number))
        self.assertEqual(transcript(self.smtp.commands)[0], ["ana@example.test"])


if __name__ == "__main__":
    unittest.main()
