"""OAuth integration with a synthetic loopback provider. Never contacts a vendor."""

from base64 import urlsafe_b64encode
from contextlib import closing
from hashlib import sha256
from html import unescape
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import re
from threading import Thread
import time
import unittest
from urllib.parse import parse_qs, urlencode, urlsplit

from test_auth import ACCOUNT, IDENTITY, AuthHarness
from test_auth_factors import BASE, PASSWORD, totp

OAUTH = "/auth/oauth/custom"


class Provider(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, body, status=200):
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps(body).encode())

    def do_POST(self):
        params = dict((k, v[0]) for k, v in parse_qs(self.rfile.read(int(self.headers["Content-Length"])).decode()).items())
        verifier = params.pop("code_verifier", "")
        self.server.calls.append(self.path)
        challenge = urlsafe_b64encode(sha256(verifier.encode()).digest()).decode().rstrip("=")
        if self.path not in ("/token", "/v2/oauth/token") or self.server.challenges.pop(params.get("code"), None) != challenge:
            self.reply({"error": "invalid_grant"}, 400)
            return
        if params.pop("code") == "redirect":
            self.send_response(307)
            self.send_header("Location", "/sink")
            self.end_headers()
            return
        if params != self.server.expected:
            self.reply({"error": "invalid_client"}, 401)
            return
        self.reply({"access_token": "fixture.secret", "token_type": "Bearer"})

    def do_GET(self):
        self.server.calls.append(self.path)
        if self.path not in ("/userinfo", "/profile/me") or self.headers.get("Authorization") != "Bearer fixture.secret":
            self.reply({}, 401)
            return
        key = "uid" if self.path == "/profile/me" else "sub"
        self.reply({key: self.server.subject, "email": ACCOUNT["email"]})


class OAuth(AuthHarness):
    source = None

    def setUp(self):
        server = self.provider = ThreadingHTTPServer(("127.0.0.1", 0), Provider)
        self.addCleanup(server.server_close)
        server.calls = []
        server.challenges = {}
        server.subject = "fixture-user-1"
        self.origin = f"http://127.0.0.1:{server.server_port}"
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        super().setUp()
        self.callback = f"http://127.0.0.1:{self.port}{OAUTH}/callback"
        server.expected = {"client_id": "test-client", "client_secret": "local:secret&=+",
                           "redirect_uri": self.callback, "grant_type": "authorization_code"}

    def environment(self):
        env = dict(super().environment(), VELA_OAUTH_CUSTOM_URL=self.origin,
                    VELA_OAUTH_CUSTOM_CLIENT_ID="test-client",
                   VELA_OAUTH_CUSTOM_CLIENT_SECRET="local:secret&=+")
        if "signup" in self._testMethodName:
            env["VELA_OAUTH_REGISTRATION"] = "1"
        if "closed" in self._testMethodName:
            env["VELA_REGISTRATION"] = "0"
        if "extension" in self._testMethodName:
            env.update(VELA_OAUTH_PROVIDERS="campus", VELA_OAUTH_CAMPUS_URL=self.origin,
                       VELA_OAUTH_CAMPUS_CLIENT_ID="test-client",
                       VELA_OAUTH_CAMPUS_CLIENT_SECRET="local:secret&=+",
                       VELA_OAUTH_CAMPUS_AUTHORIZE_PATH="/v2/authorize",
                       VELA_OAUTH_CAMPUS_TOKEN_PATH="/v2/oauth/token",
                       VELA_OAUTH_CAMPUS_PROFILE_PATH="/profile/me",
                       VELA_OAUTH_CAMPUS_SCOPE="profile:read", VELA_OAUTH_CAMPUS_SUBJECT="uid")
        return env

    def start(self, session, action="start", code="fake+authorization", email=None):
        fields = {"email": email} if email else PASSWORD if action == "link" else {}
        _, result = self.request(200, f"{OAUTH}/{action}", *session, fields)
        uri = urlsplit(result["url"])
        self.assertEqual(f"{uri.scheme}://{uri.netloc}{uri.path}", self.origin + "/authorize")
        fields = {k: v[0] for k, v in parse_qs(uri.query).items()}
        self.assertEqual(fields["redirect_uri"], self.callback)
        self.assertEqual(fields["client_id"], "test-client")
        self.assertEqual(fields["response_type"], "code")
        self.assertEqual(fields["code_challenge_method"], "S256")
        self.assertRegex(fields["code_challenge"], r"^[A-Za-z0-9_-]{43}$")
        self.assertRegex(fields["state"], r"^[0-9a-f]{64}$")
        self.assertNotIn("client_secret", fields)
        self.provider.challenges[code] = fields["code_challenge"]
        return OAUTH + "/callback?" + urlencode({"state": fields["state"], "code": code})

    def link(self, session):
        redirect = self.start(session, "link")
        signed, body = self.request(200, redirect, session[0])
        self.assertEqual(body, {"linked": True})
        self.assertNotEqual(session[0], signed)
        self.assertEqual(self.provider.calls[-2:], ["/token", "/userinfo"])
        return self.session(signed)

    def test_registration_requires_explicit_opt_in(self):
        self.request(403, OAUTH + "/enroll", *self.session(), ACCOUNT)
        self.assertFalse(self.provider.calls)

    def test_signup_registration_closed(self):
        self.request(403, OAUTH + "/enroll", *self.session(), ACCOUNT)
        self.assertFalse(self.provider.calls)

    def enroll(self, email):
        guest = self.session()
        target = self.start(guest, "enroll", email=email)
        incoming, result = self.request(202, target, guest[0])
        self.assertEqual(result, {"enrollment": True})
        self.assertNotEqual(incoming, guest[0])
        self.request(401, "/auth/me", incoming)
        return self.session(incoming)

    def test_signup_no_email_merge_or_subject_takeover(self):
        self.register()
        pending = self.enroll(ACCOUNT["email"])
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM _vx_mail").fetchone()[0], 0)
        confirm = "/auth/oauth/confirm"
        self.request(422, confirm, *pending, dict(PASSWORD, token="0" * 64))
        address = "new@example.org"
        pending = self.enroll(address)
        recipient, message = self.db.execute("SELECT recipient,body FROM _vx_mail").fetchone()
        self.assertEqual(recipient, address)
        code = message.splitlines()[-1]
        stored, = self.db.execute("SELECT digest FROM auth_signup").fetchone()
        self.assertEqual(stored, sha256(code.encode()).digest())
        body = dict(PASSWORD, token=code)
        self.request(422, confirm, *self.session(), body)
        self.request(403, confirm, pending[0], data=body)
        self.request(422, confirm, *pending, dict(body, password="short"))
        signed, _ = self.request(201, confirm, *pending, body)
        self.request(403, confirm, *pending, body)
        self.assertEqual(self.request(200, "/auth/me", signed)[1], {"id": 2, "email": address})
        self.assertEqual(self.request(200, "/auth/email/status", signed)[1], {"verified": True})
        self.enroll("another@example.org")
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM _vx_mail").fetchone()[0], 1)
        guest = self.session()
        login, _ = self.request(200, self.start(guest), guest[0])
        self.assertEqual(self.request(200, "/auth/me", login)[1]["id"], 2)

    def test_signup_expiration_and_racing_local_registration(self):
        confirm = "/auth/oauth/confirm"
        for attempt in ("expired", "reused"):
            pending = self.enroll(ACCOUNT["email"])
            message, = self.db.execute("SELECT body FROM _vx_mail ORDER BY id DESC LIMIT 1").fetchone()
            if attempt == "expired":
                with self.db:
                    self.db.execute("UPDATE auth_signup SET expires=0")
            else:
                self.register()
            self.request(422, confirm, *pending, dict(PASSWORD, token=message.splitlines()[-1]))
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM auth_identities").fetchone()[0], 0)

    def page(self, status, path, cookie, fields=None):
        headers = {"Accept": "text/html", "Cookie": cookie}
        if fields:
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        with closing(HTTPConnection("127.0.0.1", self.port, timeout=10)) as client:
            client.request("POST" if fields else "GET", path, urlencode(fields) if fields else None, headers)
            reply = client.getresponse()
            body = reply.read().decode()
            self.assertEqual(reply.status, status, body[:160])
            cookie = reply.getheader("Set-Cookie", "").split(";")[0] or cookie
            return cookie, reply.getheader("Location") or body

    def test_signup_browser_extension(self):
        guest, csrf = self.session()
        _, registration = self.page(200, "/account/register", guest)
        self.assertIn("Register with Campus", registration)
        _, page = self.page(200, "/account/oauth/campus/enroll", guest,
                            {"email": "new@example.org", "_token": csrf})
        target = unescape(re.search('rel="noreferrer" href="([^"]+)"', page)[1])
        self.assertTrue(target.startswith(self.origin + "/v2/authorize?"))
        fields = parse_qs(urlsplit(target).query)
        self.assertEqual(fields["scope"], ["profile:read"])
        self.assertNotIn("client_secret", fields)
        self.provider.challenges["local-code"] = fields["code_challenge"][0]
        self.provider.expected["redirect_uri"] = self.callback.replace("/custom/", "/campus/")
        query = urlencode({"code": "local-code", "state": fields["state"][0]})
        self.request(403, "/auth/oauth/custom/callback?" + query, guest)
        pending, redirect = self.page(303, "/auth/oauth/campus/callback?" + query, guest)
        self.assertEqual(redirect, "/account/enroll")
        self.assertEqual(self.provider.calls, ["/v2/oauth/token", "/profile/me"])
        _, finish = self.page(200, redirect, pending)
        self.assertIn("Finish registration", finish)
        message, = self.db.execute("SELECT body FROM _vx_mail").fetchone()
        form = dict(PASSWORD, confirmation=PASSWORD["password"], token=message.splitlines()[-1],
                    _token=self.session(pending)[1])
        signed, redirect = self.page(303, "/account/enroll", pending, form)
        self.assertEqual(redirect, "/account/security")
        _, settings = self.page(200, redirect, signed)
        self.assertIn("Disconnect Campus", settings)
        self.assertIn("Connect Custom", settings)
        self.assertNotIn("local:secret", settings)

    def test_explicit_link_only_and_unlink(self):
        session = self.register()
        self.request(404, "/auth/oauth/github/start", *session, {})
        self.request(403, OAUTH + "/link", session[0], data=PASSWORD)
        self.request(401, OAUTH + "/link", *session, {"password": "wrong"})
        self.request(409, OAUTH + "/start", *session, {})
        guest = self.session()
        self.request(401, self.start(guest), guest[0])
        linked = self.link(session)
        signed, _ = self.request(200, self.start(guest), guest[0])
        self.assertEqual(self.request(200, "/auth/me", signed)[1], IDENTITY)
        self.provider.subject = "other"
        guest = self.session()
        self.request(401, self.start(guest), guest[0])
        self.request(200, OAUTH + "/unlink", *linked, PASSWORD)
        self.request(401, "/auth/me", signed)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM auth_identities").fetchone(), (0,))

    def test_state_binding_expiry_replay_and_refused_redirect(self):
        session = self.register()
        redirect = self.start(session, "link")
        self.request(403, redirect, self.session()[0])
        self.request(403, redirect + "&error=denied", self.session()[0])
        self.assertEqual(self.provider.calls, [])
        with self.db:
            self.db.execute("UPDATE auth_oauth_states SET expires=0")
        self.request(403, redirect, session[0])
        self.assertEqual(self.provider.calls, [])
        redirect = self.start(session, "link", "redirect")
        self.request(502, redirect, session[0])
        self.request(403, redirect, session[0])
        self.assertEqual(self.provider.calls, ["/token"])
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM auth_identities").fetchone(), (0,))

    def test_two_factor_is_still_required(self):
        session = self.link(self.register())
        _, setup = self.request(200, BASE + "/enroll", *session, PASSWORD)
        code = totp(setup["secret"], int(time.time()) // 30)
        _, codes = self.request(200, BASE + "/confirm", *session, {"code": code})
        guest = self.session()
        pending, result = self.request(202, self.start(guest), guest[0])
        self.assertEqual(result, {"two_factor": True})
        self.request(401, "/auth/me", pending)
        signed, _ = self.request(200, BASE + "/challenge", *self.session(pending), {"code": codes["recovery_codes"][0]})
        self.assertEqual(self.request(200, "/auth/me", signed)[1], IDENTITY)


if __name__ == "__main__":
    unittest.main()
