"""End-to-end authenticator tests. All accounts, codes and keys are disposable."""

from base64 import b32decode, b32encode, b64decode
from hashlib import sha256
from hmac import digest
from http.client import HTTPConnection
from contextlib import closing
from urllib.parse import urlencode
import re
import struct
import time
import unittest

from test_auth import ACCOUNT, IDENTITY, AuthHarness


BASE = "/auth/two-factor"
PASSWORD = {"password": ACCOUNT["password"]}


def totp(secret, step):
    key = b32decode(secret + "=" * (-len(secret) % 8))
    mac = digest(key, step.to_bytes(8, "big"), "sha1")
    offset = mac[-1] & 15
    value = int.from_bytes(mac[offset:offset + 4], "big") & 0x7fff_ffff
    return f"{value % 1_000_000:06d}"


class Factors(AuthHarness):
    def enroll(self, session):
        _, setup = self.request(200, BASE + "/enroll", *session, PASSWORD)
        secret = setup["secret"]
        self.assertIn("secret=" + secret, setup["uri"])
        png = b64decode(setup["qr_png"], validate=True)
        self.assertTrue(png.startswith(b"\x89PNG\r\n\x1a\n"))
        width, height = struct.unpack(">II", png[16:24])
        self.assertEqual(width, height)
        self.assertGreaterEqual(width, (21 + 8) * 6)
        return secret

    def enable(self, session):
        secret = self.enroll(session)
        step = int(time.time()) // 30
        code = totp(secret, step)
        cookie, result = self.request(200, BASE + "/confirm", *session, {"code": code})
        self.assertNotEqual(session[0], cookie)
        self.request(401, "/auth/me", session[0])
        codes = result["recovery_codes"]
        self.assertEqual(len(set(codes)), 8)
        stored, = self.db.execute("SELECT wrapped FROM auth_factors").fetchone()
        self.assertEqual(len(stored), 40)
        self.assertNotIn(b32decode(secret + "===="), stored)
        hashes = {r[0] for r in self.db.execute("SELECT digest FROM auth_recoveries")}
        self.assertEqual(hashes, {sha256(c.encode()).digest() for c in codes})
        return self.session(cookie), codes, code

    def login(self):
        guest = self.session()
        cookie, reply = self.request(202, "/auth/login", *guest, ACCOUNT)
        self.assertEqual(reply, {"two_factor": True})
        self.assertNotEqual(cookie, guest[0])
        self.request(401, "/auth/me", cookie)
        return self.session(cookie)

    def test_existing_wrapped_seed(self):
        # CommonCrypto RFC 3394 output for account 1 and seed bytes 32..63.
        self.register()
        wrapped = bytes.fromhex("b1fbf0fd27138dac37b15ce6a6be4183c1dc7c95"
                                "f113e535ca196753ddff599203aba3ad30f3c695")
        with self.db:
            self.db.execute("INSERT INTO auth_factors(user_id,wrapped,last_step) VALUES(1,?,0)", (wrapped,))
        session = self.login()
        secret = b32encode(bytes(range(32, 64))).decode().rstrip("=")
        code = totp(secret, int(time.time()) // 30)
        self.request(200, BASE + "/challenge", *session, {"code": code})
        # A successful proof re-wraps with the primary key on either host.
        self.assertEqual(self.db.execute("SELECT wrapped FROM auth_factors").fetchone(), (wrapped,))

    def test_challenge_and_single_use_codes(self):
        session = self.register()
        _, old = self.request(201, "/auth/tokens", *session, {"name": "retired"})
        session, codes, original = self.enable(session)
        self.request(401, "/auth/me", auth="Bearer " + old["token"])
        self.assertEqual(self.request(200, BASE, session[0])[1], {"enabled": True, "remaining": 8})
        self.request(409, BASE + "/enroll", *session, PASSWORD)
        pending = self.login()
        self.request(401, "/auth/tokens", *pending, {"name": "pending"})
        path = BASE + "/challenge"
        self.request(403, path, pending[0], data={"code": codes[0]})
        self.request(401, path, *self.session(), {"code": codes[0]})
        self.request(422, path, *pending, {"code": original})
        signed, _ = self.request(200, path, *pending, {"code": codes[0]})
        self.assertNotEqual(signed, pending[0])
        self.assertEqual(self.request(200, "/auth/me", signed)[1], IDENTITY)
        self.request(403, path, *pending, {"code": codes[1]})
        self.request(422, path, *self.login(), {"code": codes[0]})
        self.assertEqual(self.request(200, BASE, signed)[1]["remaining"], 7)

    def test_totp_login_and_cross_session_rate_limit(self):
        session = self.register()
        secret = self.enroll(session)
        setup = totp(secret, int(time.time()) // 30)
        self.request(200, BASE + "/confirm", *session, {"code": setup})
        pending = self.login()
        code = totp(secret, int(time.time()) // 30 + 1)
        signed, _ = self.request(200, BASE + "/challenge", *pending, {"code": code})
        self.request(200, "/auth/me", signed)
        pending = self.login()
        self.request(422, BASE + "/challenge", *pending, {"code": code})
        for _ in range(4):
            self.request(422, BASE + "/challenge", *pending, {"code": "invalid"})
        self.request(429, BASE + "/challenge", *self.login(), {"code": "invalid"})

    def test_expiry_tamper_and_binding(self):
        first = self.register()
        self.request(403, BASE + "/enroll", first[0], data=PASSWORD)
        self.request(401, BASE + "/enroll", *first, {"password": "wrong"})
        secret = self.enroll(first)
        code = totp(secret, int(time.time()) // 30)
        second, _ = self.request(200, "/auth/login", *self.session(), ACCOUNT)
        self.request(422, BASE + "/confirm", *self.session(second), {"code": code})
        with self.db:
            self.db.execute("UPDATE auth_enrollments SET expires=0")
        self.request(422, BASE + "/confirm", *first, {"code": code})
        self.assertFalse(self.request(200, BASE, first[0])[1]["enabled"])
        session, codes, _ = self.enable(first)
        self.request(401, "/auth/me", second)
        pending = self.login()
        with self.db:
            self.db.execute("UPDATE auth_challenges SET expires=0")
        self.request(401, BASE + "/challenge", *pending, {"code": codes[0]})
        with self.db:
            self.db.execute("UPDATE auth_factors SET wrapped=zeroblob(40)")
        self.request(503, BASE + "/challenge", *self.login(), {"code": "999999"})
        self.assertTrue(self.request(200, BASE, session[0])[1]["enabled"])

    def test_regeneration_and_disable_require_both_factors(self):
        session, codes, _ = self.enable(self.register())
        pending = self.login()
        self.request(401, BASE + "/disable", *session, {"password": "wrong", "code": codes[0]})
        self.request(422, BASE + "/disable", *session, PASSWORD)
        new, reply = self.request(200, BASE + "/recoveries", *session, dict(PASSWORD, code=codes[0]))
        self.request(401, BASE + "/challenge", *pending, {"code": codes[1]})
        fresh = self.session(new)
        self.request(422, BASE + "/disable", *fresh, dict(PASSWORD, code=codes[1]))
        final, _ = self.request(200, BASE + "/disable", *fresh, dict(PASSWORD, code=reply["recovery_codes"][0]))
        self.assertEqual(self.request(200, BASE, final)[1], {"enabled": False, "remaining": 0})
        self.request(200, "/auth/login", *self.session(), ACCOUNT)

    def test_password_reset_cannot_bypass_authenticator(self):
        _, codes, _ = self.enable(self.register())
        pending = self.login()
        guest = self.session()
        self.request(202, "/auth/password/forgot", *guest, ACCOUNT)
        body, = self.db.execute("SELECT body FROM _vx_mail ORDER BY id DESC LIMIT 1").fetchone()
        new = dict(ACCOUNT, password="a longer replacement passphrase")
        self.request(200, "/auth/password/reset", *guest, dict(new, token=body.splitlines()[-1]))
        self.request(401, BASE + "/challenge", *pending, {"code": codes[0]})
        self.request(202, "/auth/login", *guest, new)

    def test_authenticator_seed_rewrap_on_valid_proof(self):
        session = self.register()
        secret = self.enroll(session)
        step = int(time.time()) // 30
        self.request(200, BASE + "/confirm", *session, {"code": totp(secret, step)})
        before, = self.db.execute("SELECT wrapped FROM auth_factors").fetchone()
        self.rotate()
        pending = self.login()
        code = totp(secret, int(time.time()) // 30 + 1)
        self.request(200, BASE + "/challenge", *pending, {"code": code})
        after, = self.db.execute("SELECT wrapped FROM auth_factors").fetchone()
        self.assertNotEqual(before, after)
        self.rotate(previous=False)
        # A replay is rejected after decrypting the migrated seed.
        self.request(422, BASE + "/challenge", *self.login(), {"code": code})

    def test_token_issue_needs_recent_login(self):
        session = self.register()
        with self.db:
            self.db.execute("UPDATE auth_sessions SET created=created-901")
        self.request(403, "/auth/tokens", *session, {"name": "new"})
        self.request(200, "/auth/tokens", *session)


class Production(AuthHarness):
    production = True

    def test_cookie_and_private_queue(self):
        session = self.register()
        self.request(202, "/auth/email/send", *session, ACCOUNT)
        self.request(202, "/auth/password/forgot", *session, ACCOUNT)
        self.request(200, "/auth/logout", *session, {})
        self.assertEqual(self.db.execute("SELECT state,private FROM _vx_mail").fetchall(), [("private", 1)] * 2)


class Browser(AuthHarness):
    source = None

    def environment(self):
        env = super().environment()
        if self._testMethodName == "test_registration_closed":
            env["VELA_REGISTRATION"] = "0"
        return env

    def browser(self, status, path, cookie="", data=None):
        headers = {"Cookie": cookie} if cookie else {}
        body = None
        if data:
            headers["Content-Type"] = "application/x-www-form-urlencoded"
            body = urlencode(data)
        with closing(HTTPConnection("127.0.0.1", self.port, timeout=10)) as client:
            client.request("POST" if data else "GET", path, body, headers)
            reply = client.getresponse()
            text = reply.read().decode()
            self.assertEqual(reply.status, status, text[:200])
            return reply.getheader("Set-Cookie", "").split(";")[0], text

    def test_browser_setup_cancel_confirmation_regeneration_disable(self):
        cookie, csrf = self.register()
        self.assertIn("/account/security", self.browser(200, "/account", cookie)[1])
        self.assertIn("Set up authenticator", self.browser(200, "/account/security", cookie)[1])
        url = "/account/two-factor"
        self.browser(403, url + "/enroll", cookie, PASSWORD)
        _, setup = self.browser(200, url + "/enroll", cookie, dict(PASSWORD, _token=csrf))
        self.assertIn("data:image/png;base64,", setup)
        self.browser(303, url + "/cancel", cookie, {"_token": csrf})
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM auth_enrollments").fetchone()[0], 0)
        _, setup = self.browser(200, url + "/enroll", cookie, dict(PASSWORD, _token=csrf))
        secret = re.search(r">([A-Z2-7]{52})</code>", setup)[1]
        self.browser(422, url + "/confirm", cookie, {"code": "invalid", "_token": csrf})
        code = totp(secret, int(time.time()) // 30)
        current, saved = self.browser(200, url + "/confirm", cookie, {"code": code, "_token": csrf})
        codes = re.findall(r">([0-9a-f]{32})</code>", saved)
        self.assertEqual(len(codes), 8)
        _, page = self.browser(200, "/account/security", current)
        self.assertIn("8 recovery codes remaining", page)
        self.assertNotIn(codes[0], page)
        renewed, replacement = self.browser(200, url + "/recoveries", current,
                                            dict(PASSWORD, code=codes[0], _token=self.session(current)[1]))
        new_code = re.search(r">([0-9a-f]{32})</code>", replacement)[1]
        signed, _ = self.browser(303, url + "/disable", renewed,
                                 dict(PASSWORD, code=new_code, _token=self.session(renewed)[1]))
        self.assertIn("authentication is off.", self.browser(200, "/account/security", signed)[1])
        self.assertNotIn("authentication is off.", self.browser(200, "/account/security", signed)[1])

    def test_browser_email_and_reset(self):
        cookie, csrf = self.register()
        self.browser(303, "/account/verify/send", cookie, {"_token": csrf, "email": "wrong@example.org"})
        address, body = self.db.execute("SELECT recipient,body FROM _vx_mail").fetchone()
        self.assertEqual(address, IDENTITY["email"])
        self.assertIn("Verification code", self.browser(200, "/account/verify", cookie)[1])
        self.browser(303, "/account/verify", cookie, {"_token": csrf, "token": body.splitlines()[-1]})
        self.assertIn("Verified", self.browser(200, "/account/security", cookie)[1])
        guest, page = self.browser(200, "/account/forgot")
        token = re.search('name="_token" value="([a-f0-9]+)"', page)[1]
        self.browser(303, "/account/forgot", guest, {"email": address, "_token": token})
        body, = self.db.execute("SELECT body FROM _vx_mail ORDER BY id DESC LIMIT 1").fetchone()
        self.assertIn("If the address is registered", self.browser(200, "/account/reset", guest)[1])
        new = "a new synthetic long password"
        reset = {"token": body.splitlines()[-1], "_token": token, "password": new}
        self.browser(422, "/account/reset", guest, dict(reset, confirmation="different"))
        self.browser(303, "/account/reset", guest, dict(reset, confirmation=new))
        self.assertIn("Your password was reset.", self.browser(200, "/account", guest)[1])
        self.request(401, "/auth/me", cookie)
        self.request(200, "/auth/login", guest, token, dict(ACCOUNT, password=new))

    def test_browser_token_permissions(self):
        self.register()
        with self.db:
            self.db.executemany("INSERT INTO auth_permissions VALUES(1,?)", [("admin",), ("edit",)])
        cookie, _ = self.request(200, "/auth/login", *self.session(), ACCOUNT)
        csrf = self.session(cookie)[1]
        url = "/account/tokens"
        _, page = self.browser(200, url, cookie)
        self.assertIn('name="scope.admin"', page)
        _, page = self.browser(200, url, cookie, {"name": "ops", "_token": csrf, "scope.admin": "1"})
        token = re.search("vxt_[a-f0-9]{64}", page)[0]
        self.request(200, "/auth/admin", auth="Bearer " + token)
        self.assertEqual(self.request(200, "/auth/tokens", cookie, csrf)[1][0]["abilities"], ["admin"])

    def test_browser_token_listing_and_revocation(self):
        cookie, csrf = self.register()
        url = "/account/tokens"
        _, page = self.browser(200, url, cookie, {"name": "<fixture>", "_token": csrf})
        token = re.search("vxt_[a-f0-9]{64}", page)[0]
        self.request(200, "/auth/me", auth="Bearer " + token)
        _, listing = self.browser(200, url, cookie)
        self.assertNotIn(token, listing)
        self.assertIn("&lt;fixture&gt;", listing)
        self.browser(303, url + "/revoke", cookie, {"id": "1", "_token": csrf})
        self.request(401, "/auth/me", auth="Bearer " + token)

    def test_registration_closed(self):
        self.assertNotIn("/account/register", self.browser(200, "/account")[1])
        self.browser(403, "/account/register")
        self.request(403, "/auth/register", *self.session(), ACCOUNT)

    def test_browser_login_challenge(self):
        self.assertIn("/account/register", self.browser(200, "/account")[1])
        self.assertIn("Create an account", self.browser(200, "/account/register")[1])
        session = self.register()
        _, setup = self.request(200, BASE + "/enroll", *session, PASSWORD)
        code = totp(setup["secret"], int(time.time()) // 30)
        _, codes = self.request(200, BASE + "/confirm", *session, {"code": code})
        guest, token = self.session()
        pending, page = self.browser(200, "/account/login", guest, dict(ACCOUNT, _token=token))
        self.assertIn("/account/challenge", page)
        csrf = re.search("name='_token' value='([a-f0-9]+)'", page)[1]
        signed, _ = self.browser(303, "/account/challenge", pending,
                                 {"code": codes["recovery_codes"][0], "_token": csrf})
        self.assertEqual(self.request(200, "/auth/me", signed)[1], IDENTITY)


if __name__ == "__main__":
    unittest.main()
