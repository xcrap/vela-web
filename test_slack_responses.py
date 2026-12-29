"""Verified Slack action replies over private TLS. No live workspace or bot."""

from contextlib import closing
from http.client import HTTPConnection
import json
import time
import unittest

from test_auth import AuthHarness
from test_services import Relay, fixture
from test_services_production import certificates
from test_slack_actions import ACTION, FORM, PAYLOAD, SECRET, form, signature

PATH = "/actions/A10/123456789012/private-response-token"
URL = "https://hooks.slack.com" + PATH
TEXT = 'Pico "reviewed" €30 <!channel>'

APP = r"""import slack
import testing
import web

fn respond(a: slack.Interaction) -> Result {
    m = slack.message("Pico \"reviewed\" €30 <!channel>")
    if a.value == "update" { return slack.update(a, slack.section(m, "Reviewed")) }
    if a.value == "delete" { return slack.delete(a) }
    if a.value == "bad" { return slack.reply(a, slack.message("")) }
    if a.value == "changed" {
        other = a
        other.user = "U999"
        return slack.reply(other, m)
    }
    if a.value == "fake" {
        testing.fake("notification")?
        slack.reply(a, m)?
        return testing.recorded("notification", "slack.reply")
    }
    if a.value == "prevent" { testing.preventStrayRequests()? }
    if a.value == "twice" { slack.reply(a, m)? }
    return slack.reply(a, m)
}

fn receive() -> web.Response {
    found = slack.interaction()
    if !found.ok { return web.error(403, "Invalid action") }
    a = found.value
    if a.app != "A10" || a.team != "T10" || a.user != "U11" || a.channel != "C12" ||
        a.action != "review" || a.kind != "button" { return web.error(403, "Denied") }
    result = respond(a)
    if !result.ok { return web.error(422, result.error) }
    if a.value == "fake" { return web.data(200, result.value) }
    return web.html(200, "")
}

fn main() {
    web.send(receive())
}
"""


class Gateway(Relay):
    def handle(self):
        request = self.rfile.readline().decode().strip()
        headers = {}
        for line in self.rfile:
            if line == b"\r\n":
                break
            name, value = line.decode().split(":", 1)
            headers[name.lower()] = value.strip()
        data = self.rfile.read(int(headers["content-length"]))
        self.server.commands.append((request, headers, json.loads(data)))
        body = self.server.reply
        self.wfile.write(b"HTTP/1.1 %d Test\r\nLocation: /redirect\r\nContent-Length: %d\r\n\r\n%s"
                         % (self.server.status, len(body), body))


class SlackResponses(AuthHarness):
    source = APP

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.tls = certificates(cls.app)

    def setUp(self):
        server = fixture(Gateway)
        self.gateway = server.__enter__()
        self.addCleanup(server.__exit__, None, None, None)
        self.gateway.context = self.tls
        self.gateway.status, self.gateway.reply = 200, b"ok"
        super().setUp()

    def environment(self):
        return {**super().environment(), "VELA_SLACK_SIGNING_SECRET": SECRET, "VELA_SLACK_RESPONSES": "1",
                "VELA_SLACK_RESPONSE_TEST_PORT": str(self.gateway.server_address[1]),
                "VELA_SLACK_RESPONSE_TEST_CA": str(self.app / "ca.pem"),
                "VELA_SLACK_BOT_TOKEN": "synthetic-bot", "VELA_HTTP_TOKEN": "other-token"}

    def send(self, operation, status=200, *, url=URL, signed=True, user="U11"):
        stamp = str(int(time.time()))
        body = form(dict(PAYLOAD, user={"id": user}, response_url=url, actions=[dict(ACTION, value=operation)]))
        headers = {"Content-Type": FORM, "Cookie": "x=browser-token", "Authorization": "Bearer browser-token",
                   "X-Slack-Request-Timestamp": stamp,
                   "X-Slack-Signature": signature(body if signed else b"other", stamp)}
        with closing(HTTPConnection("127.0.0.1", self.port, timeout=10)) as client:
            client.request("POST", "/api/slack/interactions?response_url=ignored", body, headers)
            reply = client.getresponse()
            raw = reply.read()
            self.assertEqual(reply.status, status, raw[:200])
            for value in (SECRET, "private-response-token", "synthetic-bot", "hooks.slack.com",
                          "provider-detail", "private-token", "browser-token", "other-token"):
                self.assertNotIn(value.encode(), raw)
            if status == 200 and operation != "fake":
                self.assertEqual(raw, b"")
            return raw

    def test_ephemeral_reply_replacement_and_delete(self):
        for operation in ("reply", "update", "delete"):
            self.send(operation)
        for request, headers, _ in self.gateway.commands:
            self.assertEqual(request, f"POST {PATH} HTTP/1.1")
            self.assertEqual(headers["content-type"], "application/json")
            for field in ("authorization", "cookie", "x-slack-signature", "traceparent"):
                self.assertNotIn(field, headers)
        reply, update, delete = [item[2] for item in self.gateway.commands]
        common = {"text": TEXT, "mrkdwn": False, "unfurl_links": False, "unfurl_media": False}
        self.assertEqual(reply, dict(common, response_type="ephemeral", replace_original=False))
        block = {"type": "section", "text": {"type": "plain_text", "text": "Reviewed"}}
        self.assertEqual(update, dict(common, replace_original=True, blocks=[block]))
        self.assertEqual(delete, {"delete_original": True})
        for table in ("_vx_jobs", "_vx_mail"):
            self.assertEqual(self.db.execute("SELECT COUNT(*) FROM " + table).fetchone(), (0,))

    def test_only_the_active_signed_action_may_respond(self):
        self.send("reply", 403, signed=False)
        self.send("reply", 403, user="U12")
        for operation in ("changed", "bad", "prevent"):
            self.send(operation, 422)
        self.assertFalse(self.gateway.commands)
        self.send("twice", 422)
        self.assertEqual(len(self.gateway.commands), 1)

    def test_requires_opt_in_and_explicit_test_destination(self):
        for key in ("VELA_SLACK_RESPONSES", "VELA_SLACK_RESPONSE_TEST_PORT", "VELA_SLACK_RESPONSE_TEST_CA"):
            env = self.environment()
            del env[key]
            self.start_worker(env)
            self.send("reply", 422)
        self.assertFalse(self.gateway.commands)

    def test_rejects_noncanonical_response_urls_and_other_apps(self):
        for url in (None, "", 42, "http://hooks.slack.com" + PATH, "https://127.0.0.1" + PATH,
                    "https://hooks.slack.com.example.invalid" + PATH, "https://user@hooks.slack.com" + PATH,
                    "https://hooks.slack.com:443" + PATH, URL + "#fragment", URL + "?query", URL + "/..",
                    URL.replace("/actions/", "/services/"), URL.replace("A10", "A20"),
                    URL.replace("A10", "T20"), URL.replace("A10", "A10%2F..")):
            with self.subTest(url=url):
                self.send("reply", 422, url=url)
        self.assertFalse(self.gateway.commands)

    def test_provider_errors_are_private_and_not_retried(self):
        for code, reply in ((307, b"ok"), (500, b"provider-detail"), (200, b"provider-detail"),
                            (200, b"x" * 2048)):
            self.gateway.status, self.gateway.reply = code, reply
            self.send("reply", 422)
        self.assertEqual(len(self.gateway.commands), 4)

    def test_notification_fake_records_only_operation_and_message(self):
        record, = json.loads(self.send("fake"))
        self.assertEqual((record["name"], record["target"]), ("slack.reply", ""))
        self.assertEqual(json.loads(record["payload"])["text"], TEXT)
        self.assertFalse(self.gateway.commands)


if __name__ == "__main__":
    unittest.main()
