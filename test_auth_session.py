"""One-request data, resource policies, token abilities and authenticated cookies."""

from contextlib import closing
from base64 import b64encode
import hmac
from http.client import HTTPConnection
from http.cookies import SimpleCookie
import json
import sqlite3
import unittest
from urllib.parse import unquote

from test_auth import ACCOUNT, HERE, AuthHarness, SODIUM


APP = """import auth
import authPolicy
import authCookies
import json
import web

fn reply(result: Result) -> web.Response {
    if !result.ok { return web.error(422, result.error) }
    return web.data(200, json.quote(result.value))
}

fn handle(r: web.Request) -> web.Response {
    if r.path == "/edit" || r.path == "/admin" {
        decision = authPolicy.require("admin")
        if r.path == "/edit" { decision = authPolicy.resource(web.query("owner"), "edit", "override") }
        if decision.status != 0 { return decision }
        return web.data(200, "true")
    }
    if r.path == "/signed" || r.path == "/private" || r.path == "/default" {
        key = web.query("name")
        if r.method == "POST" {
            value = json.getString(r.body, "value")
            if r.path == "/default" { return reply(web.setCookie(key, value.value, 120)) }
            if r.path == "/signed" { return reply(authCookies.setSigned(key, value.value, 120)) }
            return reply(authCookies.setEncrypted(key, value.value, 120))
        }
        if r.method == "DELETE" { return reply(authCookies.forget(key)) }
        if r.path == "/default" { return reply(web.cookie(key)) }
        if r.path == "/signed" { return reply(authCookies.signed(key)) }
        return reply(authCookies.encrypted(key))
    }
    if r.path != "/session" { return auth.dispatch(r) }
    key = "notice"
    if r.method == "POST" {
        if !auth.verify(r) { return web.error(403, "Denied") }
        action = web.query("action")
        if action == "flash" { auth.flash(key, "Saved") }
        if action == "now" { auth.now(key, "Now") }
        if action == "keep" { auth.keep(key) }
        if action == "reflash" { auth.reflash() }
        if action == "put" { auth.put(key, "Permanent") }
        if action == "pull" { return reply(auth.pull(key)) }
    }
    return reply(auth.get(key))
}

fn main() {
    web.send(handle(web.request()))
}
"""


class Migration(unittest.TestCase):
    def test_existing_sessions_and_scopes_survive_upgrade(self):
        migrations = HERE / "starter" / "migrations"
        with closing(sqlite3.connect(":memory:")) as db:
            db.execute("PRAGMA foreign_keys=ON")
            for version in ("003_auth", "004_auth_security", "005_limits"):
                db.executescript((migrations / f"{version}.sql").read_text())
            db.execute("""INSERT INTO auth_users(email,salt,password_hash,rounds)
                          VALUES('existing@example.org',zeroblob(16),zeroblob(32),600000)""")
            db.execute("INSERT INTO auth_sessions VALUES(zeroblob(32),1,'csrf',0,0)")
            db.execute("INSERT INTO auth_values VALUES(zeroblob(32),'locale','pt')")
            for i, scope in enumerate(("edit", "")):
                db.execute("""INSERT INTO auth_tokens(token_hash,user_id,name,permission,expires)
                              VALUES(?,1,'legacy',?,0)""", (bytes([i]) * 32, scope))
            db.executescript((migrations / "006_auth_accounts.sql").read_text())
            self.assertEqual(db.execute("SELECT value,flash FROM auth_values").fetchall(), [("pt", 0)])
            self.assertEqual(db.execute("SELECT abilities FROM auth_tokens ORDER BY id").fetchall(),
                             [('["edit"]',), ('[]',)])
            self.assertFalse(db.execute("PRAGMA foreign_key_check").fetchall())


class Session(AuthHarness):
    source = APP

    def environment(self):
        self.production = self._testMethodName == "test_signed_cookie" or "production" in self._testMethodName
        env = super().environment()
        if "without_key" in self._testMethodName:
            del env["VELA_APP_KEY"]
        return env

    def test_flash_now_keep_reflash_pull(self):
        session = self.session()

        def apply(action, status=200):
            return self.request(status, "/session?action=" + action, *session, {})[1]

        self.assertEqual(apply("flash"), "Saved")
        self.assertEqual(self.request(200, "/session", *session)[1], "Saved")
        self.request(422, "/session", *session)
        self.assertEqual(apply("now"), "Now")
        self.request(422, "/session", *session)
        self.assertEqual(apply("flash"), "Saved")
        self.assertEqual(apply("keep"), "Saved")
        self.assertEqual(apply("reflash"), "Saved")
        self.assertEqual(apply("pull"), "Saved")
        apply("pull", 422)
        self.assertEqual(apply("put"), "Permanent")
        self.assertEqual(apply("keep"), "Permanent")
        self.assertEqual(apply("pull"), "Permanent")
        self.request(422, "/session", *session)
        apply("flash")
        self.request(401, "/auth/me", *session)
        self.request(422, "/session", *session)

    def test_authorization_and_scopes(self):
        self.request(401, "/edit?owner=1")
        session = self.register()
        self.request(403, "/edit?owner=1", session[0])
        with self.db:
            self.db.executemany("INSERT INTO auth_permissions VALUES(1,?)",
                                [(name,) for name in ("edit", "override", "admin")])
        signed, _ = self.request(200, "/auth/login", *self.session(), ACCOUNT)
        credentials = self.session(signed)
        self.request(200, "/edit?owner=2", signed)
        path = "/auth/tokens"
        for invalid in ("edit", [1], ["admin", "admin"], [None], [""]):
            self.request(422, path, *credentials, {"name": "bad", "abilities": invalid})
        self.request(422, path, *credentials, {"name": "bad", "permission": "edit", "abilities": ["admin"]})
        self.request(403, path, *credentials, {"name": "bad", "abilities": ["admin", "missing"]})
        _, item = self.request(201, path, *credentials, {"name": "bounded", "abilities": ["edit", "admin"]})
        bearer = "Bearer " + item.pop("token")
        self.assertEqual(self.request(200, path, *credentials)[1], [item])
        self.assertEqual(item["abilities"], ["edit", "admin"])
        self.request(200, "/edit?owner=1", auth=bearer)
        self.request(404, "/edit?owner=2", auth=bearer)
        self.request(200, "/admin", auth=bearer)
        self.request(401, "/admin", signed, auth="Basic invalid")

    def exchange(self, status, path, cookie="", value=None, method=None):
        headers = {"Cookie": cookie} if cookie else {}
        data = None
        if value is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps({"value": value})
        with closing(HTTPConnection("127.0.0.1", self.port, timeout=10)) as client:
            client.request(method or ("POST" if data else "GET"), path, data, headers)
            reply = client.getresponse()
            body = json.loads(reply.read())
            self.assertEqual(reply.status, status, body)
            raw = reply.getheader("Set-Cookie", "")
            if raw:
                morsel, = SimpleCookie(raw).values()
                self.assertEqual(morsel["max-age"], "0" if method == "DELETE" else "120")
                self.assertTrue(morsel["httponly"])
                self.assertEqual(morsel["samesite"], "Lax")
                self.assertEqual(bool(morsel["secure"]), self.production)
            return raw.split(";")[0], body

    def check_cookie(self, path, encrypted):
        data = "São Miguel; private = 🌊"
        url = path + "?name=place"
        cookie, _ = self.exchange(200, url, value=data)
        self.assertEqual(data in unquote(cookie), not encrypted)
        self.assertEqual(self.exchange(200, url, cookie)[1], data)
        self.exchange(422, url, cookie + "x")
        for suffix in ("%00x", "%00", "%", "%F", "%XX", "%FF"):
            self.exchange(422, url, cookie + suffix)
        # A literal percent sequence typed by a user must survive one decoding pass.
        literal, _ = self.exchange(200, url, value="%00")
        self.assertEqual(self.exchange(200, url, literal)[1], "%00")
        self.exchange(422, path + "?name=other", cookie.replace("place=", "other="))
        self.exchange(422, url, cookie + "; " + cookie)
        self.exchange(422, url, "place=unsigned")
        self.exchange(422, path + "?name=vela_session_xyz", value=data)
        self.assertEqual(self.exchange(200, url, method="DELETE")[0], "place=")
        self.rotate()
        self.assertEqual(self.exchange(200, url, cookie)[1], data)
        new, _ = self.exchange(200, url, value=data)
        self.rotate(previous=False)
        self.exchange(422, url, cookie)
        self.assertEqual(self.exchange(200, url, new)[1], data)

    def test_production_cookies_fail_closed_without_key(self):
        _, error = self.exchange(422, "/default?name=place", value="never plain")
        self.assertIn("VELA_APP_KEY", error["error"])
        self.assertEqual(self.exchange(200, "/default?name=place", method="DELETE")[0], "place=")

    def test_production_cookie_default(self):
        if not SODIUM:
            _, error = self.exchange(422, "/default?name=place", value="never plain")
            self.assertIn("libsodium", error["error"])
            return
        self.check_cookie("/default", True)

    def test_signed_cookie_expiry(self):
        payload = "1234.gone"
        key = hmac.digest(bytes(range(32)), b"vela-web/signed-cookie/v1/place", "sha256")
        tag = b64encode(hmac.digest(key, payload.encode(), "sha256")).decode()
        self.exchange(422, "/signed?name=place", f"place=s1.{tag}.{payload}")

    def test_signed_cookie(self):
        self.check_cookie("/signed", False)

    @unittest.skipUnless(SODIUM, "libsodium unavailable")
    def test_encrypted_cookie(self):
        self.check_cookie("/private", True)


if __name__ == "__main__":
    unittest.main()
