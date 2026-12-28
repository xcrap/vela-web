"""Built-in and configured provider mappings against synthetic loopback fixtures.

Plain fixtures mirror the GitHub, GitLab, Bitbucket, Discord and LinkedIn paths, token replies and profile shapes.
A disposable private CA signs the GitHub Enterprise and OpenID fixtures. Nothing contacts a vendor."""

from base64 import b64decode, urlsafe_b64encode
from contextlib import closing
from hashlib import sha256
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from secrets import token_hex
import sys
from threading import Event, Thread
import time
import unittest
from urllib.parse import parse_qs, unquote_plus, urlencode, urlsplit

from test_auth import IDENTITY, AuthHarness
from test_auth_factors import PASSWORD
from test_services_production import certificates

SECRET = "local:secret&=+"
ADDRESS = "fixture@example.org"
UUID = "{3e7c4e8a-5b1f-4c2e-9d6a-0f1e2d3c4b5a}"
REALM = "/realms/staff"
OIDC = "/protocol/openid-connect"
VENDORS = {
    "github": {"label": "GitHub", "authorize": "/login/oauth/authorize", "token": "/login/oauth/access_token",
               "profile": "/user", "emails": "/user/emails", "scope": "read:user", "mail": "user:email",
               "pkce": True, "field": "id", "body": {"id": 4242, "login": "fixture", "email": "public@example.org"},
               "stored": "4242"},
    "github_enterprise": {"label": "GitHub Enterprise", "tls": True, "authorize": "/login/oauth/authorize",
                          "token": "/login/oauth/access_token", "profile": "/api/v3/user",
                          "emails": "/api/v3/user/emails", "scope": "read:user", "mail": "user:email", "pkce": True,
                          "field": "id", "body": {"id": 4242, "login": "fixture"}, "stored": "4242",
                          "namespace": "github:{tls}/api/v3"},
    "gitlab": {"label": "GitLab", "authorize": "/oauth/authorize", "token": "/oauth/token",
               "profile": "/api/v4/user", "scope": "read_user", "pkce": True, "field": "id",
               "body": {"id": 4242, "username": "fixture-user", "state": "active"}, "stored": "4242"},
    "bitbucket": {"label": "Bitbucket", "authorize": "/site/oauth2/authorize", "token": "/site/oauth2/access_token",
                  "profile": "/2.0/user", "emails": "/2.0/user/emails", "scope": "account", "mail": "email",
                  "pkce": True, "basic": True, "field": "uuid",
                  "body": {"uuid": UUID, "account_id": "557058:fixture", "nickname": "fixture"}, "stored": UUID},
    "discord": {"label": "Discord", "authorize": "/oauth2/authorize", "token": "/api/v10/oauth2/token",
                "profile": "/api/v10/users/@me", "scope": "identify", "pkce": True, "field": "id",
                "body": {"id": "80351110224678912", "username": "fixture"}, "stored": "80351110224678912"},
    "linkedin": {"label": "LinkedIn", "authorize": "/oauth/v2/authorization", "token": "/oauth/v2/accessToken",
                 "profile": "/v2/userinfo", "scope": "openid profile", "pkce": False, "field": "sub",
                 "body": {"sub": "782bbtaQ", "name": "Fixture User", "email_verified": True}, "stored": "782bbtaQ"},
    "workforce": {"label": "Workforce", "tls": True, "authorize": REALM + OIDC + "/auth",
                  "token": REALM + OIDC + "/token", "profile": REALM + OIDC + "/userinfo", "scope": "openid profile",
                  "mail": "email", "pkce": True, "basic": True, "field": "sub",
                  "body": {"sub": "f:6c1d:staff-7", "email": "Fixture@Example.org", "email_verified": True},
                  "stored": "f:6c1d:staff-7", "namespace": "workforce:{tls}" + REALM},
}
EMAILS = {
    "github": [{"email": "other@example.org", "primary": False, "verified": True, "visibility": None},
               {"email": "Fixture@Example.org", "primary": True, "verified": True, "visibility": "private"}],
    "bitbucket": {"pagelen": 10, "page": 1, "size": 2, "values": [
        {"type": "email", "email": "other@example.org", "is_primary": False, "is_confirmed": True},
        {"type": "email", "email": "Fixture@Example.org", "is_primary": True, "is_confirmed": True}]},
}
EMAILS["github_enterprise"] = EMAILS["github"]


def routes(secure):
    return {spec[kind]: (kind, name) for name, spec in VENDORS.items() if spec.get("tls", False) == secure
            for kind in ("token", "profile", "emails") if kind in spec}


def basic(header):
    scheme, _, value = (header or "").partition(" ")
    try:
        user, _, password = b64decode(value, validate=True).decode().partition(":")
    except ValueError:
        return None
    return scheme, unquote_plus(user), unquote_plus(password)


class Server(ThreadingHTTPServer):
    # A client that rejects the certificate or gives up closes the socket mid-exchange.
    def handle_error(self, request, address):
        if not isinstance(sys.exc_info()[1], OSError):
            super().handle_error(request, address)


class Fixture(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def setup(self):
        if self.server.context:
            self.request.settimeout(5)
            self.request = self.server.context.wrap_socket(self.request, server_side=True)
        super().setup()

    def finish(self):
        try:
            super().finish()
        finally:
            self.request.close()

    def reply(self, body, status=200):
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        case = self.server.case
        case.calls.append(self.path)
        if case.stall:
            case.release.wait(10)
            return
        kind, name = self.server.routes.get(self.path, (None, None))
        body = self.rfile.read(int(self.headers.get("Content-Length", 0))).decode()
        params = {k: v[0] for k, v in parse_qs(body).items()}
        grant = case.grants.pop(params.pop("code", None), None)
        verifier = params.pop("code_verifier", None)
        proof = None if verifier is None else urlsafe_b64encode(sha256(verifier.encode()).digest()).decode().rstrip("=")
        expected = {"grant_type": "authorization_code",
                    "redirect_uri": f"http://127.0.0.1:{case.port}/auth/oauth/{name}/callback"}
        client = self.headers.get("Authorization")
        if VENDORS.get(name, {}).get("basic"):
            client = basic(client) == ("Basic", f"{name}-client", SECRET)
        else:
            client = client is None
            expected.update(client_id=f"{name}-client", client_secret=SECRET)
        if kind != "token" or not client or grant != (name, proof) or params != expected:
            self.reply({"error": "invalid_grant"}, 400)
            return
        reply = {"access_token": name + ".fixture-token", "token_type": "bearer" if name == "bitbucket" else "Bearer",
                 "expires_in": 3600}
        if name in ("linkedin", "workforce"):
            reply["id_token"] = "unverified.header.ignored"
        self.reply(reply)

    def do_GET(self):
        case = self.server.case
        case.calls.append(self.path)
        kind, name = self.server.routes.get(self.path, (None, None))
        if kind not in ("profile", "emails") or self.headers.get("Authorization") != f"Bearer {name}.fixture-token":
            self.reply({"message": "401 Unauthorized"}, 401)
            return
        self.reply(case.profiles[name] if kind == "profile" else case.emails[name])


class Vendors(AuthHarness):
    source = None

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        for name in ("trusted", "rogue"):
            (cls.app / name).mkdir()
        cls.tls = certificates(cls.app / "trusted")
        certificates(cls.app / "rogue")
        cls.ca = str(cls.app / "trusted/ca.pem")

    def serve(self, context):
        server = Server(("127.0.0.1", 0), Fixture)
        server.case, server.context, server.routes = self, context, routes(context is not None)
        self.addCleanup(server.server_close)
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        return f"{'https' if context else 'http'}://127.0.0.1:{server.server_port}"

    def setUp(self):
        self.calls, self.grants, self.stall, self.release = [], {}, False, Event()
        self.profiles = {name: dict(spec["body"]) for name, spec in VENDORS.items()}
        self.emails = json.loads(json.dumps(EMAILS))
        self.origin, self.secure = self.serve(None), self.serve(self.tls)
        self.addCleanup(self.release.set)
        super().setUp()

    def oidc(self, name, origin=None, issuer=REALM, **changes):
        prefix = f"VELA_OAUTH_{name.upper()}_"
        root = (origin or self.secure) + REALM + OIDC
        env = {prefix + "ISSUER": (origin or self.secure) + issuer, prefix + "AUTHORIZE_URL": root + "/auth",
               prefix + "TOKEN_URL": root + "/token", prefix + "USERINFO_URL": root + "/userinfo",
               prefix + "TOKEN_AUTH": "client_secret_basic", prefix + "CA": self.ca,
               prefix + "CLIENT_ID": name + "-client", prefix + "CLIENT_SECRET": SECRET}
        env.update({prefix + key: value for key, value in changes.items()})
        return {key: value for key, value in env.items() if value is not None}

    def environment(self):
        env = super().environment()
        for name, spec in VENDORS.items():
            prefix = "VELA_OAUTH_" + name.upper()
            env.update({prefix + "_CLIENT_ID": name + "-client", prefix + "_CLIENT_SECRET": SECRET})
            if not spec.get("tls"):
                env[prefix + "_URL"] = self.origin
        env.update(self.oidc("workforce"), VELA_OAUTH_PROVIDERS="workforce",
                   VELA_OAUTH_GITHUB_ENTERPRISE_URL=self.secure, VELA_OAUTH_GITHUB_ENTERPRISE_CA=self.ca)
        if "named" in self._testMethodName:
            env.update(VELA_OAUTH_PROVIDERS="workforce,gitlab", VELA_OAUTH_GITLAB_AUTHORIZE_PATH="/managed/authorize",
                       VELA_OAUTH_GITLAB_TOKEN_PATH="/oauth/token", VELA_OAUTH_GITLAB_PROFILE_PATH="/api/v4/user",
                       VELA_OAUTH_GITLAB_SUBJECT="username", VELA_OAUTH_GITLAB_SCOPE="read_user openid")
        if "relocated" in self._testMethodName:
            env["VELA_OAUTH_DISCORD_URL"] = "https://discord.example.org"
        if "email" in self._testMethodName:
            for name in ("github", "bitbucket", "workforce", "gitlab"):
                env[f"VELA_OAUTH_{name.upper()}_IDENTITY"] = "email"
        return env

    def namespace(self, name):
        return VENDORS[name].get("namespace", name).format(tls=self.secure)

    def mail(self, name):
        return {"scope": f"{VENDORS[name]['scope']} {VENDORS[name]['mail']}"}

    def start(self, name, session, action="start", **override):
        spec = dict(VENDORS[name], **override)
        _, result = self.request(200, f"/auth/oauth/{name}/{action}", *session, PASSWORD if action == "link" else {})
        uri = urlsplit(result["url"])
        base = self.secure if spec.get("tls") else self.origin
        self.assertEqual(f"{uri.scheme}://{uri.netloc}{uri.path}", base + spec["authorize"])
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
        self.grants[code] = (name, challenge)
        return f"/auth/oauth/{name}/callback?" + urlencode({"state": state, "code": code})

    def attempt(self, name, status, **override):
        guest = self.session()
        _, body = self.request(status, self.start(name, guest, **override), guest[0])
        self.assertNotIn("fixture-token", json.dumps(body))
        return body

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
            del self.calls[:]
            signed, body = self.request(200, self.start(name, session, "link"), session[0])
            self.assertEqual(body, {"linked": True})
            self.assertEqual(self.calls, [spec["token"], spec["profile"]])
            session = self.session(signed)
        # GitHub, GitHub Enterprise and GitLab all report 4242 in separate namespaces.
        self.assertEqual(self.identities(), sorted((self.namespace(name), spec["stored"], 1)
                                                   for name, spec in VENDORS.items()))
        for name in VENDORS:
            guest = self.session()
            signed, _ = self.request(200, self.start(name, guest), guest[0])
            self.assertEqual(self.request(200, "/auth/me", signed)[1], IDENTITY)
        settings = self.page(signed, "/account/security")
        for spec in VENDORS.values():
            self.assertIn("Disconnect " + spec["label"], settings)
        stored = "\n".join(self.db.iterdump())
        for secret in (SECRET, "fixture-token", "unverified.header"):
            self.assertNotIn(secret, stored)

    def test_subjects_keep_each_vendor_type(self):
        session = self.register()
        for name in ("gitlab", "discord"):
            signed, _ = self.request(200, self.start(name, session, "link"), session[0])
            session = self.session(signed)
        wrong = {"gitlab": ["4242", 4242.5, True, 0, -4242, 2 ** 53, 2 ** 64, None],
                 "github_enterprise": ["4242", 4242.5, False, 0, None],
                 "discord": [80351110224678912, "080351110224678912", "8035111022467891x", "", None],
                 "bitbucket": [UUID.strip("{}"), UUID.upper(), "{}", 4242, "", None],
                 "linkedin": [782, "", "two words", "x" * 256, None],
                 "workforce": [7, "", "two words", "x" * 256, None]}
        for name, values in wrong.items():
            field = VENDORS[name]["field"]
            for value in values:
                profile = dict(VENDORS[name]["body"])
                if value is None:
                    del profile[field]
                else:
                    profile[field] = value
                self.profiles[name] = profile
                self.attempt(name, 502)
        self.profiles["linkedin"] = dict(VENDORS["linkedin"]["body"])
        self.attempt("linkedin", 401)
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
        development = dict(self.environment(), VELA_ENV="development")
        self.start_worker(development)
        for name, spec in VENDORS.items():
            # Explicit HTTPS endpoints and their private CA stay valid outside testing.
            self.request(200 if spec.get("tls") else 404, f"/auth/oauth/{name}/start", *self.session(), {})
        self.start_worker(dict(development, VELA_OAUTH_GITHUB_ENTERPRISE_URL=self.origin,
                               **self.oidc("workforce", origin=self.origin)))
        for name in ("github_enterprise", "workforce"):
            self.request(404, f"/auth/oauth/{name}/start", *self.session(), {})
        self.assertEqual(self.calls, [])

    def test_enterprise_and_issuer_subjects_stay_separate(self):
        session = self.register()
        for name in ("github_enterprise", "workforce"):
            signed, _ = self.request(200, self.start(name, session, "link"), session[0])
            session = self.session(signed)
        # github.com reports the same numeric ID for a different account system.
        self.attempt("github", 401)
        # The same subject under another issuer is a different person.
        self.start_worker(dict(self.environment(), **self.oidc("workforce", issuer="/realms/partners")))
        self.attempt("workforce", 401)
        self.assertEqual(self.identities(), [(self.namespace("github_enterprise"), "4242", 1),
                                             (self.namespace("workforce"), "f:6c1d:staff-7", 1)])

    def test_email_mapping_requires_a_verified_primary_address(self):
        # GitLab documents no verified address, so address mapping disables it.
        self.request(404, "/auth/oauth/gitlab/start", *self.session(), {})
        mapped = ("github", "bitbucket", "workforce")
        session = self.register()
        for name in mapped:
            spec = VENDORS[name]
            del self.calls[:]
            signed, body = self.request(200, self.start(name, session, "link", **self.mail(name)), session[0])
            self.assertEqual(body, {"linked": True})
            lists = [spec["emails"]] if "emails" in spec else []
            self.assertEqual(self.calls, [spec["token"], spec["profile"], *lists])
            session = self.session(signed)
        linked = sorted((self.namespace(name) + "#email", ADDRESS, 1) for name in mapped)
        self.assertEqual(self.identities(), linked)
        for name in mapped:
            guest = self.session()
            signed, _ = self.request(200, self.start(name, guest, **self.mail(name)), guest[0])
            self.assertEqual(self.request(200, "/auth/me", signed)[1], IDENTITY)
        # Verifying a secondary address cannot move the identity to it.
        self.emails["github"] = [{"email": ADDRESS, "primary": False, "verified": True},
                                 {"email": "new@example.org", "primary": True, "verified": True}]
        self.attempt("github", 401, **self.mail("github"))
        primary = {"email": ADDRESS, "primary": True, "verified": True}
        unproven = {
            "github": [[dict(primary, verified=False)], [dict(primary, verified="true")], [dict(primary, verified=1)],
                       [primary, dict(primary, email="other@example.org")], [dict(primary, primary=False)],
                       primary, [primary, "noise"], [dict(primary, email="not an address")],
                       [dict(primary, email=None)], []],
            "bitbucket": [{"values": [{"email": ADDRESS, "is_primary": True, "is_confirmed": False}]},
                          [{"email": ADDRESS, "is_primary": True, "is_confirmed": True}],
                          {"values": [{"email": ADDRESS, "primary": True, "verified": True}]}],
        }
        for name, replies in unproven.items():
            for reply in replies:
                self.emails[name] = reply
                self.attempt(name, 502, **self.mail(name))
        claims = VENDORS["workforce"]["body"]
        for profile in (dict(claims, email_verified=False), dict(claims, email_verified="true"),
                        {k: v for k, v in claims.items() if k != "email_verified"}, dict(claims, email=7),
                        dict(claims, email="fixture at example.org")):
            self.profiles["workforce"] = profile
            self.attempt("workforce", 502, **self.mail("workforce"))
        # A verified address never replaces the documented account ID.
        self.emails["github"] = [primary]
        self.profiles["github"] = {"login": "fixture", "email": ADDRESS}
        self.attempt("github", 502, **self.mail("github"))
        self.assertEqual(self.identities(), linked)

    def test_unsafe_settings_disable_the_provider(self):
        root = self.secure + REALM + OIDC
        variants = {"subject_mail": {"SUBJECT": "email"}, "subject_upn": {"SUBJECT": "Preferred_Username"},
                    "mixed": {"URL": self.secure}, "partial": {"USERINFO_URL": None},
                    "query": {"TOKEN_URL": root + "/token?audience=api"},
                    "plain": {"AUTHORIZE_URL": "http://idp.example.org" + REALM + OIDC + "/auth"},
                    "dotted": {"ISSUER": self.secure + "/realms/../staff"}, "client": {"TOKEN_AUTH": "none"},
                    "identity": {"IDENTITY": "username"}, "relative": {"CA": "trusted/ca.pem"},
                    "missing": {"CA": str(self.app / "missing.pem")},
                    "keyfile": {"CA": str(self.app / "trusted/server.key")}}
        env = dict(self.environment(), VELA_OAUTH_PROVIDERS=",".join(["workforce", *variants]),
                   VELA_OAUTH_GOOGLE_CLIENT_ID="google-client", VELA_OAUTH_GOOGLE_CLIENT_SECRET=SECRET,
                   VELA_OAUTH_MICROSOFT_URL=self.origin, VELA_OAUTH_MICROSOFT_CLIENT_ID="microsoft-client",
                   VELA_OAUTH_MICROSOFT_CLIENT_SECRET=SECRET)
        for name, changes in variants.items():
            env.update(self.oidc(name, **changes))
        self.start_worker(env)
        for name in ("workforce", "microsoft", "bitbucket"):
            self.request(200, f"/auth/oauth/{name}/start", *self.session(), {})
        # Starting only builds the pinned address. Nothing contacts Google.
        _, google = self.request(200, "/auth/oauth/google/start", *self.session(), {})
        self.assertTrue(google["url"].startswith("https://accounts.google.com/o/oauth2/v2/auth?"))
        for name in variants:
            self.request(404, f"/auth/oauth/{name}/start", *self.session(), {})
        # A private CA adds no trust to a public vendor. Microsoft has no verified address.
        self.start_worker(dict(env, VELA_OAUTH_GOOGLE_CA=self.ca, VELA_OAUTH_MICROSOFT_IDENTITY="email",
                               VELA_OAUTH_GITHUB_ENTERPRISE_URL="http://ghe.example.org",
                               VELA_OAUTH_BITBUCKET_IDENTITY="Email"))
        for name in ("google", "microsoft", "github_enterprise", "bitbucket"):
            self.request(404, f"/auth/oauth/{name}/start", *self.session(), {})
        self.assertEqual(self.calls, [])

    def test_tls_requires_the_configured_authority(self):
        names = ("github_enterprise", "workforce")
        for authority in (str(self.app / "rogue/ca.pem"), None):
            env = self.environment()
            for name in names:
                env.pop(f"VELA_OAUTH_{name.upper()}_CA")
                if authority:
                    env[f"VELA_OAUTH_{name.upper()}_CA"] = authority
            self.start_worker(env)
            for name in names:
                body = self.attempt(name, 502)
                self.assertNotIn("secret", json.dumps(body))
        # The handshake fails first, so no code, verifier or secret reaches the peer.
        self.assertEqual(self.calls, [])
        self.start_worker(self.environment())
        self.attempt("workforce", 401)
        self.assertEqual(self.calls, [VENDORS["workforce"]["token"], VENDORS["workforce"]["profile"]])

    def test_stalled_token_endpoint_times_out(self):
        self.stall = True
        guest = self.session()
        redirect = self.start("github_enterprise", guest)
        began = time.monotonic()
        self.request(502, redirect, guest[0])
        self.assertLess(time.monotonic() - began, 8)
        self.assertEqual(self.calls, [VENDORS["github_enterprise"]["token"]])


if __name__ == "__main__":
    unittest.main()
