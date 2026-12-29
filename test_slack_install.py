"""Private TLS only. No Slack account or real OAuth code is used."""

from base64 import b64encode
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from service import distributed, redis
from test_auth import AuthHarness, SODIUM
import test_slack_actions as actions
import test_slack_jobs as jobs
from test_notifications import Telnyx as JSONGateway
from test_services import fixture
from test_services_production import certificates, secure_redis

APP = r'''import auth
import json
import slack
import slackApps
import web

fn send(account: string) -> Result {
    route = slackApps.Installation(auth.get("team")?, auth.get("channel")?, auth.get("grant")?)
    if web.query("change") == "team" { route.team = "T99" }
    if web.query("change") == "channel" { route.channel = "C99" }
    return slackApps.post(account, route, slack.header(slack.message("Paid"), "Receipt"))
}

fn handle(r: web.Request) -> web.Response {
    account = "shop1"
    if web.query("other") == "1" { account = "shop2" }
    if r.path == "/start" {
        result = slackApps.authorizeUrl(account)
        if !result.ok { return web.error(403, result.error) }
        return web.data(200, json.quote(result.value))
    }
    if r.path == "/callback" {
        result = slackApps.install(account)
        if !result.ok { return web.error(422, result.error) }
        route = result.value
        if !auth.put("team", route.team) || !auth.put("channel", route.channel) || !auth.put("grant", route.grant) {
            return web.error(500, "storage")
        }
        return web.data(200, json.quote(route.team + ":" + route.channel))
    }
    if r.path == "/send" {
        if !auth.authenticated(r) { return web.error(403, "denied") }
        sent = send(account)
        if !sent.ok { return web.error(422, sent.error) }
        return web.data(200, json.quote(sent.value))
    }
    return auth.dispatch(r)
}

fn main() {
    web.send(handle(web.request()))
}
'''

BOT = "xoxb-synthetic-bot-one"
SECRET = "synthetic-client-secret"
CALLBACK = "https://app.example.test/callback"
INSTALL = {"ok": True, "app_id": "A10", "token_type": "bot", "access_token": BOT, "team": {"id": "T10"},
           "incoming_webhook": {"channel_id": "C12", "url": "sensitive-hook"}}


@unittest.skipUnless(SODIUM, "Slack bot grants require libsodium")
class SlackInstall(AuthHarness):
    source = APP

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.tls = certificates(cls.app)

    def setUp(self):
        server = fixture(JSONGateway)
        self.gateway = server.__enter__()
        self.addCleanup(server.__exit__, None, None, None)
        self.gateway.context = self.tls
        self.gateway.status, self.gateway.reply = 200, json.dumps(INSTALL)
        super().setUp()
        self.session_info = self.register()

    def environment(self):
        return {**super().environment(), "VELA_SLACK_APPS": "1", "VELA_SLACK_APP_ID": "A10",
                "VELA_SLACK_CLIENT_ID": "123.456", "VELA_SLACK_CLIENT_SECRET": SECRET,
                "VELA_SLACK_REDIRECT_URI": CALLBACK, "VELA_SLACK_API_TEST_CA": str(self.app / "ca.pem"),
                "VELA_SLACK_API_TEST_PORT": str(self.gateway.server_address[1])}

    def start(self):
        url = urlsplit(self.request(200, "/start", *self.session_info, {})[1])
        self.assertEqual((url.scheme, url.netloc, url.path), ("https", "slack.com", "/oauth/v2/authorize"))
        query = parse_qs(url.query)
        state, = query.pop("state")
        self.assertRegex(state, "^[0-9a-f]{64}$")
        self.assertEqual(query, {"client_id": ["123.456"], "scope": ["chat:write,incoming-webhook"],
                                 "redirect_uri": [CALLBACK]})
        return f"/callback?code=123.456.abc&state={state}"

    def callback(self, path, status=200):
        value = self.request(status, path, self.session_info[0])[1]
        for secret in (SECRET, BOT, "sensitive-hook", "123.456.abc", "provider-detail"):
            self.assertNotIn(secret, str(value))
        return value

    def test_workspace_binding_encryption_rotation_and_routing(self):
        self.assertEqual(self.callback(self.start()), "T10:C12")
        (request, headers, raw), = self.gateway.commands
        self.assertEqual(request, "POST /api/oauth.v2.access HTTP/1.1")
        self.assertEqual(headers["authorization"], "Basic " + b64encode(("123.456:" + SECRET).encode()).decode())
        self.assertEqual(parse_qs(raw), {"code": ["123.456.abc"], "redirect_uri": [CALLBACK]})
        (grant,), = self.db.execute("SELECT value FROM auth_values WHERE name='grant'")
        self.assertTrue(json.loads(grant).startswith("v1."))
        for secret in (SECRET, BOT, "sensitive-hook"):
            self.assertNotIn(secret, str(self.db.execute("SELECT * FROM auth_values").fetchall()))
        self.gateway.reply = json.dumps({"ok": True, "channel": "C12", "ts": "123.456"})
        for change in ("other=1", "change=channel", "change=team"):
            self.request(422, "/send?" + change, *self.session_info, {})
        self.assertEqual(len(self.gateway.commands), 1)
        self.rotate()
        self.assertEqual(self.request(200, "/send", *self.session_info, {})[1], "123.456")
        request, headers, raw = self.gateway.commands[-1]
        self.assertEqual(request, "POST /api/chat.postMessage HTTP/1.1")
        self.assertEqual(headers["authorization"], "Bearer " + BOT)
        body = json.loads(raw)
        self.assertEqual((body["channel"], body["text"], body["blocks"][0]["type"]), ("C12", "Paid", "header"))
        self.assertFalse(body["mrkdwn"] or body["unfurl_links"] or body["unfurl_media"])
        self.rotate(previous=False)
        self.request(422, "/send", *self.session_info, {})
        self.assertEqual(len(self.gateway.commands), 2)

    def test_csrf_tenant_session_expiry_and_replay(self):
        self.request(403, "/start", *self.session_info)
        self.request(403, "/start", self.session_info[0], data={})
        self.request(403, "/start", *self.session(), {})
        callback = self.start()
        self.request(422, callback, self.session()[0])
        self.callback(callback + "&other=1", 422)
        self.assertFalse(self.gateway.commands)
        self.callback(callback)
        self.callback(callback, 422)
        expired = self.start()
        with self.db:
            self.db.execute("UPDATE auth_oauth_states SET expires=0")
        self.callback(expired, 422)
        self.assertEqual(len(self.gateway.commands), 1)

    def test_rejects_bad_installations_and_consumes_state_before_https(self):
        for invalid in ({"token_type": "user"}, {"app_id": "A99"}, {"team": None}, {"incoming_webhook": {}},
                        {"access_token": "xoxb-private\n"}, {"ok": False, "error": "provider-detail"},
                        {"expires_in": 3600, "refresh_token": "provider-detail"}):
            self.gateway.reply = json.dumps({**INSTALL, **invalid})
            callback = self.start()
            count = len(self.gateway.commands)
            self.callback(callback, 422)
            self.callback(callback, 422)
            self.assertEqual(len(self.gateway.commands), count + 1)
        self.assertFalse(self.db.execute("SELECT 1 FROM auth_values WHERE name='grant'").fetchall())

    def test_wrong_channel_or_unconfirmed_receipt_never_retries(self):
        self.callback(self.start())
        for status, raw in ((200, '{"ok":true,"channel":"C99","ts":"123.456"}'),
                            (200, '{"ok":true,"channel":"C12","ts":"invalid"}'),
                            (200, '{"ok":false,"error":"provider-detail"}'), (302, "provider-detail")):
            self.gateway.status, self.gateway.reply = status, raw
            count = len(self.gateway.commands)
            body = self.request(422, "/send", *self.session_info, {})[1]
            self.assertEqual(body["error"], "Slack post unconfirmed")
            self.assertEqual(len(self.gateway.commands), count + 1)

    def test_disabled_or_untrusted_configuration_stays_offline(self):
        for change in ({"VELA_SLACK_APPS": "0"}, {"VELA_SLACK_API_TEST_CA": ""},
                       {"VELA_SLACK_REDIRECT_URI": "http://example.test/callback"},
                       {"VELA_SLACK_API_TEST_PORT": "0"}, {"VELA_ENV": "local"}):
            self.start_worker({**self.environment(), **change})
            self.request(403, "/start", *self.session_info, {})
        self.assertFalse(self.gateway.commands)


@unittest.skipUnless(os.getenv("VELA_TEST_REDIS_SERVER"), "set VELA_TEST_REDIS_SERVER for Redis 7+ TLS")
class RedisClaims(unittest.TestCase):
    def test_expiry_retry_cancel_and_concurrent_claim(self):
        env = {"VELA_REDIS_NAMESPACE": "demo", "VELA_QUEUE_DRIVER": "redis", "VELA_REDIS_HOST": "127.0.0.1",
               "VELA_REDIS_TLS": "1", "VELA_REDIS_PASSWORD": "only-this-test"}
        with tempfile.TemporaryDirectory() as path:
            home = Path(path)
            certificates(home)
            env["VELA_REDIS_CA"] = str(home / "ca.pem")
            with secure_redis(home) as port, patch.dict(os.environ, {**env, "VELA_REDIS_PORT": port}, clear=True):
                redis.install()
                prefix = redis.namespace()
                keys = [prefix + k for k in ("state", "ready", "reserved", "failed", "schedule", "runs",
                                             "history", "flags")]
                owner, next_owner = "a" * 44, "b" * 44

                def enqueue(receipt, seconds=100):
                    grant = json.dumps({"expires": int(time.time()) + seconds, "sealed": "v1.synthetic"})
                    return redis.raw("FCALL", "vela_queue_v1", 9, *keys, prefix + "slack:" + receipt,
                                     "queue:slack-reply", receipt, "review", "data", grant, key=keys[0])

                def claim(job, owner):
                    return redis.call("queue:slack-claim", job["id"], owner, job["name"], job["attempts"])

                with self.assertRaisesRegex(ValueError, "Invalid Slack grant"):
                    enqueue("expired", -1)
                self.assertEqual(enqueue("one"), "accepted")
                self.assertEqual(enqueue("one"), "duplicate")
                job = json.loads(redis.call("queue:reserve", owner))
                self.assertNotIn("reply", job)
                self.assertNotIn("reply_owner", job)
                self.assertEqual(claim(job, next_owner), "")
                self.assertEqual(claim({**job, "name": "other"}, owner), "")
                redis.raw("ZADD", keys[2], 0, job["id"])
                self.assertEqual(claim(job, owner), "")
                retry = json.loads(redis.call("queue:reserve", next_owner))
                self.assertEqual(retry["attempts"], 2)
                self.assertEqual(claim(job, owner), "")
                with ThreadPoolExecutor(4) as pool:
                    results = list(pool.map(lambda _: claim(retry, next_owner), range(4)))
                result, = [json.loads(raw) for raw in results if raw]
                self.assertEqual((result["sealed"], result["payload"]), ("v1.synthetic", "data"))
                self.assertEqual(enqueue("two"), "accepted")
                job = json.loads(redis.call("queue:reserve", owner))
                redis.call("queue:cancel", job["id"])
                self.assertEqual(claim(job, owner), "")
                self.assertEqual(enqueue("two"), "duplicate")


@unittest.skipUnless(SODIUM and os.getenv("VELA_TEST_REDIS_SERVER"), "requires libsodium and Redis 7+ TLS")
class RedisReplies(AuthHarness):
    source = jobs.APP
    send = jobs.SlackJobs.send
    private = jobs.SlackJobs.private

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.tls = certificates(cls.app)

    def setUp(self):
        server = fixture(jobs.Gateway)
        self.gateway = server.__enter__()
        self.addCleanup(server.__exit__, None, None, None)
        self.gateway.context = self.tls
        self.gateway.status, self.gateway.reply = 200, b"ok"
        server = secure_redis(self.app)
        self.redis_port = server.__enter__()
        self.addCleanup(server.__exit__, None, None, None)
        super().setUp()

    def environment(self):
        return {**super().environment(), "VELA_SLACK_SIGNING_SECRET": actions.SECRET, "VELA_SLACK_RESPONSES": "1",
                "VELA_SLACK_JOB_RESPONSES": "1", "VELA_SLACK_RESPONSE_TEST_PORT": str(self.gateway.server_address[1]),
                "VELA_SLACK_RESPONSE_TEST_CA": str(self.app / "ca.pem"), "VELA_QUEUE_DRIVER": "redis",
                "VELA_REDIS_NAMESPACE": "demo", "VELA_REDIS_HOST": "127.0.0.1", "VELA_REDIS_PORT": self.redis_port,
                "VELA_REDIS_TLS": "1", "VELA_REDIS_CA": str(self.app / "ca.pem"),
                "VELA_REDIS_PASSWORD": "only-this-test"}

    def work(self, failed=False):
        with redirect_stdout(io.StringIO()) as log:
            result = distributed.run_attempt(self.app, self.database, self.program, False)
        self.private(log.getvalue())
        self.assertEqual(result, (True, failed))

    def test_delayed_response_is_private_and_claimed_once(self):
        with patch.dict(os.environ, self.environment(), clear=True):
            self.send(status=422)  # No queue functions yet.
            redis.install()
            self.send("both")
            self.send("both")
            state = redis.namespace() + "state"
            raw = redis.raw("HGET", state, "job:1")
            self.private(raw)
            self.assertTrue(json.loads(raw)["reply"]["sealed"].startswith("v1."))
            self.work()
            self.assertEqual(redis.call("queue:reserve"), "")
            self.send("twice", index=2)
            self.work(failed=True)
            self.assertEqual(len(self.gateway.commands), 2)
            for request, headers, body in self.gateway.commands:
                self.assertEqual(request, f"POST {jobs.PATH} HTTP/1.1")
                self.assertNotIn("authorization", headers)
                self.assertEqual(body["response_type"], "ephemeral")
            self.assertFalse(self.db.execute("SELECT id FROM _vx_jobs").fetchall())

    def test_cancelled_and_changed_jobs_never_reply(self):
        with patch.dict(os.environ, self.environment(), clear=True):
            redis.install()
            self.send()
            redis.call("queue:cancel", "1")
            self.send()
            self.assertEqual(redis.call("queue:reserve"), "")
            self.send(index=2)
            state = redis.namespace() + "state"
            job = json.loads(redis.raw("HGET", state, "job:2"))
            job["payload"] = job["payload"].replace('"reply"', '"update"')
            redis.raw("HSET", state, "job:2", json.dumps(job))
            self.work(failed=True)
            self.assertFalse(self.gateway.commands)
