"""Compiled ElevenLabs speech and transcription adapters against loopback HTTPS."""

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
from test_services import fixture
from test_services_media import AUDIO, DISPOSITION, LEAK, MP3, Media
from test_services_production import certificates


PROGRAM = r"""
import httpClient
import media
import testing
fn main() {
    op = arg(1)
    if op == "speech" {
        options = media.voiceOptions()
        options.format = arg(4)
        options.language = arg(5)
        options.stability = arg(6)
        options.similarity = arg(7)
        options.speed = arg(8)
        sound = media.elevenlabsSpeechWith(arg(2), "Olá, São Jorge", arg(3), options)?
        print(sound.mime)
        print(sound.base64)
    }
    if op == "transcribe" {
        options = media.scribeOptions()
        options.language = arg(5)
        options.diarize = arg(6) == "diarize"
        print(media.elevenlabsTranscribeWith(arg(2), arg(3), arg(4), options)?)
    }
    if op == "openai" { print(media.transcribe("whisper-1", "wav", arg(2))?) }
    if op == "raw" { print(httpClient.clientRequest("elevenlabs", "POST", arg(2), "{}", "{}", 5)?) }
    if op == "fake" {
        testing.preventStrayRequests()?
        testing.serviceReply("ai", "POST", "/v1/text-to-speech/VOICE1?output_format=mp3_44100_128", 200,
            "ID3 synthetic")?
        testing.serviceReply("ai", "POST", "/v1/speech-to-text", 200, "{\"text\":\"synthetic\"}")?
        sound = media.elevenlabsSpeech("eleven_multilingual_v2", "fake", "VOICE1")?
        print(sound.base64)
        print(media.elevenlabsTranscribe("scribe_v1", "wav", sound.base64)?)
        print(testing.recorded("ai", "POST")?)
    }
}
"""

KEY = "synthetic-eleven-key"
OPENAI = "synthetic-openai-key"
VOICE = "21m00Tcm4TlvDq8ikWAM"


class ElevenLabs(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        SCRATCH.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(prefix="eleven-", dir=SCRATCH)
        cls.addClassCleanup(tmp.cleanup)
        cls.root = Path(tmp.name)
        cls.tls = certificates(cls.root)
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
                   "VELA_ELEVENLABS_BASE": f"https://127.0.0.1:{server.server_address[1]}",
                   "VELA_ELEVENLABS_KEY": KEY, "VELA_ELEVENLABS_CA": str(self.root / "ca.pem")}
            with patch.dict(os.environ, env, clear=True):
                yield server

    def invoke(self, *args, error=None):
        p = subprocess.run([self.program, *args], cwd=self.root, capture_output=True, timeout=30, text=True)
        self.assertEqual(p.returncode == 0, not error, p.stderr[:500])
        if error:
            self.assertIn(error, p.stderr)
        for secret in (KEY, OPENAI, LEAK):
            self.assertNotIn(secret, p.stdout + p.stderr)
        return p.stdout.removesuffix("\n")

    def speech(self, *rest, voice=VOICE, error=None):
        args = (list(rest) + [""] * 5)[:5]
        return self.invoke("speech", "eleven_multilingual_v2", voice, *args, error=error)

    def test_speech_wire_format(self):
        with self.host() as server:
            server.type, server.body = "audio/mpeg", MP3
            mime, data = self.speech("", "pt", "0.5", "0.75", "1.1").split("\n")
            self.assertEqual((mime, b64decode(data, validate=True)), ("audio/mpeg", MP3))
            route, headers, body = server.commands[-1]
            self.assertEqual(route, f"POST /v1/text-to-speech/{VOICE}?output_format=mp3_44100_128 HTTP/1.1")
            self.assertEqual((headers["xi-api-key"], headers["content-type"]), (KEY, "application/json"))
            self.assertNotIn("authorization", headers)
            self.assertEqual(json.loads(body), {"text": "Olá, São Jorge", "model_id": "eleven_multilingual_v2",
                                                "language_code": "pt",
                                                "voice_settings": {"stability": 0.5, "similarity_boost": 0.75,
                                                                   "speed": 1.1}})
            # Defaults send no optional fields. PCM accepts a generic binary type.
            server.type, server.body = "application/octet-stream", b"\x00\x01\xff\xfe"
            mime, data = self.speech("pcm_24000").split("\n")
            self.assertEqual((mime, b64decode(data)), ("audio/pcm", b"\x00\x01\xff\xfe"))
            route, _, body = server.commands[-1]
            self.assertEqual(route, f"POST /v1/text-to-speech/{VOICE}?output_format=pcm_24000 HTTP/1.1")
            self.assertEqual(json.loads(body), {"text": "Olá, São Jorge", "model_id": "eleven_multilingual_v2"})

    def test_speech_rejects_input_and_replies(self):
        with self.host() as server:
            for rest, voice, message in ((("mp3_1",), VOICE, "unsupported speech format"),
                                         (("mp3_44100_128,pcm_8000",), VOICE, "unsupported speech format"),
                                         (("", "PT"), VOICE, "two-letter"),
                                         (("", "", "1.5"), VOICE, "stability from 0 to 1"),
                                         (("", "", "", "-1"), VOICE, "similarity from 0 to 1"),
                                         (("", "", "", "", "0.5"), VOICE, "speed from 0.7 to 1.2"),
                                         (("", "", "", "", "1e0"), VOICE, "speed from 0.7 to 1.2"),
                                         ((), "../voices", "invalid ElevenLabs voice"),
                                         ((), "a?output_format=pcm_8000", "invalid ElevenLabs voice"),
                                         ((), "", "invalid ElevenLabs voice")):
                with self.subTest(rest=rest, voice=voice):
                    self.speech(*rest, voice=voice, error=message)
            self.assertEqual(server.commands, [])
            # A JSON or failed reply is redacted, even when it echoes input.
            server.body = json.dumps({"detail": LEAK}).encode()
            self.speech(error="expected an audio response")
            server.status = 401
            self.speech(error="HTTP status 401")
            self.assertEqual(len(server.commands), 2)

    def test_transcription_wire_format(self):
        with self.host() as server:
            server.body = json.dumps({"language_code": "por", "language_probability": 0.98,
                                      "text": "Olá\nSão Jorge", "words": []}).encode()
            audio = b64encode(AUDIO).decode()
            self.assertEqual(self.invoke("transcribe", "scribe_v1", "wav", audio, "por", "diarize"), "Olá\nSão Jorge")
            route, headers, body = server.commands[-1]
            self.assertEqual(route, "POST /v1/speech-to-text HTTP/1.1")
            self.assertEqual(headers["xi-api-key"], KEY)
            self.assertNotIn("authorization", headers)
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
            self.assertEqual(fields, [('name="model_id"', b"scribe_v1"), ('name="language_code"', b"por"),
                                      ('name="diarize"', b"true"), ('name="tag_audio_events"', b"true"),
                                      ('name="file"; filename="audio.wav"\r\nContent-Type: audio/wav', AUDIO)])
            for args, message in ((("scribe_v1", "wav", audio, "PT"), "ISO-639-3"),
                                  (("scribe_v1", "wav", audio, "port"), "ISO-639-3"),
                                  (("scribe_v1", "exe", audio), "unsupported audio format"),
                                  (("scribe_v1", "wav", "not base64"), "expected base64 audio"),
                                  (("", "wav", audio), "invalid transcription model")):
                with self.subTest(args=args[:2] + args[3:]):
                    self.invoke("transcribe", *args, error=message)
            server.body = json.dumps({"detail": LEAK}).encode()
            self.invoke("transcribe", "scribe_v1", "wav", audio, error="expected transcription text")
            self.assertEqual(len(server.commands), 2)

    def test_independent_profile_and_tls(self):
        with self.host() as server:
            server.type, server.body = "audio/mpeg", MP3
            # The generic client cannot reach ElevenLabs routes or any other route.
            for path in ("/v1/speech-to-text", f"/v1/text-to-speech/{VOICE}", "/chat/completions"):
                self.invoke("raw", path, error="invalid AI route")
            base = os.environ["VELA_ELEVENLABS_BASE"]
            for value in ("http://127.0.0.1", base.replace("127.0.0.1", "user:secret@127.0.0.1"), base + "?x=1"):
                with patch.dict(os.environ, VELA_ELEVENLABS_BASE=value):
                    self.speech(error="HTTPS base URL")
            with patch.dict(os.environ, VELA_ELEVENLABS_CA="ca.pem"):
                self.speech(error="absolute HTTP CA path")
            with patch.dict(os.environ, VELA_ELEVENLABS_CA=str(self.root / "missing.pem")):
                self.speech(error="invalid HTTP CA")
            with patch.dict(os.environ, VELA_ELEVENLABS_CA=str(self.other / "ca.pem")):
                self.speech(error="HTTP request failed")
                self.invoke("transcribe", "scribe_v1", "wav", b64encode(AUDIO).decode(), error="HTTP request failed")
            with patch.dict(os.environ, VELA_ELEVENLABS_KEY="bad\r\nvalue"):
                self.speech(error="invalid HTTP credential")
            # OpenAI settings never stand in for ElevenLabs, nor the reverse.
            del os.environ["VELA_ELEVENLABS_KEY"]
            with patch.dict(os.environ, VELA_AI_KEY=OPENAI):
                self.speech(error="set VELA_ELEVENLABS_KEY")
            for name in ("BASE", "CA"):
                del os.environ["VELA_ELEVENLABS_" + name]
            with patch.dict(os.environ, VELA_AI_BASE=base, VELA_AI_KEY=OPENAI, VELA_AI_CA=str(self.root / "ca.pem")):
                self.speech(error="set VELA_ELEVENLABS_BASE")
            with patch.dict(os.environ, VELA_ELEVENLABS_BASE=base, VELA_ELEVENLABS_KEY=KEY,
                            VELA_ELEVENLABS_CA=str(self.root / "ca.pem")):
                self.invoke("openai", b64encode(AUDIO).decode(), error="set VELA_AI_BASE")
            self.assertEqual(server.commands, [])

    def test_fakes_need_testing_but_no_credentials(self):
        with self.host() as server:
            self.invoke("fake", error="VELA_ENV=testing")
            for name in ("BASE", "KEY", "CA"):
                del os.environ["VELA_ELEVENLABS_" + name]
            os.environ["VELA_ENV"] = "testing"
            encoded, text, rows = self.invoke("fake").split("\n")
            self.assertEqual((b64decode(encoded, validate=True), text), (b"ID3 synthetic", "synthetic"))
            speech, upload = json.loads(rows)
            self.assertEqual((speech["target"], upload["target"]),
                             ("/v1/text-to-speech/VOICE1?output_format=mp3_44100_128", "/v1/speech-to-text"))
            self.assertEqual(json.loads(speech["payload"]), {"text": "fake", "model_id": "eleven_multilingual_v2"})
            self.assertEqual(json.loads(upload["payload"]),
                             {"model_id": "scribe_v1", "diarize": "false", "tag_audio_events": "true",
                              "file": {"name": "audio.wav", "type": "audio/wav", "bytes": 13}})
            self.assertEqual(server.commands, [])


if __name__ == "__main__":
    unittest.main()
