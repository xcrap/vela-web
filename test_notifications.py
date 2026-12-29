"""Per-recipient notifications and the Telnyx SMS provider, with synthetic data and loopback TLS only."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, redirect_stdout
import io
import json
import os
from pathlib import Path
import shutil
import sqlite3
import ssl
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from build import compile_app
import services
from service import delivery
from test_services import fixture, Relay, HERE, SCRATCH
from test_services_production import certificates

PROGRAM = """
import notifications
import testing

fn main() {
    op = arg(1)
    db = arg(2)
    notice = notifications.Notice(arg(3), arg(4), "Invoice paid", arg(5))
    if op == "fake" {
        testing.fake("notification")?
        testing.fake("mail")?
    }
    if op == "fakeMail" { testing.fake("mail")? }
    if op == "one" || op == "fake" || op == "fakeMail" {
        person = notifications.Recipient(arg(6), arg(7), arg(8))
        print(notifications.send(db, person, notice)?)
    }
    if op == "fakeMail" { testing.assertCount("mail", "Invoice paid", 1)? }
    if op == "fake" {
        testing.assertCount("notification", "inbox", 1)?
        testing.assertCount("notification", "sms", 1)?
        testing.assertCount("notification", "slack", 1)?
        testing.assertCount("mail", "Invoice paid", 1)?
    }
    if op == "many" || op == "uneven" {
        ids = stringVector()
        emails = stringVector()
        phones = stringVector()
        at = 6
        while arg(at) != "" {
            push(mut ids, arg(at))
            push(mut emails, arg(at + 1))
            push(mut phones, arg(at + 2))
            at = at + 3
        }
        if op == "uneven" { push(mut ids, "extra") }
        print(notifications.sendMany(db, ids, emails, phones, notice)?)
    }
}
"""

KEY = "synthetic-telnyx-key"
ALL = "mail,sms,inbox,slack"


class Telnyx(Relay):
    def handle(self):
        request = self.rfile.readline().decode().strip()
        headers = {}
        for line in self.rfile:
            if line == b"\r\n":
                break
            name, value = line.decode().split(":", 1)
            headers[name.lower()] = value.strip()
        body = self.rfile.read(int(headers["content-length"])).decode()
        self.server.commands.append((request, headers, body))
        reply = self.server.reply.encode()
        self.wfile.write(b"HTTP/1.1 %d Test\r\nContent-Type: application/json\r\nContent-Length: %d\r\n\r\n%s"
                         % (self.server.status, len(reply), reply))


class Notifications(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        SCRATCH.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(prefix="notifications-", dir=SCRATCH)
        cls.addClassCleanup(tmp.cleanup)
        cls.root = Path(tmp.name)
        cls.context = certificates(cls.root)
        cls.program = cls.root / "compiled"
        for name in ("notifications", "services", "testing", "mail"):
            shutil.copyfile(HERE / f"starter/{name}.vel", cls.root / f"{name}.vel")
        (cls.root / "main.vel").write_text(PROGRAM)
        compile_app(cls.root, cls.program)

    def setUp(self):
        self.database = self.root / (self._testMethodName + ".sqlite3")
        services.prepare(self.database)
        self.db = sqlite3.connect(self.database)
        self.addCleanup(self.db.close)
        env = patch.dict(os.environ, {"VELA_ENV": "production", "HOME": str(self.root),
                                     "TMPDIR": str(self.root)}, clear=True)
        env.start()
        self.addCleanup(env.stop)

    def invoke(self, op, key, channels, message, *people, error=None):
        proc = subprocess.run([self.program, op, self.database, key, channels, message, *people],
                              cwd=self.root, capture_output=True, timeout=12)
        self.assertEqual(proc.returncode == 0, not error, proc.stderr.decode()[:300])
        if error:
            self.assertIn(error, proc.stderr.decode())
        return proc.stdout.decode().removesuffix("\n")

    def outbox(self):
        return self.db.execute("SELECT channel, recipient, body FROM _vx_mail ORDER BY id").fetchall()

    def inbox(self):
        return self.db.execute("SELECT recipient, message FROM _vx_notifications ORDER BY id").fetchall()

    def test_routes_and_duplicate_keys(self):
        ana = ("ana", "ana@example.test", "+15555550101")
        self.assertEqual(self.invoke("one", "invoice-1", ALL, "Paid", *ana), "4")
        self.assertEqual(self.invoke("one", "invoice-1", ALL, "Paid", *ana), "4")
        # A second recipient of the same notice gets its own rows. Slack is posted once per notice.
        self.assertEqual(self.invoke("one", "invoice-1", ALL, "Paid", "bea", "bea@example.test", ""), "3")
        self.assertEqual(self.outbox(), [("mail", "ana@example.test", "Paid"), ("sms", "+15555550101", "Paid"),
                                         ("slack", "configured webhook", "Paid"), ("mail", "bea@example.test", "Paid")])
        self.assertEqual(self.inbox(), [("ana", "Paid"), ("bea", "Paid")])
        self.assertEqual(self.invoke("one", "invoice-2", "inbox", "Again", *ana), "1")
        # The length prefix keeps a separator in the key or id from colliding.
        self.invoke("one", "a:b", "inbox", "first", "c", "", "")
        self.invoke("one", "a", "inbox", "second", "b:c", "", "")
        self.assertEqual(self.inbox()[-2:], [("c", "first"), ("b:c", "second")])
        operations = [row[0] for row in self.db.execute("SELECT operation FROM _vx_notifications")]
        self.assertEqual(len(set(operations)), len(operations))
        self.assertTrue(all(op.startswith("notification:") for op in operations))

    def test_many_recipients_are_checked_first(self):
        people = ("ana", "ana@example.test", "+15555550101", "bea", "", "+15555550102", "cid", "cid@example.test", "")
        self.invoke("many", "launch", ALL, "Hello", *people[:6], "ana", "", "", error="duplicate")
        self.invoke("many", "launch", ALL, "Hello", *people[:6], "cid", "", "+0123", error="international")
        self.invoke("many", "launch", ALL, "Hello", *people[:6], "cid", "nobody", "", error="email")
        self.invoke("uneven", "launch", ALL, "Hello", *people, error="per recipient")
        self.assertEqual(self.outbox() + self.inbox(), [])
        self.assertEqual(self.invoke("many", "launch", ALL, "Hello", *people), "8")
        self.assertEqual(self.invoke("many", "launch", ALL, "Hello", *people), "8")
        self.assertEqual(len(self.outbox()), 5)
        self.assertEqual([row[0] for row in self.inbox()], ["ana", "bea", "cid"])
        rows = self.db.execute("SELECT recipient FROM _vx_notifications WHERE recipient='bea'").fetchall()
        self.assertEqual(rows, [("bea",)])

    def test_failure_rolls_back_all_routes_and_same_key_retries_once(self):
        people = ("ana", "a@example.test", "+15555550101", "bea", "b@example.test", "+15555550102")
        for op, recipients in (("one", people[:3]), ("many", people)):
            with self.subTest(op=op):
                before = self.inbox(), self.outbox()
                with self.db:
                    self.db.execute("""CREATE TRIGGER reject_slack BEFORE INSERT ON _vx_mail
                        WHEN NEW.channel='slack' BEGIN SELECT RAISE(ABORT, 'outbox unavailable'); END""")
                self.invoke(op, op, ALL, "Hello", *recipients, error="outbox unavailable")
                self.assertEqual((self.inbox(), self.outbox()), before)
                with self.db:
                    self.db.execute("DROP TRIGGER reject_slack")
                count = len(recipients) // 3
                for _ in range(2):
                    self.assertEqual(self.invoke(op, op, ALL, "Hello", *recipients), str(3 * count + 1))
                self.assertEqual(len(self.inbox()), len(before[0]) + count)
                self.assertEqual(len(self.outbox()), len(before[1]) + 2 * count + 1)

    def test_concurrent_retries_keep_one_complete_notice_per_tenant(self):
        def send(tenant, message):
            return self.invoke("one", tenant + ":paid:1", ALL, message, tenant + ":ana",
                               tenant + "+ana@example.test", "+15555550101")

        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(lambda n: send("pico", str(n)), range(8)))
        self.assertEqual(results, ["4"] * 8)
        [(recipient, winner)] = self.inbox()
        self.assertEqual(recipient, "pico:ana")
        self.assertEqual([body for _, _, body in self.outbox()], [winner] * 3)
        self.assertEqual(send("faial", "second tenant"), "4")
        self.assertEqual(self.inbox()[-1], ("faial:ana", "second tenant"))
        self.assertEqual([body for _, _, body in self.outbox()], [winner] * 3 + ["second tenant"] * 3)

    def test_input_failures_write_nothing(self):
        ana = ("ana", "ana@example.test", "+15555550101")
        for key, channels, message, error in (
                ("has space", "inbox", "Hi", "key"), ("", "inbox", "Hi", "key"), ("k" * 129, "inbox", "Hi", "key"),
                ("k", "", "Hi", "channels"), ("k", "mail,mail", "Hi", "channels"), ("k", "fax", "Hi", "channels"),
                ("k", "inbox,", "Hi", "channels"), ("k", "inbox", "", "message"),
                ("k", "sms", "x" * 1601, "SMS"), ("k", "slack", "x" * 4001, "Slack")):
            self.invoke("one", key, channels, message, *ana, error=error)
        self.invoke("one", "k", "inbox", "Hi", "", "", "", error="recipient id")
        self.invoke("one", "k", "inbox", "Hi", "a\nb", "", "", error="recipient id")
        self.invoke("one", "k", "mail", "Hi", "ana", "ana@example.test\r\nBcc: x@example.test", "", error="email")
        for address in ("@", "@example.test", "a@", "a@@b", "a@b@c", "a@b,c@d",
                        "x<ana@example.test>", "a..b@example.test", "a@-invalid.test", "a@example..test"):
            self.invoke("one", "k", "inbox,mail", "Hi", "ana", address, "", error="email")
        self.invoke("one", "k", "inbox", "x" * 16385, "ana", "", "", error="inbox")
        self.invoke("one", "k", "sms", "Hi", "ana", "", "+1555", error="international")
        self.assertEqual(self.outbox() + self.inbox(), [])
        # A missing route skips its channel instead of failing.
        self.assertEqual(self.invoke("one", "k", "mail,sms", "Hi", "ana", "", ""), "0")

    def test_fakes_record_without_writing(self):
        ana = ("ana", "ana@example.test", "+15555550101")
        self.invoke("fake", "k", ALL, "Hi", *ana, error="VELA_ENV=testing")
        with patch.dict(os.environ, VELA_ENV="testing"):
            self.assertEqual(self.invoke("fake", "k", ALL, "Hi", *ana), "4")
            self.invoke("fake", "k", ALL, "", *ana, error="message")
        self.assertEqual(self.outbox() + self.inbox(), [])

    def test_mixed_fake_and_durable_routes(self):
        with patch.dict(os.environ, VELA_ENV="testing"):
            self.assertEqual(self.invoke("fakeMail", "a:b", ALL, "Pico ' \"São\"", "a:b", "a+b@example.test",
                                         "+15555550101"), "4")
        self.assertEqual(self.inbox(), [("a:b", "Pico ' \"São\"")])
        self.assertEqual([row[0] for row in self.outbox()], ["sms", "slack"])

    def work(self, db):
        with redirect_stdout(io.StringIO()) as output:
            state = delivery.deliver(db, channel="sms")
        self.assertNotIn(KEY, output.getvalue())
        return state

    def test_telnyx_submission(self):
        self.invoke("one", "t1", "sms", "São Jorge", "ana", "", "+15555550101")
        with fixture(Telnyx) as server, closing(sqlite3.connect(self.database)) as db:
            server.context, server.status = self.context, 200
            server.reply = '{"data":{"id":"40385f64-5717-4562-b3fc-2c963f66afa6","to":[{"status":"queued"}]}}'
            url = f"https://127.0.0.1:{server.server_address[1]}/v2/messages"
            os.environ.update(VELA_SMS_PROVIDER="telnyx", VELA_TELNYX_URL=url, VELA_TELNYX_API_KEY=KEY,
                              VELA_SMS_FROM="+15555550000", VELA_TELNYX_CA=str(self.root / "ca.pem"))
            self.assertEqual(self.work(db), "sent")
            request, headers, body = server.commands[-1]
            self.assertEqual(request, "POST /v2/messages HTTP/1.1")
            self.assertEqual(headers["authorization"], "Bearer " + KEY)
            self.assertEqual(json.loads(body), {"from": "+15555550000", "to": "+15555550101", "text": "São Jorge"})
            self.assertIsNone(self.work(db))
            self.assertEqual(len(server.commands), 1)

            # An accepted status without a message ID is never resent automatically.
            for status, reply, state in ((200, '{"data":{}}', "uncertain"), (200, "not json", "uncertain"),
                                         (500, "", "uncertain"), (409, "", "uncertain"),
                                         (422, '{"errors":[]}', "failed"), (401, "", "failed"),
                                         (429, "", "pending")):
                server.status, server.reply = status, reply
                self.invoke("one", f"t-{status}-{len(reply)}", "sms", "Hi", "ana", "", "+15555550101")
                self.assertEqual(self.work(db), state)
            self.assertEqual(len(server.commands), 8)
            self.assertIsNone(self.work(db))
            self.assertEqual(len(server.commands), 8)

            # Rows that bypass the module are still checked before any request.
            with db:
                db.execute("UPDATE _vx_mail SET state='sent' WHERE state='pending'")
                for phone in ("+15555550000", "15555550101", "+1555"):
                    db.execute("INSERT INTO _vx_mail(channel,recipient,subject,body,state) "
                               "VALUES ('sms',?,'SMS','Hi','pending')", (phone,))
            for _ in range(3):
                self.assertEqual(self.work(db), "failed")
            self.assertEqual(len(server.commands), 8)

            # Without the private CA the certificate is rejected before anything is submitted.
            del os.environ["VELA_TELNYX_CA"]
            alerts = []
            server.handle_error = lambda request, address: alerts.append(sys.exc_info()[1])
            self.invoke("one", "t-trust", "sms", "Hi", "ana", "", "+15555550101")
            self.assertEqual(self.work(db), "pending")
            self.assertEqual(len(server.commands), 8)
        self.assertEqual(len(alerts), 1)
        self.assertIsInstance(alerts[0], ssl.SSLError)
        dump = json.dumps(self.db.execute("SELECT * FROM _vx_mail").fetchall())
        self.assertNotIn(KEY, dump)

    def test_telnyx_configuration(self):
        base = dict(VELA_SMS_PROVIDER="telnyx", VELA_TELNYX_API_KEY=KEY, VELA_SMS_FROM="+15555550000")
        for change, error in (({"VELA_TELNYX_URL": "http://127.0.0.1/v2/messages"}, "HTTPS"),
                              ({"VELA_TELNYX_URL": "https://user:pw@127.0.0.1/"}, "HTTPS"),
                              ({"VELA_TELNYX_API_KEY": ""}, "VELA_TELNYX_API_KEY"),
                              ({"VELA_TELNYX_API_KEY": "has space"}, "VELA_TELNYX_API_KEY"),
                              ({"VELA_SMS_FROM": "Vela"}, "VELA_SMS_FROM"),
                              ({"VELA_TELNYX_PROFILE": "x"}, "VELA_TELNYX_PROFILE"),
                              ({"VELA_SMS_PROVIDER": "other"}, "VELA_SMS_PROVIDER")):
            with patch.dict(os.environ, {**base, **change}):
                with self.assertRaisesRegex(ValueError, error) as caught:
                    delivery.channel_sender("sms")
                self.assertNotIn(KEY, str(caught.exception))
        with patch.dict(os.environ, base):
            self.assertTrue(callable(delivery.channel_sender("sms")))
            # The provider choice applies only to SMS.
            with self.assertRaisesRegex(ValueError, "VELA_SLACK_WEBHOOK"):
                delivery.channel_sender("slack")


if __name__ == "__main__":
    unittest.main()
