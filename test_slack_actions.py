"""Signed Slack callbacks, replay-safe job handoff and worker-side block checks."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, redirect_stdout
from http.client import HTTPConnection
import hmac
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
from urllib.parse import urlencode

from service import delivery, distributed, queue, redis, slack
from test_auth import AuthHarness
from test_notifications import Telnyx as JSONGateway
from test_services import HERE, SCRATCH, fixture
from test_services_production import certificates, secure_redis

SECRET = "synthetic-slack-signing-secret-01"
FORM = "application/x-www-form-urlencoded; charset=UTF-8"
ACTION = {"type": "button", "action_id": "review", "value": "Pico + São Miguel & €30",
          "action_ts": "1751234567.000042"}
PAYLOAD = {"type": "block_actions", "api_app_id": "A10", "team": {"id": "T10"},
           "user": {"id": "U11"}, "channel": {"id": "C12"}, "actions": [ACTION],
           "token": "private-token", "response_url": "https://example.invalid/private"}
PROJECTED = {"app": "A10", "team": "T10", "channel": "C12", "user": "U11", "kind": "button",
             "action": "review", "value": ACTION["value"], "timestamp": ACTION["action_ts"]}


def form(payload):
    return urlencode({"payload": json.dumps(payload, ensure_ascii=False)}).encode()


def signature(body, timestamp):
    data = b"v0:" + timestamp.encode() + b":" + body
    return "v0=" + hmac.digest(SECRET.encode(), data, "sha256").hex()


class SlackProtocol(unittest.TestCase):
    def test_worker_rechecks_rich_blocks_and_thread_options(self):
        def plain(text):
            return {"type": "plain_text", "text": text}

        def body(block, **extra):
            return slack.payload({"channel": "slack.v1", "body": json.dumps(
                {"v": 1, "text": "Fallback", "blocks": [block], **extra})})

        def actions(*buttons):
            return {"type": "actions", "elements": buttons}

        dialog = {"title": plain("Confirm"), "text": plain("Refund?"), "confirm": plain("Yes"),
                  "deny": plain("No"), "style": "danger"}
        button = {"type": "button", "action_id": "refund", "text": plain("Refund"), "value": "42",
                  "style": "danger", "confirm": dialog}
        url = "https://example.test/receipt%20paid?invoice=42"
        link = {"type": "button", "action_id": "view", "url": url, "text": plain("View"), "style": "primary"}
        image = {"type": "image", "image_url": url, "alt_text": "Receipt"}
        section = {"type": "section", "text": plain("See receipt"), "accessory": image}
        row = actions(button, link)
        stamp = "1234567890.000123"
        self.assertIs(body(row, thread_ts=stamp, reply_broadcast=True)["reply_broadcast"], True)
        self.assertEqual(body(section)["blocks"], [section])
        self.assertEqual(body(image)["blocks"], [image])
        many = [dict(link, action_id=str(i)) for i in range(26)]
        self.assertEqual(len(body(actions(*many[:25]))["blocks"][0]["elements"]), 25)
        for bad in (actions(*many), actions(link, link), actions(image), actions(dict(link, value="42")),
                    actions(dict(button, style="red")), actions(dict(button, confirm=dict(dialog, deny=None))),
                    actions(dict(button, confirm=dict(dialog, text=plain("x" * 301)))),
                    actions(dict(button, confirm=dict(dialog, deny=plain("á" * 16)))),
                    actions(dict(button, confirm=dict(dialog, callback="private"))),
                    dict(section, accessory=row), dict(image, alt_text=""), dict(image, alt_text="x" * 2001),
                    dict(image, slack_file={"id": "F123"})):
            with self.assertRaises(ValueError):
                body(bad)
        for invalid in ("http://example.test", "https://x.y", "https://user@example.test", "https://127.0.0.1",
                        "https://example.test:443", "https://a..test", "https://-a.test", "https://example.test/%",
                        "https://example.test/ bad", "https://hooks.slack.com/actions/A1/2/token",
                        "https://example.test/" + "a" * 3000):
            for block in (actions(dict(link, url=invalid)), dict(image, image_url=invalid)):
                with self.assertRaises(ValueError):
                    body(block)
        for invalid in ({"thread_ts": 12}, {"thread_ts": "1.0x"}, {"reply_broadcast": True},
                        {"thread_ts": stamp, "reply_broadcast": 1}, {"thread_ts": stamp, "channel": "C99"}):
            with self.assertRaises(ValueError):
                body(row, **invalid)

    def test_signature_window_at_fixed_time(self):
        # Exercise the same native helper at the exact skew boundaries without
        # changing the host clock or introducing a test clock in the server.
        source = r"""
#include "slack_signature.h"
int main(int argc, char **argv) {
    if (argc != 5) return 2;
    return !VWSlackSigned(argv[1], argv[2], argv[3], argv[4], strlen(argv[4]), 1750000000);
}
"""
        SCRATCH.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=SCRATCH) as path:
            program = Path(path) / "verify"
            libs = ["-lcrypto"] if sys.platform == "linux" else []
            subprocess.run(["cc", "-I", HERE / "native", "-x", "c", "-", "-o", program, *libs],
                           input=source, text=True, check=True, timeout=30)
            body = form(PAYLOAD)
            for offset in (-301, -300, 0, 300, 301):
                stamp = str(1750000000 + offset)
                result = subprocess.run([program, SECRET, stamp, signature(body, stamp), body], timeout=10)
                self.assertEqual(result.returncode, 0 if abs(offset) <= 300 else 1)

    def test_worker_rechecks_interactive_envelopes_before_posting(self):
        SCRATCH.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=SCRATCH) as path, fixture(JSONGateway) as gateway:
            gateway.context = certificates(Path(path))
            gateway.reply, gateway.status = "ok", 200
            env = {"VELA_NOTIFY_CA": str(Path(path) / "ca.pem"),
                   "VELA_SLACK_WEBHOOK": f"https://127.0.0.1:{gateway.server_address[1]}/private"}
            with patch.dict(os.environ, env, clear=True):
                send = slack.sender()

            def post(*elements):
                block = {"type": "actions", "elements": elements}
                body = {"v": 1, "text": "Review", "blocks": [block]}
                return send({"channel": "slack.v1", "body": json.dumps(body), "envelope": "id"})

            text = {"type": "plain_text", "text": "Review"}
            button = {"type": "button", "action_id": "review", "text": text, "value": "42"}
            option = {"text": text, "value": "low"}
            select = {"type": "static_select", "action_id": "priority", "placeholder": text, "options": [option]}
            for elements in ([], [None], [button, button], [dict(button, url="https://example.invalid/")],
                             [dict(button, action_id="")], [dict(button, value="x" * 2001)],
                             [dict(button, text=dict(text, text="á" * 38))],
                             [dict(select, options=[])], [dict(select, options=[option, option])],
                             [dict(select, options=[dict(option, value=42)])],
                             [dict(select, type="external_select")]):
                with self.subTest(elements=elements), self.assertRaises(delivery.DeliveryError):
                    post(*elements)
            self.assertFalse(gateway.commands)
            for element in (button, select):
                self.assertEqual(post(element), "slack-webhook")
                _, headers, raw = gateway.commands[-1]
                self.assertNotIn("authorization", headers)
                self.assertEqual(json.loads(raw)["blocks"][0]["elements"], [element])


APP = r"""import json
import services
import slack
import web

fn receive(request: web.Request) -> web.Response {
    found = slack.interaction()
    if !found.ok { return web.error(403, "Invalid interaction") }
    a = found.value
    if a.app != "A10" || a.team != "T10" || a.channel != "C12" || a.action != "review" {
        return web.error(403, "Not allowed")
    }
    if a.kind == "link" && a.value == "" { return web.html(200, "") }
    queued = slack.queueAction(request.database, a, "reviewInvoice")
    if !queued.ok { return web.error(503, "Queue unavailable") }
    return web.html(200, "")
}

fn main() {
    if arg(1) == "--job" {
        if arg(2) != "reviewInvoice" { fail("Unexpected job") }
        data = arg(3)
        if json.getString(data, "user")? == "U11" {
            services.notifyOnce(arg(4), "reviewer", json.getString(data, "value")?, services.jobId())?
        }
        return
    }
    web.send(receive(web.request()))
}
"""


class SlackActions(AuthHarness):
    source = APP

    def environment(self):
        return {**super().environment(), "VELA_SLACK_SIGNING_SECRET": SECRET}

    def send(self, body, status=200, *, stamp=None, signed=None, sig=None, media=FORM, method="POST"):
        stamp = str(int(time.time())) if stamp is None else stamp
        if sig is None:
            sig = signature(body if signed is None else signed, stamp)
        headers = {"Content-Type": media, "X-Slack-Request-Timestamp": stamp, "X-Slack-Signature": sig}
        with closing(HTTPConnection("127.0.0.1", self.port, timeout=10)) as client:
            client.request(method, "/api/slack/interactions?payload=ignored", body, headers)
            reply = client.getresponse()
            raw = reply.read()
            self.assertEqual(reply.status, status, raw[:200])
            if status == 200:
                self.assertEqual(raw, b"")
            for sensitive in (SECRET, sig, "private-token", "example.invalid"):
                if sensitive:
                    self.assertNotIn(sensitive.encode(), raw)

    def jobs(self):
        return [(name, json.loads(data)) for name, data in self.db.execute(
            "SELECT name,payload FROM _vx_jobs ORDER BY id")]

    def work(self):
        with patch.dict(os.environ, {"VELA_ENV": "testing"}, clear=True), redirect_stdout(io.StringIO()):
            result = queue.local_attempt(self.db, self.app, self.database, self.program, False)
        self.assertEqual(result, (True, False))

    def test_verified_click_enqueued_once_even_after_completion(self):
        body = form(PAYLOAD)
        with ThreadPoolExecutor(4) as pool:
            list(pool.map(self.send, [body] * 4))
        self.assertEqual(self.jobs(), [("reviewInvoice", PROJECTED)])
        self.work()
        self.send(body)
        self.assertFalse(self.jobs())
        self.send(form(dict(PAYLOAD, user={"id": "U12"})))
        self.work()
        self.assertEqual(self.db.execute("SELECT message FROM _vx_notifications").fetchall(),
                         [(ACTION["value"],)])

    def test_replay_receipt_rolls_back_if_queue_rejects_job(self):
        body = form(PAYLOAD)
        self.db.execute("CREATE TRIGGER reject BEFORE INSERT ON _vx_jobs BEGIN SELECT RAISE(ABORT,'no'); END")
        self.send(body, 503)
        self.assertFalse(self.jobs())
        self.db.execute("DROP TRIGGER reject")
        self.send(body)
        self.assertEqual(len(self.jobs()), 1)

    def test_silently_skipped_receipt_or_job_cannot_acknowledge_a_new_action(self):
        body = form(PAYLOAD)
        other = form(dict(PAYLOAD, user={"id": "U12"}))
        self.send(body)
        for table in ("_vx_jobs", "_vx_slack_actions"):
            self.db.execute(f"CREATE TRIGGER skip BEFORE INSERT ON {table} BEGIN SELECT RAISE(IGNORE); END")
            self.send(other, 503)
            self.send(body)  # A duplicate still succeeds without inserting either row.
            self.assertEqual(len(self.jobs()), 1)
            self.assertEqual(self.db.execute("SELECT COUNT(*) FROM _vx_slack_actions").fetchone(), (1,))
            self.db.execute("DROP TRIGGER skip")
        self.send(other)
        self.send(other)
        self.assertEqual([data["user"] for _, data in self.jobs()], ["U11", "U12"])

    def test_remote_driver_does_not_fall_back_to_local_jobs(self):
        self.start_worker({**self.environment(), "VELA_QUEUE_DRIVER": "redis"})
        self.send(form(PAYLOAD), 503)
        self.assertFalse(self.jobs())

    def redis_env(self, path, port):
        return {**self.environment(), "VELA_QUEUE_DRIVER": "redis", "VELA_REDIS_NAMESPACE": "demo",
                "VELA_QUEUE": "reviews", "VELA_REDIS_HOST": "127.0.0.1", "VELA_REDIS_PORT": str(port),
                "VELA_REDIS_TLS": "1", "VELA_REDIS_CA": str(path / "ca.pem"),
                "VELA_REDIS_PASSWORD": "only-this-test"}

    def test_redis_requires_explicit_acknowledgment_without_implicit_retries(self):
        from test_redis_cluster import Fault
        with tempfile.TemporaryDirectory(dir=self.app) as path, fixture(Fault) as gateway:
            gateway.context = certificates(Path(path))
            self.start_worker(self.redis_env(Path(path), gateway.server_address[1]))
            for reply, status in ((b"", 503), (b"+OK\r\n", 503), (b"$8\r\naccepted\r\n", 200),
                                  (b"$9\r\nduplicate\r\n", 200)):
                gateway.reply = reply
                self.send(form(PAYLOAD), status)
            self.assertEqual(gateway.commands, [b"AUTH", b"FCALL"] * 4)
        self.assertFalse(self.jobs())

    @unittest.skipUnless(os.getenv("VELA_TEST_REDIS_SERVER"), "set VELA_TEST_REDIS_SERVER for Redis 7+ TLS")
    def test_redis_receipt_shared_across_workers_and_retained_after_completion(self):
        body = form(PAYLOAD)
        with tempfile.TemporaryDirectory(dir=self.app) as path:
            home = Path(path)
            certificates(home)
            with secure_redis(home) as port, patch.dict(os.environ, self.redis_env(home, port), clear=True):
                self.start_worker(dict(os.environ))
                self.send(body, 503)  # Queue functions not installed yet.
                redis.install()
                prefix = redis.namespace()
                receipt = prefix + "slack:A10:T10:C12:U11:review:" + ACTION["action_ts"]
                redis.raw("SET", prefix + "ready", "wrong type")
                self.send(body, 503)
                self.assertEqual(redis.raw("EXISTS", prefix + "state", receipt), "0")
                redis.raw("DEL", prefix + "ready")
                with ThreadPoolExecutor(4) as pool:
                    list(pool.map(self.send, [body] * 4))
                self.assertEqual(json.loads(redis.call("queue:stats")), [{"state": "ready", "count": 1}])
                self.assertTrue(0 < int(redis.raw("TTL", receipt)) <= 601)
                job = json.loads(redis.raw("HGET", prefix + "state", "job:1"))
                self.assertEqual((job["name"], json.loads(job["payload"])), ("reviewInvoice", PROJECTED))
                with redirect_stdout(io.StringIO()):
                    result = distributed.run_attempt(self.app, self.database, self.program, False)
                self.assertEqual(result, (True, False))
                self.assertEqual(self.db.execute("SELECT message FROM _vx_notifications").fetchall(),
                                 [(ACTION["value"],)])
                self.start_worker(dict(os.environ))
                self.send(body)
                self.assertEqual(redis.call("queue:reserve"), "")
                self.start_worker({**os.environ, "VELA_QUEUE": "other"})
                self.send(body)
                with patch.dict(os.environ, VELA_QUEUE="other"):
                    self.assertTrue(redis.call("queue:reserve"))
                self.assertEqual(redis.call("queue:reserve"), "")
        self.assertFalse(self.jobs())
        self.assertFalse(self.db.execute("SELECT 1 FROM sqlite_master WHERE name='_vx_slack_actions'").fetchone())

    def test_sqs_cannot_cover_the_replay_window(self):
        from test_sqs import CONFIG
        with tempfile.TemporaryDirectory(dir=self.app) as path, fixture(JSONGateway) as gateway:
            gateway.context = certificates(Path(path))
            gateway.status, gateway.reply = 200, '{"MessageId":"unexpected"}'
            url = f"https://127.0.0.1:{gateway.server_address[1]}/123456789012/actions"
            for suffix in ("", ".fifo"):
                self.start_worker({**self.environment(), **CONFIG, "VELA_SQS_QUEUE_URL": url + suffix,
                                   "VELA_SQS_GROUP_ID": "reviews", "VELA_SQS_CA": str(Path(path) / "ca.pem")})
                self.send(form(PAYLOAD), 503)
            self.assertFalse(gateway.commands)
        self.assertFalse(self.jobs())

    def test_menus_use_only_the_selection(self):
        for i, (kind, fields, value) in enumerate((
                ("static_select", {"selected_option": {"value": "high"}}, "high"),
                ("overflow", {"selected_option": {"value": "close"}}, "close"),
                ("users_select", {"selected_user": "U12"}, "U12"),
                ("conversations_select", {"selected_conversation": "G12"}, "G12"))):
            action = {"type": kind, "action_id": "review", "action_ts": f"1751234567.{i:06}", **fields}
            self.send(form(dict(PAYLOAD, actions=[action])))
            _, queued = self.jobs()[-1]
            self.assertEqual((queued["kind"], queued["value"]), (kind, value))

    def test_link_callbacks_are_acknowledged_without_queuing_a_job(self):
        link = dict(ACTION, url="https://example.test/42")
        self.send(form(dict(PAYLOAD, actions=[link])), 403)
        del link["value"]
        self.send(form(dict(PAYLOAD, actions=[link])))
        self.send(form(dict(PAYLOAD, actions=[dict(link, url="javascript:invalid")])), 403)
        self.assertFalse(self.jobs())

    def test_raw_body_signature_timestamp_and_method(self):
        body = form(PAYLOAD)
        self.assertIn(b"+", body)
        self.send(body.replace(b"+", b"%20"), 403, signed=body)
        self.send(body, 403, method="PUT")
        self.send(json.dumps({"payload": json.dumps(PAYLOAD)}).encode(), 403, media="application/json")
        for stamp in ("", "01751234567", "123.4", str(int(time.time()) - 360), str(int(time.time()) + 360)):
            self.send(body, 403, stamp=stamp)
        for sig in ("", "v1=" + "a" * 64, "v0=" + "0" * 64, "v0=short"):
            self.send(body, 403, sig=sig)
        self.assertFalse(self.jobs())
        self.send(body)
        self.start_worker(super().environment())
        self.send(body, 403)

    def test_malformed_or_unexpected_actions_are_rejected(self):
        for extra in ({"type": "view_submission"}, {"actions": []}, {"actions": [ACTION, ACTION]},
                      {"api_app_id": "A20"}, {"team": {"id": "T20"}}, {"channel": {"id": "C20"}},
                      {"user": {"id": 42}}, {"user": {"id": "not-an-id"}}):
            self.send(form(dict(PAYLOAD, **extra)), 403)
        for extra in ({"action_id": "mail"}, {"action_ts": "now"}, {"value": None},
                      {"type": "static_select"}, {"type": "unknown"}, {"value": "a" * 2001}):
            self.send(form(dict(PAYLOAD, actions=[dict(ACTION, **extra)])), 403)
        repeated = '{"type":"block_actions",' + json.dumps(PAYLOAD)[1:]
        for bad in ("{}", "[]", "{", repeated):
            self.send(urlencode({"payload": bad}).encode(), 403)
        self.send(form(PAYLOAD) + b"&extra=1", 403)
        self.send(form(PAYLOAD) + b"&payload=x", 400)
        self.assertFalse(self.jobs())


if __name__ == "__main__":
    unittest.main()
