"""Signed Slack callbacks, local job handoff and worker-side block checks."""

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

from service import delivery, queue, slack
from test_auth import AuthHarness
from test_notifications import Telnyx as JSONGateway
from test_services import HERE, SCRATCH, fixture
from test_services_production import certificates

SECRET = "synthetic-slack-signing-secret-01"
FORM = "application/x-www-form-urlencoded; charset=UTF-8"
ACTION = {"type": "button", "action_id": "review", "value": "Pico + São Miguel & €30",
          "action_ts": "1751234567.000042"}
PAYLOAD = {"type": "block_actions", "api_app_id": "A10", "team": {"id": "T10"},
           "user": {"id": "U11"}, "channel": {"id": "C12"}, "actions": [ACTION],
           "token": "private-token", "response_url": "https://example.invalid/private"}


def form(payload):
    return urlencode({"payload": json.dumps(payload, ensure_ascii=False)}).encode()


def signature(body, timestamp):
    data = b"v0:" + timestamp.encode() + b":" + body
    return "v0=" + hmac.digest(SECRET.encode(), data, "sha256").hex()


class SlackProtocol(unittest.TestCase):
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
        self.assertEqual(self.jobs(), [("reviewInvoice", {
            "app": "A10", "team": "T10", "channel": "C12", "user": "U11", "kind": "button",
            "action": "review", "value": ACTION["value"], "timestamp": ACTION["action_ts"]})])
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

    def test_remote_driver_does_not_fall_back_to_local_jobs(self):
        self.start_worker({**self.environment(), "VELA_QUEUE_DRIVER": "redis"})
        self.send(form(PAYLOAD), 503)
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
