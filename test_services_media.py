"""Compiled OpenAI image, speech and transcription adapters against loopback HTTPS."""

from base64 import b64decode, b64encode
from contextlib import contextmanager
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from build import HERE, SCRATCH, compile_app
from test_services import fixture, Relay
from test_services_production import certificates


PROGRAM = r"""
import httpClient
import media
import testing
fn main() {
    op = arg(1)
    if op == "image" {
        options = media.imageOptions()
        options.size = arg(3)
        options.format = arg(4)
        options.background = arg(5)
        picture = media.imageWith(arg(2), "São Jorge lighthouse", options)?
        print(picture.mime)
        print(picture.revisedPrompt)
        print(picture.base64)
    }
    if op == "speech" {
        options = media.speechOptions(arg(3))
        options.format = arg(4)
        options.speed = arg(5)
        options.instructions = arg(6)
        sound = media.speechWith(arg(2), "Olá, São Jorge", options)?
        print(sound.mime)
        print(sound.base64)
    }
    if op == "transcribe" {
        options = media.transcriptOptions()
        options.language = arg(5)
        options.temperature = arg(6)
        print(media.transcribeWith(arg(2), arg(3), arg(4), options)?)
    }
    if op == "huge" {
        audio = "AAAA"
        for i in 0..23 { audio = audio + audio }
        print(media.transcribe("whisper-1", "wav", audio)?)
    }
    if op == "raw" { print(httpClient.clientRequest("ai", "POST", arg(2), "{}", "{}", 5)?) }
    if op == "fake" {
        testing.preventStrayRequests()?
        testing.serviceReply("ai", "POST", "/audio/speech", 200, "ID3 synthetic")?
        testing.serviceReply("ai", "POST", "/audio/transcriptions", 200, "{\"text\":\"synthetic\"}")?
        sound = media.speech("tts-1", "fake", "alloy")?
        print(sound.base64)
        print(media.transcribe("whisper-1", "wav", sound.base64)?)
        print(testing.recorded("ai", "POST")?)
    }
}
"""

KEY = "synthetic-media-key"
LEAK = "provider-echo"
PNG = b"\x89PNG\r\n\x1a\n" + bytes(range(256))
JPEG = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00"
MP3 = b"ID3\x04\x00\x00\x00\x00\x00\x00\xff\xfb\x90\x64"
# Synthetic audio holds CRLF, a boundary-like prefix, NUL and invalid UTF-8.
AUDIO = b"RIFF\x24\x00\x00\x00WAVEfmt " + b"\r\n--vela-\x00\xff" * 8
DISPOSITION = b"\r\nContent-Disposition: form-data; "


def generated(*images, **extra):
    rows = [{"b64_json": i if isinstance(i, str) else b64encode(i).decode(), **extra} for i in images]
    return json.dumps({"created": 1, "data": rows}).encode()


class Media(Relay):
    """Record raw request bytes and reply with a configured status, type and body."""

    def setup(self):
        self.rfile = None
        try:
            super().setup()
        except OSError:
            pass  # A client that rejects the certificate never sends a request.

    def finish(self):
        if self.rfile:
            super().finish()

    def handle(self):
        if not self.rfile:
            return
        request = self.rfile.readline().decode().strip()
        headers = {}
        for line in self.rfile:
            if line == b"\r\n":
                break
            key, value = line.decode().split(":", 1)
            headers[key.lower()] = value.strip()
        body = self.rfile.read(int(headers.get("content-length", 0)))
        server = self.server
        server.commands.append((request, headers, body))
        mime = f"Content-Type: {server.type}\r\n" if server.type else ""
        self.wfile.write(f"HTTP/1.1 {server.status} Test\r\nContent-Length: {server.size or len(server.body)}\r\n"
                         f"{mime}Connection: close\r\n\r\n".encode() + server.body)


class MediaProviders(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        SCRATCH.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(prefix="media-", dir=SCRATCH)
        cls.addClassCleanup(tmp.cleanup)
        cls.root = Path(tmp.name)
        cls.tls = certificates(cls.root)
        # A second, unrelated private root for the trust failure case.
        cls.other = cls.root / "other"
        cls.other.mkdir()
        certificates(cls.other)
        cls.program = cls.root / "compiled"
        for name in ("httpClient", "media", "testing"):
            shutil.copyfile(HERE / f"starter/{name}.vel", cls.root / f"{name}.vel")
        (cls.root / "main.vel").write_text(PROGRAM)
        compile_app(cls.root, cls.program)

    @contextmanager
    def host(self):
        with fixture(Media) as server:
            server.status, server.context, server.size = 200, self.tls, 0
            server.type, server.body = "application/json", b"{}"
            env = {"HOME": str(self.root), "TMPDIR": str(self.root), "VELA_ENV": "production",
                   "VELA_AI_BASE": f"https://127.0.0.1:{server.server_address[1]}/v1",
                   "VELA_AI_KEY": KEY, "VELA_AI_CA": str(self.root / "ca.pem")}
            with patch.dict(os.environ, env, clear=True):
                yield server

    def invoke(self, *args, error=None):
        p = subprocess.run([self.program, *args], cwd=self.root, capture_output=True, timeout=30, text=True)
        self.assertEqual(p.returncode == 0, not error, p.stderr[:500])
        if error:
            self.assertIn(error, p.stderr)
        # Neither the credential nor a provider's error document reaches output.
        self.assertNotIn(KEY, p.stdout + p.stderr)
        self.assertNotIn(LEAK, p.stdout + p.stderr)
        return p.stdout.removesuffix("\n")

    def form(self, headers, body):
        kind, _, boundary = headers["content-type"].partition("; boundary=")
        self.assertEqual(kind, "multipart/form-data")
        self.assertRegex(boundary, r"^vela-[0-9a-f]{32}$")
        chunks = body.split(b"--" + boundary.encode())
        self.assertEqual((chunks[0], chunks[-1]), (b"", b"--\r\n"))
        fields = []
        for chunk in chunks[1:-1]:
            self.assertTrue(chunk.startswith(DISPOSITION) and chunk.endswith(b"\r\n"), chunk[:80])
            head, _, value = chunk[len(DISPOSITION):-2].partition(b"\r\n\r\n")
            fields.append((head.decode(), value))
        return fields

    def test_image_generation(self):
        with self.host() as server:
            server.body = generated(PNG, revised_prompt="A calm lighthouse")
            mime, revised, data = self.invoke("image", "gpt-image-1", "1024x1024", "png", "transparent").split("\n")
            self.assertEqual((mime, revised, b64decode(data, validate=True)), ("image/png", "A calm lighthouse", PNG))
            route, headers, body = server.commands[-1]
            self.assertEqual(route, "POST /v1/images/generations HTTP/1.1")
            self.assertEqual(headers["authorization"], "Bearer " + KEY)
            self.assertEqual(headers["content-type"], "application/json")
            self.assertEqual(json.loads(body), {"model": "gpt-image-1", "prompt": "São Jorge lighthouse", "n": 1,
                                                "size": "1024x1024", "output_format": "png",
                                                "background": "transparent"})
            # DALL-E defaults to a hosted URL, so the adapter asks for inline base64.
            server.body = generated(JPEG)
            mime, revised, data = self.invoke("image", "dall-e-3", "1792x1024").split("\n")
            self.assertEqual((mime, revised, b64decode(data, validate=True)), ("image/jpeg", "", JPEG))
            self.assertEqual(json.loads(server.commands[-1][2]),
                             {"model": "dall-e-3", "prompt": "São Jorge lighthouse", "n": 1, "size": "1792x1024",
                              "response_format": "b64_json"})

    def test_image_output_is_verified(self):
        encoded = b64encode(PNG).decode()
        with self.host() as server:
            for reply, message in ((b'{"data":[{"url":"https://images.invalid/a.png"}]}', "base64 PNG"),
                                   (generated(encoded[:-1]), "base64 PNG"),
                                   (generated(encoded + "\n"), "base64 PNG"),
                                   (generated(b"GIF89a synthetic"), "base64 PNG"),
                                   (generated(PNG, PNG), "one generated image"),
                                   (b'{"data":[]}', "one generated image"),
                                   (b"[]", "one generated image")):
                with self.subTest(reply=reply[:60]):
                    server.body = reply
                    self.invoke("image", "gpt-image-1", error=message)
            server.body = generated(PNG)
            self.invoke("image", "gpt-image-1", "", "webp", error="does not match the requested format")
            server.status, server.body = 400, json.dumps({"error": {"message": LEAK + " São Jorge"}}).encode()
            self.invoke("image", "gpt-image-1", error="HTTP status 400")
            sent = len(server.commands)
            for args, message in ((("gpt-image-1", "999x999"), "unsupported image size"),
                                  (("gpt-image-1", "1024x1024,auto"), "unsupported image size"),
                                  (("gpt-image-1", "", "gif"), "unsupported image format"),
                                  (("gpt-image-1", "", "", "clear"), "unsupported image background"),
                                  (("gpt-image-1", "", "jpeg", "transparent"), "png or webp"),
                                  (("dall-e-3", "", "png"), "only size and quality"),
                                  (("gpt image",), "invalid image model")):
                with self.subTest(args=args):
                    self.invoke("image", *args, error=message)
            self.assertEqual(len(server.commands), sent)

    def test_speech_returns_binary_audio(self):
        with self.host() as server:
            server.type, server.body = "audio/mpeg", MP3
            mime, data = self.invoke("speech", "gpt-4o-mini-tts", "coral", "", "1.25", "Calm").split("\n")
            self.assertEqual((mime, b64decode(data, validate=True)), ("audio/mpeg", MP3))
            route, headers, body = server.commands[-1]
            self.assertEqual(route, "POST /v1/audio/speech HTTP/1.1")
            self.assertEqual(headers["authorization"], "Bearer " + KEY)
            self.assertEqual(json.loads(body), {"model": "gpt-4o-mini-tts", "input": "Olá, São Jorge",
                                                "voice": "coral", "response_format": "mp3", "speed": 1.25,
                                                "instructions": "Calm"})
            # Media replies may exceed the 4 MiB limit for ordinary text responses.
            server.type, server.body = "audio/wav", b"RIFF" + bytes(4 * 1024 * 1024)
            mime, data = self.invoke("speech", "tts-1", "alloy", "wav").split("\n")
            self.assertEqual((mime, b64decode(data, validate=True)), ("audio/wav", server.body))
            self.assertEqual(json.loads(server.commands[-1][2]), {"model": "tts-1", "input": "Olá, São Jorge",
                                                                  "voice": "alloy", "response_format": "wav"})
            server.size, server.body = 16 * 1024 * 1024 + 1, MP3
            self.invoke("speech", "tts-1", "alloy", error="exceeds 16 MiB")
            server.size, server.type, server.body = 0, "application/json", json.dumps({"error": LEAK}).encode()
            for server.type in ("application/json", "", "audio/", "audio/not audio", "application/octet-stream-json"):
                with self.subTest(mime=server.type):
                    self.invoke("speech", "tts-1", "alloy", error="expected an audio response")
            server.type, server.body = "Application/Octet-Stream ; name=test", MP3
            self.assertEqual(b64decode(self.invoke("speech", "tts-1", "alloy").split("\n")[1]), MP3)
            server.status, server.type = 401, "audio/mpeg"
            self.invoke("speech", "tts-1", "alloy", error="HTTP status 401")
            sent = len(server.commands)
            for args, message in ((("tts-1", "Alloy"), "invalid speech voice"),
                                  (("tts-1", ""), "invalid speech voice"),
                                  (("tts-1", "alloy", "ogg"), "unsupported speech format"),
                                  (("tts-1", "alloy", "", "4.5"), "speed from 0.25 to 4"),
                                  (("tts-1", "alloy", "", "0.2"), "speed from 0.25 to 4"),
                                  (("tts-1", "alloy", "", "1.234"), "speed from 0.25 to 4"),
                                  (("tts-1", "alloy", "", "1e0"), "speed from 0.25 to 4"),
                                  (("tts-1", "alloy", "", "", "é" * 4097), "instructions exceed"),
                                  (("tts 1", "alloy"), "invalid speech model")):
                with self.subTest(args=args[:5]):
                    self.invoke("speech", *args, error=message)
            self.assertEqual(len(server.commands), sent)

    def test_transcription_uploads_multipart(self):
        audio = b64encode(AUDIO).decode()
        with self.host() as server:
            server.body = json.dumps({"text": "Olá, São Jorge", "usage": {"type": "duration", "seconds": 2}}).encode()
            self.assertEqual(self.invoke("transcribe", "gpt-4o-transcribe", "wav", audio, "pt", "0.2"),
                             "Olá, São Jorge")
            route, headers, body = server.commands[-1]
            self.assertEqual(route, "POST /v1/audio/transcriptions HTTP/1.1")
            self.assertEqual(headers["authorization"], "Bearer " + KEY)
            self.assertEqual(self.form(headers, body), [
                ('name="model"', b"gpt-4o-transcribe"), ('name="language"', b"pt"),
                ('name="temperature"', b"0.2"), ('name="response_format"', b"json"),
                ('name="file"; filename="audio.wav"\r\nContent-Type: audio/wav', AUDIO)])
            self.assertEqual(self.invoke("transcribe", "whisper-1", "m4a", audio), "Olá, São Jorge")
            self.assertEqual(self.form(*server.commands[-1][1:]), [
                ('name="model"', b"whisper-1"), ('name="response_format"', b"json"),
                ('name="file"; filename="audio.m4a"\r\nContent-Type: audio/mp4', AUDIO)])
            server.body = json.dumps({"text": r"a\u0000b"}).encode()
            self.assertEqual(self.invoke("transcribe", "whisper-1", "wav", audio), r"a\u0000b")
            for reply in (b'{"text":5}', b"[]", b"not json", json.dumps({"text": "a\0b"}).encode()):
                server.body = reply
                self.invoke("transcribe", "whisper-1", "wav", audio, error="expected transcription text")
            server.status, server.body = 413, json.dumps({"error": LEAK}).encode()
            self.invoke("transcribe", "whisper-1", "wav", audio, error="HTTP status 413")
            sent = len(server.commands)
            for args, message in ((("whisper-1", "exe", audio), "unsupported audio format"),
                                  (("whisper-1", "../wav", audio), "unsupported audio format"),
                                  (("whisper-1", "wav", audio[:-1]), "expected base64 audio"),
                                  (("whisper-1", "wav", audio + "\n"), "expected base64 audio"),
                                  (("whisper-1", "wav", "AP9="), "expected base64 audio"),
                                  (("whisper-1", "wav", "AP8_"), "expected base64 audio"),
                                  (("whisper-1", "wav", ""), "expected base64 audio"),
                                  (("whisper-1", "wav", audio, "eng"), "two-letter"),
                                  (("whisper-1", "wav", audio, "PT"), "two-letter"),
                                  (("whisper-1", "wav", audio, "", "1.5"), "temperature from 0 to 1"),
                                  (("whisper-1", "wav", audio, "", "-1"), "temperature from 0 to 1"),
                                  (("", "wav", audio), "invalid transcription model")):
                with self.subTest(args=args[:2] + args[3:]):
                    self.invoke("transcribe", *args, error=message)
            self.invoke("huge", error="audio exceeds 16 MiB")
            self.assertEqual(len(server.commands), sent)

    def test_trusted_endpoint_credentials_and_tls(self):
        with self.host() as server:
            server.type, server.body = "audio/mpeg", MP3
            # Ordinary AI requests cannot reach media routes with the openai key.
            for path in ("/audio/speech", "/images/generations", "/audio/transcriptions"):
                self.invoke("raw", path, error="invalid AI route")
            base = os.environ["VELA_AI_BASE"]
            for value in ("http://127.0.0.1/v1", base.replace("127.0.0.1", "user:secret@127.0.0.1"), base + "?x=1"):
                with patch.dict(os.environ, VELA_AI_BASE=value):
                    self.invoke("speech", "tts-1", "alloy", error="HTTPS base URL")
            with patch.dict(os.environ, VELA_AI_CA="ca.pem"):
                self.invoke("speech", "tts-1", "alloy", error="absolute HTTP CA path")
            with patch.dict(os.environ, VELA_AI_CA=str(self.root / "missing.pem")):
                self.invoke("speech", "tts-1", "alloy", error="invalid HTTP CA")
            with patch.dict(os.environ, VELA_AI_CA=str(self.other / "ca.pem")):
                self.invoke("speech", "tts-1", "alloy", error="HTTP request failed")
                self.invoke("transcribe", "whisper-1", "wav", b64encode(AUDIO).decode(), error="HTTP request failed")
            with patch.dict(os.environ, VELA_AI_KEY="bad\r\nvalue"):
                self.invoke("speech", "tts-1", "alloy", error="invalid HTTP credential")
            del os.environ["VELA_AI_KEY"]
            self.invoke("image", "gpt-image-1", error="set VELA_AI_KEY")
            self.assertEqual(server.commands, [])

    def test_fakes_need_testing_but_no_credentials(self):
        with self.host() as server:
            self.invoke("fake", error="VELA_ENV=testing")
            for name in ("BASE", "KEY", "CA"):
                del os.environ["VELA_AI_" + name]
            os.environ["VELA_ENV"] = "testing"
            encoded, text, rows = self.invoke("fake").split("\n")
            self.assertEqual((b64decode(encoded, validate=True), text), (b"ID3 synthetic", "synthetic"))
            speech, upload = json.loads(rows)
            self.assertEqual((speech["target"], upload["target"]), ("/audio/speech", "/audio/transcriptions"))
            self.assertEqual(json.loads(speech["payload"]), {"model": "tts-1", "input": "fake", "voice": "alloy",
                                                             "response_format": "mp3"})
            # The record describes the upload without carrying the audio bytes.
            self.assertEqual(json.loads(upload["payload"]),
                             {"model": "whisper-1", "file": {"name": "audio.wav", "type": "audio/wav", "bytes": 13}})
            self.assertEqual(server.commands, [])


if __name__ == "__main__":
    unittest.main()
