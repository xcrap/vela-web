"""Gemini generateContent and OpenAI image dispatch over private HTTPS."""

from base64 import b64encode
from contextlib import contextmanager
import json
import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

from build import HERE, SCRATCH, compile_app
from test_services_production import certificates
import test_services_media as media


PROGRAM = r'''import aiImages
import media
import testing

fn show(image: media.Image) {
    print(image.mime)
    print(image.revisedPrompt)
    print(image.base64)
}

fn main() {
    if arg(1) == "configured" {
        options = aiImages.GeminiOptions(arg(4), arg(5), arg(6))
        show(aiImages.geminiWith(arg(2), arg(3), options)?)
    } else if arg(1) == "fake" {
        testing.preventStrayRequests()?
        testing.serviceReply("ai", "POST", "/models/demo:generateContent", 200, arg(2))?
        show(aiImages.generate("gemini", "demo", "A small circle")?)
        testing.assertCount("ai", "POST", 1)?
    } else {
        show(aiImages.generate(arg(1), arg(2), arg(3))?)
    }
}
'''

MODEL = "gemini-3.1-flash-image"
PROMPT = 'An illustrated "São Jorge" lighthouse\nBlue sky'
KEY = media.LEAK + "-gemini"
WEBP = b"RIFF\x04\x00\x00\x00WEBP"


def inline(raw=media.PNG, mime="image/png"):
    return {"inlineData": {"mimeType": mime, "data": b64encode(raw).decode()}}


def answer(*parts, reason="STOP"):
    return {"candidates": [{"finishReason": reason, "content": {"role": "model", "parts": parts}}]}


class GeminiImages(unittest.TestCase):
    invoke = media.MediaProviders.invoke

    @classmethod
    def setUpClass(cls):
        SCRATCH.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(prefix="gemini-images-", dir=SCRATCH)
        cls.addClassCleanup(tmp.cleanup)
        cls.root = Path(tmp.name)
        cls.tls = certificates(cls.root)
        cls.program = cls.root / "compiled"
        for name in ("aiImages", "aiProviders", "media", "httpClient", "testing"):
            shutil.copyfile(HERE / f"starter/{name}.vel", cls.root / f"{name}.vel")
        (cls.root / "main.vel").write_text(PROGRAM)
        compile_app(cls.root, cls.program)

    @contextmanager
    def host(self):
        with media.MediaProviders.host(self) as server:
            os.environ.update(VELA_GEMINI_BASE=f"https://127.0.0.1:{server.server_address[1]}/v1beta",
                              VELA_GEMINI_KEY=KEY, VELA_GEMINI_CA=str(self.root / "ca.pem"))
            yield server

    def test_native_payload_and_shared_image_result(self):
        with self.host() as server:
            preview = dict(inline(), thought=True)
            server.body = json.dumps(answer(preview, {"text": media.LEAK},
                                            inline(media.JPEG, "image/jpeg"))).encode()
            result = self.invoke("configured", MODEL, PROMPT, "16:9", "2K", "OPAQUE")
            self.assertEqual(result.splitlines(), ["image/jpeg", "", b64encode(media.JPEG).decode()])
            route, headers, body = server.commands[-1]
            self.assertEqual(route, f"POST /v1beta/models/{MODEL}:generateContent HTTP/1.1")
            self.assertEqual(headers["x-goog-api-key"], KEY)
            self.assertNotIn("authorization", headers)
            self.assertEqual(headers["content-type"], "application/json")
            self.assertEqual(json.loads(body), {
                "contents": [{"role": "user", "parts": [{"text": PROMPT}]}],
                "generationConfig": {"responseModalities": ["IMAGE"],
                                     "imageConfig": {"aspectRatio": "16:9", "imageSize": "2K",
                                                     "background": "OPAQUE"}},
            })
            server.body = json.dumps(answer(inline(WEBP, "image/webp"))).encode()
            self.assertEqual(self.invoke("gemini", MODEL, PROMPT).splitlines(),
                             ["image/webp", "", b64encode(WEBP).decode()])
            self.assertEqual(json.loads(server.commands[-1][2])["generationConfig"], {"responseModalities": ["IMAGE"]})
            server.body = media.generated(media.PNG, revised_prompt="Bright sky")
            self.assertEqual(self.invoke("openai", "gpt-image-1", PROMPT).splitlines(),
                             ["image/png", "Bright sky", b64encode(media.PNG).decode()])
            route, headers, _ = server.commands[-1]
            self.assertEqual(route, "POST /v1/images/generations HTTP/1.1")
            self.assertNotIn("x-goog-api-key", headers)
            self.assertEqual(headers["authorization"], "Bearer " + media.KEY)

    def test_gemini_does_not_inherit_openai_trust_or_headers(self):
        with self.host() as server:
            with patch.dict(os.environ, VELA_GEMINI_CA=str(self.root / "absent.pem")):
                self.invoke("gemini", MODEL, PROMPT, error="invalid HTTP CA")
            with patch.dict(os.environ, VELA_GEMINI_CA=""):
                self.invoke("gemini", MODEL, PROMPT, error="HTTP request failed")
            with patch.dict(os.environ, VELA_GEMINI_KEY="bad\r\nheader"):
                self.invoke("gemini", MODEL, PROMPT, error="invalid HTTP credential")
            self.assertFalse(server.commands)

    def test_rejects_bad_options_before_sending(self):
        with self.host() as server:
            for args, message in [(("gemini", "demo/path", PROMPT), "invalid Gemini image model"),
                                  (("gemini", "demo?x", PROMPT), "invalid Gemini image model"),
                                  (("gemini", MODEL, ""), "image prompt"),
                                  (("gemini", MODEL, "x" * 32001), "image prompt"),
                                  (("groq", MODEL, PROMPT), "requires openai or gemini"),
                                  (("configured", MODEL, PROMPT, "1:1,1:4"), "unsupported aspect ratio"),
                                  (("configured", MODEL, PROMPT, "", "2k"), "unsupported image size"),
                                  (("configured", MODEL, PROMPT, "", "", "none"), "unsupported background")]:
                with self.subTest(message=message):
                    self.invoke(*args, error=message)
            del os.environ["VELA_GEMINI_KEY"]
            self.invoke("gemini", MODEL, PROMPT, error="set VELA_GEMINI_KEY")
            os.environ["VELA_GEMINI_BASE"] = "http://127.0.0.1"
            self.invoke("gemini", MODEL, PROMPT, error="HTTPS base URL")
            self.assertFalse(server.commands)

    def test_refusals_and_malformed_replies_remain_private(self):
        with self.host() as server:
            for reply, error in [
                ({"error": {"message": media.LEAK}}, "invalid Gemini image response"),
                ({"promptFeedback": {"blockReason": "SAFETY"}}, "request blocked"),
                (answer(inline(), reason="IMAGE_SAFETY"), "complete Gemini image candidate"),
                ({"candidates": answer(inline())["candidates"] * 2}, "complete Gemini image candidate"),
                (answer(inline(), inline()), "one inline Gemini image"),
                (answer({"fileData": {"fileUri": "https://example.invalid"}}), "inline Gemini image"),
                (answer({"thought": 1, **inline()}), "thought flag"),
                (answer({"thought": True, **inline()}), "missing Gemini image"),
                (answer({"text": media.LEAK}), "missing Gemini image"),
                (answer({"inlineData": {"data": "%%%=", "mimeType": "image/png"}}), "matching base64"),
                (answer({"inlineData": {"data": b64encode(media.PNG).decode() + "\n",
                                        "mimeType": "image/png"}}), "matching base64"),
                (answer(inline(media.JPEG, "image/png")), "matching base64"),
                (answer(inline(b"not an image")), "matching base64"),
                (answer(*[inline()] * 33), "invalid Gemini image parts"),
            ]:
                with self.subTest(error=error):
                    server.body = json.dumps(reply).encode()
                    self.invoke("gemini", MODEL, PROMPT, error=error)
            server.status, server.body = 429, json.dumps({"message": KEY}).encode()
            self.invoke("gemini", MODEL, PROMPT, error="HTTP status 429")

    def test_media_response_limit(self):
        with self.host() as server:
            server.body = json.dumps(dict(answer(inline()), padding="x" * (4 * 1024 * 1024))).encode()
            self.assertEqual(self.invoke("gemini", MODEL, PROMPT).splitlines()[0], "image/png")
            server.size, server.body = 16 * 1024 * 1024 + 1, b""
            self.invoke("gemini", MODEL, PROMPT, error="exceeds 16 MiB")

    def test_response_fake_needs_no_credentials(self):
        with patch.dict(os.environ, {"VELA_ENV": "testing", "HOME": str(self.root)}, clear=True):
            result = self.invoke("fake", json.dumps(answer(inline())))
            self.assertEqual(result.splitlines(), ["image/png", "", b64encode(media.PNG).decode()])


if __name__ == "__main__":
    unittest.main()
