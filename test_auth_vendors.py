"""Built-in GitLab, Discord and LinkedIn mappings against a synthetic loopback fixture.

The fixture mirrors each vendor's paths, token reply and profile shape. It never contacts a vendor."""

from base64 import urlsafe_b64encode
from contextlib import closing
from hashlib import sha256
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from secrets import token_hex
from threading import Thread
import unittest
from urllib.parse import parse_qs, urlencode, urlsplit

from test_auth import IDENTITY, AuthHarness
from test_auth_factors import PASSWORD

SECRET = "local:secret&=+"
VENDORS = {
    "gitlab": {"label": "GitLab", "authorize": "/oauth/authorize", "token": "/oauth/token",
               "profile": "/api/v4/user", "scope": "read_user", "pkce": True, "field": "id",
               "body": {"id": 4242, "username": "fixture-user", "state": "active"}, "stored": "4242"},
    "discord": {"label": "Discord", "authorize": "/oauth2/authorize", "token": "/api/v10/oauth2/token",
                "profile": "/api/v10/users/@me", "scope": "identify", "pkce": True, "field": "id",
                "body": {"id": "80351110224678912", "username": "fixture"}, "stored": "80351110224678912"},
    "linkedin": {"label": "LinkedIn", "authorize": "/oauth/v2/authorization", "token": "/oauth/v2/accessToken",
                 "profile": "/v2/userinfo", "scope": "openid profile", "pkce": False, "field": "sub",
                 "body": {"sub": "782bbtaQ", "name": "Fixture User", "email_verified": True}, "stored": "782bbtaQ"},
}
TOKENS = {spec["token"]: name for name, spec in VENDORS.items()}
PROFILES = {spec["profile"]: name for name, spec in VENDORS.items()}


class Fixture(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, body, status=200):
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        server = self.server
        server.calls.append(self.path)
        body = self.rfile.read(int(self.headers.get("Content-Length", 0))).decode()
        params = {k: v[0] for k, v in parse_qs(body).items()}
        name = TOKENS.get(self.path)
        grant = server.grants.pop(params.pop("code", None), None)
        verifier = params.pop("code_verifier", None)
        proof = None if verifier is None else urlsafe_b64encode(sha256(verifier.encode()).digest()).decode().rstrip("=")
        expected = {"grant_type": "authorization_code", "client_id": f"{name}-client", "client_secret": SECRET,
                    "redirect_uri": f"http://127.0.0.1:{server.port}/auth/oauth/{name}/callback"}
        if not name or grant != (name, proof) or params != expected:
            self.reply({"error": "invalid_grant"}, 400)
            return
        reply = {"access_token": name + ".fixture-token", "token_type": "Bearer", "expires_in": 3600}
        if name == "linkedin":
            reply["id_token"] = "unverified.header.ignored"
        self.reply(reply)

    def do_GET(self):
        self.server.calls.append(self.path)
        name = PROFILES.get(self.path)
        if not name or self.headers.get("Authorization") != f"Bearer {name}.fixture-token":
            self.reply({"message": "401 Unauthorized"}, 401)
            return
        self.reply(self.server.profiles[name])


class Vendors(AuthHarness):
    source = None

    def setUp(self):
        server = self.fixture = ThreadingHTTPServer(("127.0.0.1", 0), Fixture)
        self.addCleanup(server.server_close)
        server.calls, server.grants = [], {}
        server.profiles = {name: dict(spec["body"]) for name, spec in VENDORS.items()}
        self.origin = f"http://127.0.0.1:{server.server_port}"
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        super().setUp()
        server.port = self.port

    def environment(self):
        env = super().environment()
        for name in VENDORS:
            prefix = "VELA_OAUTH_" + name.upper()
            env.update({prefix + "_URL": self.origin, prefix + "_CLIENT_ID": name + "-client",
                        prefix + "_CLIENT_SECRET": SECRET})
        if "named" in self._testMethodName:
            env.update(VELA_OAUTH_PROVIDERS="gitlab", VELA_OAUTH_GITLAB_AUTHORIZE_PATH="/managed/authorize",
                       VELA_OAUTH_GITLAB_TOKEN_PATH="/oauth/token", VELA_OAUTH_GITLAB_PROFILE_PATH="/api/v4/user",
                       VELA_OAUTH_GITLAB_SUBJECT="username", VELA_OAUTH_GITLAB_SCOPE="read_user openid")
        if "relocated" in self._testMethodName:
            env["VELA_OAUTH_DISCORD_URL"] = "https://discord.example.org"
        return env

    def start(self, name, session, action="start", **override):
        spec = dict(VENDORS[name], **override)
        _, result = self.request(200, f"/auth/oauth/{name}/{action}", *session, PASSWORD if action == "link" else {})
        uri = urlsplit(result["url"])
        self.assertEqual(f"{uri.scheme}://{uri.netloc}{uri.path}", self.origin + spec["authorize"])
        fields = {k: v[0] for k, v in parse_qs(uri.query).items()}
        state = fields.pop("state")
        self.assertRegex(state, r"^[0-9a-f]{64}$")
        challenge = fields.pop("code_challenge", None)
        if spec["pkce"]:
            self.assertRegex(challenge or "", r"^[A-Za-z0-9_-]{43}$")
            self.assertEqual(fields.pop("code_challenge_method"), "S256")
        else:
            self.assertIsNone(challenge)
        callback = f"http://127.0.0.1:{self.port}/auth/oauth/{name}/callback"
        self.assertEqual(fields, {"response_type": "code", "client_id": name + "-client",
                                  "redirect_uri": callback, "scope": spec["scope"]})
        code = token_hex(8)
        self.fixture.grants[code] = (name, challenge)
        return f"/auth/oauth/{name}/callback?" + urlencode({"state": state, "code": code})

    def page(self, cookie, path):
        with closing(HTTPConnection("127.0.0.1", self.port, timeout=10)) as client:
            client.request("GET", path, headers={"Accept": "text/html", "Cookie": cookie})
            reply = client.getresponse()
            body = reply.read().decode()
            self.assertEqual(reply.status, 200, body[:160])
            return body

    def identities(self):
        return self.db.execute("SELECT provider,subject,user_id FROM auth_identities ORDER BY provider").fetchall()

    def test_link_and_sign_in_with_each_vendor(self):
        session = self.register()
        settings = self.page(session[0], "/account/security")
        for spec in VENDORS.values():
            self.assertIn("Connect " + spec["label"], settings)
        self.assertNotIn("local:secret", settings)
        for name, spec in VENDORS.items():
            del self.fixture.calls[:]
            signed, body = self.request(200, self.start(name, session, "link"), session[0])
            self.assertEqual(body, {"linked": True})
            self.assertEqual(self.fixture.calls, [spec["token"], spec["profile"]])
            session = self.session(signed)
        self.assertEqual(self.identities(), sorted((name, spec["stored"], 1) for name, spec in VENDORS.items()))
        for name in VENDORS:
            guest = self.session()
            signed, _ = self.request(200, self.start(name, guest), guest[0])
            self.assertEqual(self.request(200, "/auth/me", signed)[1], IDENTITY)
        settings = self.page(signed, "/account/security")
        for spec in VENDORS.values():
            self.assertIn("Disconnect " + spec["label"], settings)

    def test_subjects_keep_each_vendor_type(self):
        session = self.register()
        for name in ("gitlab", "discord"):
            signed, _ = self.request(200, self.start(name, session, "link"), session[0])
            session = self.session(signed)
        wrong = {"gitlab": ["4242", 4242.5, True, 0, -4242, 2 ** 53, 2 ** 64, None],
                 "discord": [80351110224678912, "080351110224678912", "8035111022467891x", "", None],
                 "linkedin": [782, "", "two words", "x" * 256, None]}
        for name, values in wrong.items():
            field = VENDORS[name]["field"]
            for value in values:
                profile = dict(VENDORS[name]["body"])
                if value is None:
                    del profile[field]
                else:
                    profile[field] = value
                self.fixture.profiles[name] = profile
                guest = self.session()
                self.request(502, self.start(name, guest), guest[0])
        self.fixture.profiles["linkedin"] = dict(VENDORS["linkedin"]["body"])
        guest = self.session()
        self.request(401, self.start("linkedin", guest), guest[0])
        self.assertEqual(self.identities(), [("discord", "80351110224678912", 1), ("gitlab", "4242", 1)])

    def test_named_gitlab_keeps_configured_endpoints(self):
        session = self.register()
        redirect = self.start("gitlab", session, "link", authorize="/managed/authorize", scope="read_user openid")
        signed, body = self.request(200, redirect, session[0])
        self.assertEqual(body, {"linked": True})
        self.assertEqual(self.identities(), [("gitlab:" + self.origin, "fixture-user", 1)])
        guest = self.session()
        signed, _ = self.request(200, self.start("gitlab", guest, authorize="/managed/authorize",
                                                 scope="read_user openid"), guest[0])
        self.assertEqual(self.request(200, "/auth/me", signed)[1], IDENTITY)

    def test_relocated_vendor_is_disabled(self):
        self.request(404, "/auth/oauth/discord/start", *self.session(), {})
        self.start_worker(dict(self.environment(), VELA_ENV="development"))
        for name in VENDORS:
            self.request(404, f"/auth/oauth/{name}/start", *self.session(), {})
        self.assertEqual(self.fixture.calls, [])


if __name__ == "__main__":
    unittest.main()
