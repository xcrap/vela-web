"""Compiled Vela envelopes sent only to disposable private HTTPS fixtures."""

from hashlib import sha256
import json
import os
import shutil
import subprocess
import unittest
from unittest.mock import patch

from build import HERE, compile_app
from service import mail_ses
import test_mail_http as fixture


APP = r'''
import mail

fn main() {
    m = mail.message("ana@example.test", "Invoice nº 42")
    m = mail.cc(m, "copy@example.test")
    m = mail.bcc(m, "audit@example.test")
    m = mail.replyTo(m, "billing@example.test")
    m = mail.attach(m, "receipt.bin", "application/octet-stream", "AP4R/w==")
    if arg(2) == "body" {
        m = mail.plain(m, "Olá Ana")
        m = mail.html(m, "<p>Olá Ana</p>")
        mail.queue(arg(1), m)?
        return
    }
    if arg(2) == "mixed" { m = mail.html(m, "<p>conflict</p>") }
    mail.queueTemplateOnce(arg(1), m, arg(2), arg(3), "invoice-42")?
}
'''
OK = (200, '{"MessageId":"test-delivery-0123"}')
VARIABLES = '{"NAME":"Ana 🌋","TOTAL":34.75,"COUNT":2}'


class Senders(unittest.TestCase):
    cli = fixture.MailProviders.cli
    send = fixture.MailProviders.send
    queue = fixture.MailProviders.queue
    outbox = fixture.MailProviders.outbox

    @classmethod
    def setUpClass(cls):
        fixture.MailProviders.setUpClass.__func__(cls)
        for name in ("mail.vel", "services.vel"):
            shutil.copyfile(HERE / "starter" / name, cls.root / name)
        (cls.root / "main.vel").write_text(APP)
        cls.exe = cls.root / "compiled"
        compile_app(cls.root, cls.exe)

    def setUp(self):
        fixture.MailProviders.setUp(self)
        os.environ.update(VELA_ENV="testing", VELA_MAIL_PROVIDERS="ses", VELA_SES_REGION="us-east-1",
                          VELA_SES_ACCESS_KEY="test-only", VELA_SES_SECRET_KEY="synthetic-secret",
                          VELA_SES_SESSION_TOKEN="temporary-token", VELA_SES_CONFIGURATION_SET="app-events",
                          VELA_SES_CA=self.ca, VELA_SES_URL=self.url + mail_ses.PATH)
        self.server.replies[mail_ses.PATH] = OK
        self.server.replies["/emails"] = (200, fixture.RESEND_OK)

    def enqueue(self, name, data=VARIABLES, invalid=False):
        result = subprocess.run([self.exe, self.database, name, data], capture_output=True, timeout=15, cwd=self.root)
        self.assertEqual(result.returncode, int(invalid), result.stderr[:300])
        return self.db.execute("SELECT max(id) FROM _vx_mail").fetchone()[0]

    def test_ses_signed_attachment_delivery(self):
        number = self.enqueue("body")
        self.assertIn("sent via ses", self.send(number))
        (path, headers, message), = self.server.commands
        self.assertEqual(path, "/v2/email/outbound-emails")
        self.assertEqual(headers["x-amz-security-token"], "temporary-token")
        self.assertEqual(headers["host"], self.url[8:])
        self.assertEqual(headers["x-amz-content-sha256"], sha256(json.dumps(message).encode()).hexdigest())
        self.assertNotIn("synthetic-secret", str(headers))
        self.assertNotIn("idempotency-key", headers)
        self.assertRegex(headers["authorization"], r"^AWS4-HMAC-SHA256 Credential=test-only/\d{8}/us-east-1/ses/"
                         r"aws4_request, SignedHeaders=content-type;host;x-amz-content-sha256;x-amz-date;"
                         r"x-amz-security-token, Signature=[a-f0-9]{64}$")
        self.assertEqual(message, {
            "FromEmailAddress": "app@example.test", "ConfigurationSetName": "app-events",
            "Destination": {"ToAddresses": ["ana@example.test"], "CcAddresses": ["copy@example.test"],
                            "BccAddresses": ["audit@example.test"]},
            "ReplyToAddresses": ["billing@example.test"],
            "EmailTags": [{"Name": "vela_outbox", "Value": str(number)}],
            "Content": {"Simple": {
                "Subject": {"Charset": "UTF-8", "Data": "Invoice nº 42"},
                "Body": {"Text": {"Charset": "UTF-8", "Data": "Olá Ana"},
                         "Html": {"Charset": "UTF-8", "Data": "<p>Olá Ana</p>"}},
                "Attachments": [{"FileName": "receipt.bin", "ContentType": "application/octet-stream",
                                 "ContentDisposition": "ATTACHMENT", "ContentTransferEncoding": "BASE64",
                                 "RawContent": "AP4R/w=="}]}}})

    def test_ses_signing_vector(self):
        # Independently computed with botocore.auth.SigV4Auth for this fixed request.
        del os.environ["VELA_SES_URL"], os.environ["VELA_SES_CA"]
        endpoint, _, _, credentials = mail_ses.settings()
        self.assertEqual(endpoint, ("email.us-east-1.amazonaws.com", 443, mail_ses.PATH))
        headers = mail_ses.signed_headers(endpoint, credentials, b'{"sample":true}', "20251015T101010Z")
        self.assertEqual(headers["Authorization"].split("Signature=")[1],
                         "3c03e4d9cab18b036661a2b20f8dac737750bf4d491b1072e35480cd2f773d5d")

    def test_ses_configuration_and_tls(self):
        number = self.queue()
        for change in ({"VELA_ENV": "production"}, {"VELA_SES_REGION": "../us-east-1"},
                       {"VELA_SES_SECRET_KEY": ""}, {"VELA_SES_SESSION_TOKEN": "bad\nheader"},
                       {"VELA_SES_CONFIGURATION_SET": "bad space"}, {"VELA_SES_URL": self.url + "/other"},
                       {"VELA_SES_URL": "http://127.0.0.1:1234" + mail_ses.PATH},
                       {"VELA_SES_URL": "https://example.test" + mail_ses.PATH}):
            with self.subTest(change=tuple(change)), patch.dict(os.environ, change):
                self.send(number, error="VELA_SES")
        self.assertEqual(self.outbox(number)[:2], ("pending", 0))
        del os.environ["VELA_SES_CA"]
        os.environ["VELA_MAIL_PROVIDERS"] = "ses,resend"
        self.assertIn("sent via resend", self.send(number))
        (path, headers, _), = self.server.commands
        self.assertEqual(path, "/emails")
        self.assertNotIn("x-amz-security-token", headers)
        self.assertEqual(self.server.refused, 1)

    def test_ses_only_acknowledges_message_id(self):
        os.environ["VELA_MAIL_PROVIDERS"] = "ses,resend"
        del os.environ["VELA_SES_SESSION_TOKEN"], os.environ["VELA_SES_CONFIGURATION_SET"]
        cases = [(OK, "sent"), ((200, '{"MessageId":false}'), "uncertain"), ((202, "{}"), "uncertain"),
                 ((200, '{"MessageId":"abc","MessageId":"xyz"}'), "uncertain"), ((429, ""), "pending"),
                 ((503, ""), "uncertain"), ((307, ""), "failed"), ((400, ""), "failed"), (None, "uncertain")]
        for reply, state in cases:
            with self.subTest(reply=reply):
                self.server.replies[mail_ses.PATH] = reply
                number = self.queue()
                self.send(number, error=None if state == "sent" else "unconfirmed")
                self.assertEqual(self.outbox(number)[:2], (state, 1))
        self.assertEqual(len(self.server.commands), len(cases))
        for path, headers, message in self.server.commands:
            self.assertEqual(path, mail_ses.PATH)
            self.assertNotIn("x-amz-security-token", headers)
            self.assertNotIn("ConfigurationSetName", message)

    def test_resend_template_owns_body_and_route(self):
        os.environ["VELA_MAIL_PROVIDERS"] = "ses,resend,postmark"
        number = self.enqueue("paid-v1")
        self.assertEqual(self.enqueue("paid-v1"), number)
        self.server.replies["/emails"] = (429, "{}")
        self.send(number, error="unconfirmed")
        self.assertEqual(self.outbox(number)[:2], ("pending", 1))
        self.server.replies["/emails"] = (200, fixture.RESEND_OK)
        self.assertIn("sent via resend", self.send(number))
        first, second = self.server.commands
        self.assertEqual(first, second)
        path, headers, message = first
        self.assertEqual(path, "/emails")
        envelope, = self.db.execute("SELECT envelope FROM _vx_mail").fetchone()
        self.assertEqual(headers["idempotency-key"], envelope)
        self.assertEqual(message["template"], {"id": "paid-v1", "variables": json.loads(VARIABLES)})
        self.assertFalse({"html", "text", "react"}.intersection(message))
        self.assertEqual(message["subject"], "Invoice nº 42")
        self.assertEqual(message["bcc"], ["audit@example.test"])
        self.assertEqual(message["attachments"][0]["content"], "AP4R/w==")

    def test_template_no_eligible_provider_or_failover(self):
        number = self.enqueue("template", "{}")
        self.send(number, error="unconfirmed")
        self.assertEqual(self.outbox(number)[:2], ("failed", 1))
        os.environ.update(VELA_MAIL_PROVIDERS="resend,postmark,ses",
                          VELA_RESEND_URL=f"https://127.0.0.1:{fixture.closed_port()}/emails")
        self.send(number, error="unconfirmed")
        self.assertEqual(self.outbox(number)[:2], ("pending", 2))
        self.assertEqual(self.server.commands, [])

    def test_invalid_templates_fail_before_submission(self):
        for name, variables in [("", "{}"), ("mixed", "{}"), ("bad id", "{}"), ("paid", "[]"),
                                ("paid", '{"EMAIL":"test"}'), ("paid", '{"foo":true}'), ("paid", '{"a":1,"a":2}'),
                                ("paid", '{"a":9007199254740992}'), ("paid", json.dumps({"a": "x"*2001}))]:
            with self.subTest(name=name, length=len(variables)):
                self.assertIsNone(self.enqueue(name, variables, invalid=True))
        number = self.enqueue("paid")
        body = json.loads(self.outbox(number)[2])
        os.environ["VELA_MAIL_PROVIDERS"] = "resend"
        for change in ({"text": "fallback"}, {"template": {}}, {"template": {"id": "paid", "variables": {"x": []}}},
                       {"template": {"id": "paid", "variables": {"EMAIL": "forbidden"}}}):
            with self.db:
                self.db.execute("UPDATE _vx_mail SET body=? WHERE id=?", (json.dumps({**body, **change}), number))
            self.send(number, error="unconfirmed")
            self.assertEqual(self.outbox(number)[0], "failed")
        self.assertEqual(self.server.commands, [])


if __name__ == "__main__":
    unittest.main()
