"""Compiled Slack builders and the durable worker against a private HTTPS endpoint."""

from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
from queue import Queue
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
from service import delivery, slack
from test_notifications import Telnyx as JSONGateway
from test_services import fixture, HERE, SCRATCH
from test_services_production import certificates

TOKEN = "synthetic-bot-token"
CHANNEL = "C123ABC456"
RECEIPT = {"ok": True, "channel": CHANNEL, "ts": "1234567890.000123"}

PROGRAM = r'''import services
import slack
import testing

fn rejected(m: slack.Message) {
    result = slack.envelope(m)
    if result.ok { fail("unexpectedly accepted an invalid Slack message") }
}

fn limits() {
    m = slack.message("Review")
    row = slack.row()
    b = slack.actionButton("approve", "Approve", "42")
    rejected(slack.actions(m, row))
    rejected(slack.actions(m, slack.append(slack.append(row, b), b)))
    rejected(slack.actions(m, slack.append(row, slack.imageElement("https://example.test/a", "A"))))
    rejected(slack.accessory(m, "Review", slack.confirm(b, "")))
    rejected(slack.accessory(m, "Review", slack.danger(slack.usersMenu("assign", "Assign"))))
    rejected(slack.image(m, "https://example.test/a", ""))
    rejected(slack.image(m, "http://example.test/a", "A"))
    rejected(slack.image(m, "https://127.0.0.1/a", "A"))
    rejected(slack.image(m, "https://hooks.slack.com/services/secret", "A"))
    rejected(slack.image(m, "https://example.test:123/a", "A"))
    rejected(slack.image(m, "https://example.test/%", "A"))
    rejected(slack.accessory(m, "Details", slack.linkButton("view", "Open", "https://me@example.test/a")))
    for i in 0..25 { row = slack.append(row, slack.actionButton(text(i), "Pick", text(i))) }
    valid = slack.envelope(slack.actions(m, row))
    if !valid.ok { fail("rejected 25 valid controls") }
    rejected(slack.actions(m, slack.append(row, b)))
}

fn main() {
    db = arg(1)
    op = arg(2)
    if op == "limits" {
        limits()
        return
    }
    if op == "legacy" {
        services.slack(db, arg(3))?
        return
    }
    if op == "fake" { testing.fake("notification")? }
    m = slack.message(arg(3))
    if op == "thread" || op == "broadcast" {
        url = "https://example.test/invoice%2042?view=yes"
        m = slack.image(m, "https://example.test/graph.png", "Chart for invoice 42")
        m = slack.accessory(m, "Paid", slack.imageElement("https://example.test/icon.png", "Check"))
        row = slack.row()
        row = slack.append(row, slack.primary(slack.linkButton("view", "View", url)))
        b = slack.danger(slack.actionButton("refund", "Refund", "42"))
        row = slack.append(row, slack.confirm(b, "Refund \"€30\"?"))
        row = slack.append(row, slack.usersMenu("owner", "Assign"))
        m = slack.actions(m, row)
        m = slack.accessory(m, "Forward invoice", slack.conversationsMenu("forward", "Forward"))
        slack.queueThreadOnce(db, m, arg(4), op == "broadcast", "invoice:42:" + op)?
        return
    }
    m = slack.header(m, "Paid")
    m = slack.section(m, arg(4))
    details = stringVector()
    push(mut details, "Invoice 42")
    push(mut details, "Total €30")
    if op == "fields" {
        for i in 0..9 { push(mut details, text(i)) }
    }
    m = slack.fields(m, details)
    m = slack.divider(m)
    m = slack.context(m, "Faturas")
    if op == "actions" || op == "duplicate" || op == "too-many" {
        m = slack.button(m, "invoice.paid", arg(4), "42")
        options = stringVector()
        push(mut options, "low")
        if op == "duplicate" { push(mut options, "low") }
        else { push(mut options, "high") }
        if op == "too-many" {
            for i in 0..4 {
                push(mut options, text(i))
                push(mut details, text(i))
            }
        }
        m = slack.select(m, "priority", "Priority", details, options)
        m = slack.overflow(m, "manage", details, options)
        m = slack.usersSelect(m, "assignee", "Assign")
        m = slack.conversationsSelect(m, "destination", "Forward")
    }
    if op == "limit" {
        for i in 0..46 { m = slack.divider(m) }
    }
    if op == "header" { m = slack.header(m, arg(4)) }
    if op == "once" {
        slack.queueOnce(db, m, "invoice:42")?
    } else {
        slack.queue(db, m)?
    }
    if op == "fake" { testing.assertCount("notification", "slack", 1)? }
}
'''


class SlackBot(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        SCRATCH.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(dir=SCRATCH)
        cls.addClassCleanup(tmp.cleanup)
        cls.home = Path(tmp.name)
        cls.tls = certificates(cls.home)
        for module in ("slack", "services", "testing"):
            shutil.copyfile(HERE / f"starter/{module}.vel", cls.home / f"{module}.vel")
        (cls.home / "main.vel").write_text(PROGRAM)
        cls.client = cls.home / "client"
        compile_app(cls.home, cls.client)

    def setUp(self):
        self.path = self.home / (self._testMethodName + ".sqlite")
        services.prepare(self.path)
        self.db = sqlite3.connect(self.path)
        self.addCleanup(self.db.close)
        server = fixture(JSONGateway)
        self.gateway = server.__enter__()
        self.addCleanup(server.__exit__, None, None, None)
        self.gateway.context = self.tls
        self.gateway.reply = json.dumps(RECEIPT)
        self.gateway.status = 200
        origin = "https://127.0.0.1:" + str(self.gateway.server_address[1])
        env = patch.dict(os.environ, {
            "VELA_NOTIFY_CA": str(self.home / "ca.pem"), "VELA_SLACK_WEBHOOK": origin + "/hooks/private",
            "VELA_SLACK_PROVIDER": "bot", "VELA_SLACK_BOT_TOKEN": TOKEN, "VELA_SLACK_CHANNEL": CHANNEL,
            "VELA_SLACK_BOT_URL": origin + "/api/chat.postMessage",
        }, clear=True)
        env.start()
        self.addCleanup(env.stop)

    def enqueue(self, op="blocks", summary="Payment", text="São Miguel", error=None):
        result = subprocess.run([self.client, self.path, op, summary, text], cwd=self.home, timeout=12,
                                capture_output=True, env={"VELA_ENV": "testing", "HOME": str(self.home)})
        self.assertEqual(result.returncode, 1 if error else 0, result.stderr)
        if error:
            self.assertIn(error, result.stderr.decode())

    def send(self):
        with redirect_stdout(io.StringIO()) as out:
            state = delivery.deliver(self.db, channel="slack")
        for private in (TOKEN, CHANNEL, "/hooks/private", "synthetic-error", "Payment"):
            self.assertNotIn(private, out.getvalue())
        return state

    def test_scoped_bot_blocks_and_queue_once(self):
        text = 'São Miguel\n"Paid" <!channel>'
        self.enqueue("once", text=text)
        self.enqueue("once", "Ignored")
        row, = self.db.execute("SELECT channel,body,envelope FROM _vx_mail")
        self.assertEqual(row[0], "slack.v1")
        self.assertNotIn(TOKEN, row[1])
        self.assertNotIn(CHANNEL, row[1])
        self.assertEqual(self.send(), "sent")
        self.assertIsNone(self.send())
        (request, headers, raw), = self.gateway.commands
        self.assertEqual(request, "POST /api/chat.postMessage HTTP/1.1")
        self.assertEqual(headers["authorization"], "Bearer " + TOKEN)
        self.assertEqual(headers["idempotency-key"], row[2])
        body = json.loads(raw)
        self.assertEqual((body["channel"], body["text"]), (CHANNEL, "Payment"))
        self.assertFalse(body["mrkdwn"] or body["unfurl_links"] or body["unfurl_media"])
        header, section, fields, divider, context = body["blocks"]
        self.assertEqual(header["text"]["text"], "Paid")
        self.assertEqual(section["text"], {"type": "plain_text", "text": text})
        self.assertEqual([v["text"] for v in fields["fields"]], ["Invoice 42", "Total €30"])
        self.assertEqual(divider, {"type": "divider"})
        self.assertEqual(context["elements"][0]["text"], "Faturas")

    def test_webhook_keeps_legacy_json_literal_and_ignores_bot_settings(self):
        del os.environ["VELA_SLACK_PROVIDER"]
        self.gateway.reply = "ok"
        text = '{"v":1,"channel":"D123456","blocks":[]}'
        self.enqueue("legacy", text)
        self.enqueue()
        self.assertEqual([self.send(), self.send()], ["sent", "sent"])
        for request, headers, raw in self.gateway.commands:
            self.assertEqual(request, "POST /hooks/private HTTP/1.1")
            self.assertNotIn("authorization", headers)
            self.assertNotIn("channel", json.loads(raw))
        first, second = [json.loads(row[2]) for row in self.gateway.commands]
        self.assertEqual(first["text"], text)
        self.assertNotIn("blocks", first)
        self.assertEqual(len(second["blocks"]), 5)

    def test_interactive_blocks_and_limits(self):
        self.enqueue("duplicate", error="distinct")
        self.enqueue("too-many", error="5 options")
        self.enqueue("actions", text="á" * 38, error="button")
        self.enqueue("actions", text='Paid "€30"')
        self.assertEqual(self.send(), "sent")
        (*_, raw), = self.gateway.commands
        blocks = json.loads(raw)["blocks"][5:]
        self.assertTrue(all(b["type"] == "actions" and len(b["elements"]) == 1 for b in blocks))
        button, select, overflow, users, conversations = [b["elements"][0] for b in blocks]
        self.assertEqual(button, {"type": "button", "action_id": "invoice.paid", "value": "42",
                                  "text": {"type": "plain_text", "text": 'Paid "€30"'}})
        self.assertEqual(select["placeholder"]["text"], "Priority")
        self.assertEqual([v["value"] for v in select["options"]], ["low", "high"])
        self.assertEqual(overflow["options"], select["options"])
        self.assertNotIn("placeholder", overflow)
        self.assertEqual([e["type"] for e in (select, overflow, users, conversations)],
                         ["static_select", "overflow", "users_select", "conversations_select"])

    def test_action_rows_accessories_images_and_thread_broadcast(self):
        self.enqueue("limits")
        self.enqueue("broadcast", text="1234", error="timestamp")
        self.enqueue("broadcast", text=RECEIPT["ts"])
        self.enqueue("broadcast", text=RECEIPT["ts"])
        self.assertEqual(self.send(), "sent")
        self.assertIsNone(self.send())
        (*_, raw), = self.gateway.commands
        body = json.loads(raw)
        self.assertEqual(body["thread_ts"], RECEIPT["ts"])
        self.assertIs(body["reply_broadcast"], True)
        image, section, actions, forward = body["blocks"]
        self.assertEqual(image, {"type": "image", "image_url": "https://example.test/graph.png",
                                 "alt_text": "Chart for invoice 42"})
        self.assertEqual(section["accessory"]["alt_text"], "Check")
        self.assertEqual(forward["accessory"]["type"], "conversations_select")
        link, refund, assign = actions["elements"]
        self.assertEqual(link["url"], "https://example.test/invoice%2042?view=yes")
        self.assertNotIn("value", link)
        self.assertEqual((link["style"], refund["style"]), ("primary", "danger"))
        self.assertEqual((refund["action_id"], refund["value"]), ("refund", "42"))
        self.assertEqual(refund["confirm"]["text"], {"type": "plain_text", "text": 'Refund "€30"?'})
        self.assertEqual(refund["confirm"]["style"], "danger")
        self.assertEqual(assign["type"], "users_select")

    def test_webhook_thread_and_bot_only_broadcast(self):
        self.enqueue("thread", text=RECEIPT["ts"])
        self.enqueue("broadcast", text=RECEIPT["ts"])
        os.environ["VELA_SLACK_PROVIDER"] = "webhook"
        self.gateway.reply = "ok"
        self.assertEqual(self.send(), "sent")
        self.assertEqual(self.send(), "failed")
        (request, headers, raw), = self.gateway.commands
        self.assertEqual(request, "POST /hooks/private HTTP/1.1")
        self.assertNotIn("authorization", headers)
        body = json.loads(raw)
        self.assertEqual(body["thread_ts"], RECEIPT["ts"])
        self.assertNotIn("reply_broadcast", body)

    def test_fakes_and_builder_limits(self):
        self.enqueue("fake")
        self.enqueue(summary="", error="fallback")
        self.enqueue(summary="x" * 4001, error="fallback")
        self.enqueue(text="a" * 3001, error="section")
        self.enqueue("header", text="á" * 76, error="header")
        self.enqueue("fields", error="10 fields")
        self.enqueue("limit", error="50 blocks")
        self.assertEqual(self.db.execute("SELECT count(*) FROM _vx_mail").fetchone()[0], 0)
        self.assertFalse(self.gateway.commands)

    def test_invalid_envelopes_never_reach_the_transport(self):
        envelope = {"v": 1, "text": "safe", "blocks": []}
        for extra in ({"v": True}, {"channel": "COTHER"}, {"blocks": [{"type": "divider"}] * 51},
                      {"blocks": [{"type": "section", "text": {"type": "mrkdwn", "text": "<!here>"}}]},
                      {"blocks": [{"type": "context", "elements": [None]}]}, {"text": "a\u0000b"}):
            with self.db:
                self.db.execute("INSERT INTO _vx_mail(channel,recipient,subject,body) VALUES ('slack.v1','r','s',?)",
                                (json.dumps({**envelope, **extra}),))
            self.assertEqual(self.send(), "failed")
        self.assertFalse(self.gateway.commands)

    def test_bot_rejections_and_ambiguous_replies(self):
        for status, reply, expected in (
                (200, {"ok": False, "error": "invalid_auth", "detail": "synthetic-error"}, "failed"),
                (200, {"ok": False, "error": "internal_error"}, "uncertain"),
                (200, {"ok": True}, "uncertain"), (200, {**RECEIPT, "channel": "COTHER"}, "uncertain"),
                (200, {**RECEIPT, "ts": False}, "uncertain"), (200, "not json", "uncertain"),
                (307, "", "failed"), (503, "", "uncertain")):
            with self.subTest(status=status, reply=reply):
                self.gateway.status = status
                self.gateway.reply = reply if isinstance(reply, str) else json.dumps(reply)
                self.enqueue("legacy")
                self.assertEqual(self.send(), expected)
                self.assertIsNone(self.send())
        self.assertEqual(len(self.gateway.commands), 8)
        self.assertEqual(slack.outcome(200, b" " * slack.LIMIT, CHANNEL), "uncertain")

    def test_rate_limit_retries_same_envelope_then_stops(self):
        self.enqueue()
        self.gateway.status = 429
        self.assertEqual(self.send(), "pending")
        self.assertIsNone(self.send())
        self.gateway.status = 200
        self.gateway.reply = '{"ok":false,"error":"ratelimited"}'
        for state in ("pending", "failed"):
            with self.db:
                self.db.execute("UPDATE _vx_mail SET next_at=0")
            self.assertEqual(self.send(), state)
        self.assertIsNone(self.send())
        self.assertEqual(len(self.gateway.commands), 3)
        self.assertEqual(len({h["idempotency-key"] for _, h, _ in self.gateway.commands}), 1)

    def test_configuration_checked_before_claim_and_ca_required(self):
        self.enqueue()
        for name, value in (("PROVIDER", "auto"), ("CHANNEL", "#general"), ("BOT_TOKEN", "bad token"),
                            ("BOT_URL", "http://127.0.0.1/not-tls"), ("BOT_URL", "https://user@localhost/")):
            with patch.dict(os.environ, {"VELA_SLACK_" + name: value}), self.assertRaises(ValueError):
                self.send()
        self.assertEqual(self.db.execute("SELECT attempts FROM _vx_mail").fetchone()[0], 0)
        alerts = Queue()
        self.gateway.handle_error = lambda request, address: alerts.put(sys.exc_info()[1])
        del os.environ["VELA_NOTIFY_CA"]
        self.assertEqual(self.send(), "pending")
        self.assertFalse(self.gateway.commands)
        self.assertIsInstance(alerts.get(timeout=3), ssl.SSLError)


if __name__ == "__main__":
    unittest.main()
