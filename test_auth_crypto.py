"""Authenticated encryption and signed request checks over the compiled worker."""

from base64 import b64decode, b64encode, urlsafe_b64encode
from hashlib import sha256
import hmac
import time
import unittest

from test_auth import AuthHarness, SODIUM

APP = """import crypto
import json
import web

fn reply(result: Result) -> web.Response {
    if !result.ok { return web.error(422, result.error) }
    return web.data(200, json.quote(result.value))
}

fn handle(r: web.Request) -> web.Response {
    if r.path == "/sign" || r.path == "/encrypt" || r.path == "/decrypt" {
        value = json.getString(r.body, "value")
        purpose = json.getString(r.body, "purpose")
        if r.path == "/sign" { return reply(crypto.signedUrl(value.value, 300)) }
        if r.path == "/encrypt" { return reply(crypto.encrypt(value.value, purpose.value)) }
        return reply(crypto.decrypt(value.value, purpose.value))
    }
    if !crypto.validSignature() { return web.error(403, "Invalid or expired link") }
    return web.data(200, "true")
}

fn main() {
    web.send(handle(web.request()))
}
"""


class Crypto(AuthHarness):
    source = APP

    def sign(self, value, status=200):
        return self.request(status, "/sign", data={"value": value})[1]

    def test_signed_url_binding_and_expiry(self):
        path = "/files/a%C3%A7ores?order=1&name=a%20b"
        url = self.sign(path)
        origin = f"http://127.0.0.1:{self.port}"
        self.assertTrue(url.startswith(origin + path + "&expires="))
        target = url[len(origin):]
        timed, supplied = target.split("&signature=")
        key = hmac.digest(bytes(range(32)), b"vela-web/url/v1", sha256)

        def signature(public, request):
            body = f"GET\n{public}\n{request}".encode()
            return urlsafe_b64encode(hmac.digest(key, body, sha256)).decode().rstrip("=")

        self.assertEqual(supplied, signature(origin, timed))
        self.request(200, target)
        self.request(403, target, data={})
        self.request(403, target.replace("order=1", "order=2"))
        self.request(403, target.replace("%C3", "%c3"))
        self.request(403, target.replace("files", "other"))
        self.request(403, target + "&extra=1")
        self.request(403, timed + "&signature=" + signature("https://example.org", timed))
        expired = path + "&expires=" + str(int(time.time()) - 1)
        self.request(403, expired + "&signature=" + signature(origin, expired))
        self.request(200, self.sign("/")[len(origin):])

    def test_signed_target_includes_signature_in_limit(self):
        origin = f"http://127.0.0.1:{self.port}"
        extra = 2048 - len(self.sign("/")[len(origin):])
        target = self.sign("/" + "a" * extra)[len(origin):]
        self.assertEqual(len(target), 2048)
        self.request(200, target)
        self.sign("/" + "a" * (extra + 1), 422)

    def test_signed_url_grace_period(self):
        def old_link():
            origin = f"http://127.0.0.1:{self.port}"
            target = f"/files/1?expires={int(time.time()) + 600}"
            key = hmac.digest(bytes(range(32)), b"vela-web/url/v1", sha256)
            message = f"GET\n{origin}\n{target}".encode()
            signature = urlsafe_b64encode(hmac.digest(key, message, sha256)).decode().rstrip("=")
            return target + "&signature=" + signature

        self.rotate()
        self.request(200, old_link())
        self.rotate(previous=False)
        self.request(403, old_link())

    @unittest.skipUnless(SODIUM, "libsodium unavailable")
    def test_existing_v1_ciphertext(self):
        # libsodium XChaCha20-Poly1305, test app key, nonce bytes 0..23.
        sealed = "v1.AAECAwQFBgcICQoLDA0ODxAREhMUFRYXHAugi+xhvDjEDdB9axZXCuGuDtu8b56uPDk="
        data = {"value": sealed, "purpose": "contacts"}
        self.assertEqual(self.request(200, "/decrypt", data=data)[1], "São Jorge")
        self.request(422, "/decrypt", data=dict(data, purpose="wrong"))

    @unittest.skipUnless(SODIUM, "libsodium unavailable")
    def test_encrypt_current_decrypt_previous(self):
        def crypto(path, value, status=200):
            return self.request(status, path, data={"value": value, "purpose": "rotation"})[1]

        old = crypto("/encrypt", "rotation value")
        self.rotate()
        self.assertEqual(crypto("/decrypt", old), "rotation value")
        new = crypto("/encrypt", "fresh")
        self.rotate(previous=False)
        crypto("/decrypt", old, 422)
        self.assertEqual(crypto("/decrypt", new), "fresh")

    def test_noncanonical_paths_and_duplicate_parameters(self):
        for path in ("//other", "https://example.org", "/../admin", "/%2E", "/a%2Fb", "/%252f", "/%00",
                     "/%FF", "/ab%00cd", "/bad%", "/query?text=abc%00def",
                     "/x#fragment", "/x?foo=a+b", "/x?x=3&x=4", "/x?Signature=x", "/x?expires=1"):
            with self.subTest(path=path):
                self.sign(path, 422)

    @unittest.skipUnless(SODIUM, "libsodium unavailable")
    def test_cipher_roundtrip_context_and_tamper(self):
        def cipher(path, text, purpose="contacts", status=200):
            return self.request(status, path, data={"value": text, "purpose": purpose})[1]

        for value in ("", "São Jorge\nAçores 🌊"):
            sealed = cipher("/encrypt", value)
            self.assertTrue(sealed.startswith("v1."))
            self.assertNotEqual(sealed, cipher("/encrypt", value))
            self.assertEqual(cipher("/decrypt", sealed), value)
            cipher("/decrypt", sealed, "other", 422)
            data = bytearray(b64decode(sealed[3:]))
            for index in (0, -1):
                data[index] ^= 1
                cipher("/decrypt", "v1." + b64encode(data).decode(), status=422)
                data[index] ^= 1
            cipher("/decrypt", sealed + "=", status=422)
        cipher("/encrypt", "value", "", 422)


class MissingKey(AuthHarness):
    source = APP

    def environment(self):
        env = super().environment()
        del env["VELA_APP_KEY"]
        return env

    def test_key_required(self):
        self.request(422, "/sign", data={"value": "/ok"})
        self.request(422, "/encrypt", data={"value": "ok", "purpose": "contacts"})


if __name__ == "__main__":
    unittest.main()
