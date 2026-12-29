"""xAI and Ollama named profiles against independent loopback HTTPS endpoints."""

from contextlib import contextmanager, ExitStack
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
from test_services_ai import chat, events
import test_services_http as http
from test_services_production import certificates


PROGRAM = r"""
import ai
import classify
import httpClient
import testing
fn main() {
    op = arg(1)
    if op == "prompt" { print(ai.promptWith(arg(2), arg(3), "São Jorge")?) }
    if op == "tuned" { print(ai.promptUsing(arg(2), "demo-1", "São Jorge", arg(3))?) }
    if op == "fallback" { print(ai.failover(arg(2), "São Jorge")?) }
    if op == "structured" { print(ai.structuredWith(arg(2), "demo-1", "Count", arg(3))?) }
    if op == "embed" { print(ai.embedWith(arg(2), "demo-1", "São Jorge")?) }
    if op == "raw" { print(httpClient.clientRequest(arg(2), "POST", arg(3), arg(4), "{}", 5)?) }
    if op == "decide" {
        island = classify.decide(arg(2), "Is Pico an island?")?
        if island { print("yes") } else { print("no") }
    }
    if op == "stream" {
        ai.streamTo(arg(2), "demo-1", "São Jorge", fn[](piece) {
            print(piece)
            return success("")
        })?
    }
    if op == "fake" {
        testing.preventStrayRequests()?
        testing.serviceReply("ai", "POST", "/chat/completions", 503, "{}")?
        testing.answer("synthetic")?
        print(ai.failover(arg(2), "fake")?)
        print(testing.recorded("ai", "POST")?)
    }
}
"""

HOSTS = ("XAI", "OLLAMA", "AI")
SCHEMA = {"type": "object", "properties": {"answer": {"type": "boolean"}},
          "required": ["answer"], "additionalProperties": False}


def strict(schema):
    return {"type": "json_schema", "json_schema": {"name": "answer", "strict": True, "schema": schema}}


class NamedProfiles(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        SCRATCH.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(prefix="ai-providers-", dir=SCRATCH)
        cls.addClassCleanup(tmp.cleanup)
        cls.root = Path(tmp.name)
        cls.tls = certificates(cls.root)
        cls.program = cls.root / "compiled"
        for name in ("httpClient", "ai", "aiProviders", "classify", "testing"):
            shutil.copyfile(HERE / f"starter/{name}.vel", cls.root / f"{name}.vel")
        (cls.root / "main.vel").write_text(PROGRAM)
        compile_app(cls.root, cls.program)

    @contextmanager
    def hosts(self):
        with ExitStack() as stack:
            env = {"HOME": str(self.root), "TMPDIR": str(self.root), "VELA_ENV": "production"}
            servers = []
            for name in HOSTS:
                server = stack.enter_context(fixture(http.API))
                server.status, server.context, server.size, server.body = 200, self.tls, 0, chat()
                servers.append(server)
                env[f"VELA_{name}_BASE"] = f"https://127.0.0.1:{server.server_address[1]}/v1"
                env[f"VELA_{name}_KEY"] = f"synthetic-{name}-key"
                env[f"VELA_{name}_CA"] = str(self.root / "ca.pem")
            with patch.dict(os.environ, env, clear=True):
                yield servers

    def invoke(self, *args, error=None):
        p = subprocess.run([self.program, *args], cwd=self.root, capture_output=True, timeout=15, text=True)
        self.assertEqual(p.returncode == 0, not error, p.stderr[:500])
        if error:
            self.assertIn(error, p.stderr)
        # Neither a configuration failure nor a provider reply may reveal a key.
        for name in HOSTS:
            self.assertNotIn(f"synthetic-{name}-key", p.stdout + p.stderr)
        return p.stdout.removesuffix("\n")

    def test_named_profiles_use_their_own_settings(self):
        with self.hosts() as (xai, ollama, openai):
            xai.body, ollama.body = chat("Grok"), chat("Local")
            self.assertEqual(self.invoke("prompt", "xai", "grok-4"), "Grok")
            route, headers, payload = xai.commands[-1]
            self.assertEqual(route, "POST /v1/chat/completions HTTP/1.1")
            self.assertEqual(headers["authorization"], "Bearer synthetic-XAI-key")
            self.assertFalse({"x-api-key", "x-goog-api-key", "anthropic-version"} & headers.keys())
            self.assertEqual(payload, {"model": "grok-4", "messages": [{"role": "user", "content": "São Jorge"}]})
            self.assertEqual(self.invoke("prompt", "ollama", "llama3.2:3b"), "Local")
            self.assertEqual(ollama.commands[-1][1]["authorization"], "Bearer synthetic-OLLAMA-key")
            self.assertEqual(ollama.commands[-1][2]["model"], "llama3.2:3b")
            # The Ollama key is optional. VELA_AI_KEY never substitutes for it.
            del os.environ["VELA_OLLAMA_KEY"]
            self.assertEqual(self.invoke("prompt", "ollama", "qwen3:8b"), "Local")
            self.assertNotIn("authorization", ollama.commands[-1][1])
            # The xAI key is required, even when another profile has one.
            del os.environ["VELA_XAI_KEY"]
            self.invoke("prompt", "xai", "grok-4", error="set VELA_XAI_KEY")
            self.assertEqual([len(s.commands) for s in (xai, ollama, openai)], [1, 2, 0])

    def test_https_proxy_root_and_credentials_are_checked_first(self):
        with self.hosts() as servers:
            for setting, value, message in (
                    ("VELA_OLLAMA_BASE", "http://127.0.0.1:11434/v1", "HTTPS base URL"),
                    ("VELA_OLLAMA_BASE", "https://user:secret@127.0.0.1/v1", "HTTPS base URL"),
                    ("VELA_XAI_BASE", "https://127.0.0.1/v1?key=x", "HTTPS base URL"),
                    ("VELA_OLLAMA_CA", "ca.pem", "absolute HTTP CA path"),
                    ("VELA_OLLAMA_CA", str(self.root / "missing.pem"), "invalid HTTP CA"),
                    ("VELA_XAI_KEY", "synthetic-XAI-key\r\nx", "invalid HTTP credential"),
                    ("VELA_OLLAMA_KEY", "synthetic-OLLAMA-key spaced", "invalid HTTP credential")):
                with self.subTest(setting=setting, value=value), patch.dict(os.environ, {setting: value}):
                    self.invoke("prompt", setting.split("_")[1].lower(), "demo-1", error=message)
            # Without its private root, the proxy certificate is untrusted.
            with patch.dict(os.environ):
                del os.environ["VELA_OLLAMA_CA"]
                self.invoke("prompt", "ollama", "demo-1", error="HTTP request failed")
            del os.environ["VELA_OLLAMA_BASE"]
            self.invoke("prompt", "ollama", "demo-1", error="set VELA_OLLAMA_BASE")
            self.assertFalse(any(s.commands for s in servers))

    def test_routes_headers_and_provider_errors(self):
        with self.hosts() as servers:
            xai = servers[0]
            for profile, path in (("xai", "/embeddings"), ("xai", "/responses"),
                                  ("ollama", "/api/chat"), ("ollama", "/embeddings")):
                self.invoke("raw", profile, path, "{}", error="invalid AI route")
            for field in ("Authorization", "X-Api-Key", "X-Goog-Api-Key"):
                self.invoke("raw", "ollama", "/chat/completions", json.dumps({field: "Bearer other"}),
                            error="reserved HTTP header")
            self.invoke("raw", "XAI", "/chat/completions", "{}", error="unknown HTTP client")
            self.invoke("prompt", "grok", "grok-4", error="invalid AI provider")
            self.invoke("prompt", "ollama", "", error="invalid AI provider")
            for name in ("xai", "ollama"):
                self.invoke("embed", name, error="embeddings require")
            self.assertFalse(any(s.commands for s in servers))
            # A provider body that echoes a credential never reaches the caller.
            xai.status, xai.body = 401, b'{"error":{"message":"bad key synthetic-XAI-key"}}'
            self.invoke("prompt", "xai", "grok-4", error="HTTP status 401")
            self.assertEqual([len(s.commands) for s in servers], [1, 0, 0])

    def test_failover_and_classification(self):
        chain = json.dumps([{"provider": "xai", "model": "grok-4"}, {"provider": "ollama", "model": "llama3.2"},
                            {"provider": "openai", "model": "demo-1"}])
        with self.hosts() as (xai, ollama, openai):
            xai.status, ollama.status, openai.body = 429, 503, chat("Open")
            self.assertEqual(json.loads(self.invoke("fallback", chain)),
                             {"provider": "openai", "model": "demo-1", "text": "Open"})
            xai.status, ollama.status, ollama.body = 503, 200, chat("Local")
            self.assertEqual(json.loads(self.invoke("fallback", chain)),
                             {"provider": "ollama", "model": "llama3.2", "text": "Local"})
            # Only Groq defines 498 as a capacity signal.
            xai.status = 498
            self.invoke("fallback", chain, error="HTTP status 498")
            self.assertEqual([len(s.commands) for s in (xai, ollama, openai)], [3, 2, 1])
            plan = json.dumps([{"provider": "ollama", "model": "llama3.2"}, {"provider": "xai", "model": "grok-4"}])
            ollama.status, xai.status, xai.body = 503, 200, chat('{"answer":true}')
            self.assertEqual(self.invoke("decide", plan), "yes")
            for server in (ollama, xai):
                self.assertEqual(server.commands[-1][2]["response_format"], strict(SCHEMA))
            xai.body = chat('{"answer":"yes"}')
            self.invoke("decide", plan, error="schema")
            # Every entry is checked before the first provider receives the question.
            self.invoke("decide", json.dumps([{"provider": "ollama", "model": "m"}, {"provider": "deepseek", "model": "d"}]),
                        error="structured output is unavailable")
            self.assertEqual([len(s.commands) for s in (xai, ollama, openai)], [5, 4, 1])

    def test_structured_output_and_controls(self):
        schema = {"type": "object", "properties": {"count": {"type": "integer"}},
                  "required": ["count"], "additionalProperties": False}
        with self.hosts() as (xai, ollama, openai):
            xai.body, ollama.body = chat('{"count":3}'), chat('{"count":4}')
            self.assertEqual(json.loads(self.invoke("structured", "xai", json.dumps(schema))), {"count": 3})
            self.assertEqual(json.loads(self.invoke("structured", "ollama", json.dumps(schema))), {"count": 4})
            for server in (xai, ollama):
                self.assertEqual(server.commands[-1][2]["response_format"], strict(schema))
            ollama.body = chat('{"count":"4"}')
            self.invoke("structured", "ollama", json.dumps(schema), error="schema")
            xai.body = ollama.body = chat()
            tuned = json.dumps({"maxTokens": 64, "temperature": 0.5})
            for name in ("xai", "ollama"):
                self.assertEqual(self.invoke("tuned", name, tuned), "OK")
            fields = ("max_completion_tokens", "max_tokens", "temperature")
            self.assertEqual({k: xai.commands[-1][2].get(k) for k in fields},
                             {"max_completion_tokens": 64, "max_tokens": None, "temperature": 0.5})
            self.assertEqual({k: ollama.commands[-1][2].get(k) for k in fields},
                             {"max_completion_tokens": None, "max_tokens": 64, "temperature": 0.5})
            for options, message in (('{"temperature":2.5}', "temperature from 0 to 2"),
                                     ('{"maxTokens":0}', "maxTokens"), ('{"top_p":1}', "unknown AI response")):
                for name in ("xai", "ollama"):
                    self.invoke("tuned", name, options, error=message)
            self.assertEqual([len(s.commands) for s in (xai, ollama, openai)], [2, 3, 0])

    def test_streams_terminate_and_hide_reasoning(self):
        with self.hosts() as (xai, ollama, openai):
            xai.events = ollama.events = True
            xai.body = events({"choices": [{"index": 0, "delta": {"role": "assistant", "content": ""}}]},
                              {"choices": [{"index": 0, "delta": {"reasoning_content": "hidden"}}]},
                              {"choices": [{"index": 0, "delta": {"content": "Gr"}}]},
                              {"choices": [{"index": 0, "delta": {"content": "ok"}, "finish_reason": "stop"}],
                               "usage": {"total_tokens": 3}}, "[DONE]")
            self.assertEqual(self.invoke("stream", "xai"), "Gr\nok")
            ollama.body = events(
                {"choices": [{"index": 0, "delta": {"role": "assistant", "content": "", "reasoning": "hidden"},
                              "finish_reason": None}]},
                {"choices": [{"index": 0, "delta": {"role": "assistant", "content": "Local"}, "finish_reason": None}]},
                {"choices": [{"index": 0, "delta": {"role": "assistant", "content": ""}, "finish_reason": "stop"}]},
                "[DONE]")
            del os.environ["VELA_OLLAMA_KEY"]
            self.assertEqual(self.invoke("stream", "ollama"), "Local")
            for server in (xai, ollama):
                route, headers, payload = server.commands[-1]
                self.assertEqual(route, "POST /v1/chat/completions HTTP/1.1")
                self.assertEqual(headers["accept"], "text/event-stream")
                self.assertTrue(payload["stream"])
            self.assertEqual(xai.commands[-1][1]["authorization"], "Bearer synthetic-XAI-key")
            self.assertNotIn("authorization", ollama.commands[-1][1])
            ollama.body = events({"choices": [{"delta": {"content": "cut"}, "finish_reason": "length"}]}, "[DONE]")
            self.invoke("stream", "ollama", error="incomplete chat response")
            ollama.body = events({"choices": [{"delta": {"content": "Local"}, "finish_reason": "stop"}]})
            self.invoke("stream", "ollama", error="event stream ended")
            xai.body = events({"choices": [{"delta": {"content": "Gr"}}]},
                              {"error": {"message": "bad key synthetic-XAI-key"}})
            self.invoke("stream", "xai", error="AI stream error")
            self.assertFalse(openai.commands)

    def test_fakes_need_testing_but_no_credentials(self):
        chain = json.dumps([{"provider": "xai", "model": "grok-4"}, {"provider": "ollama", "model": "llama3.2"}])
        with self.hosts() as servers:
            self.invoke("fake", chain, error="VELA_ENV=testing")
            for name in ("XAI", "OLLAMA"):
                del os.environ[f"VELA_{name}_KEY"], os.environ[f"VELA_{name}_BASE"]
            os.environ["VELA_ENV"] = "testing"
            answer, rows = self.invoke("fake", chain).splitlines()
            self.assertEqual(json.loads(answer), {"provider": "ollama", "model": "llama3.2", "text": "synthetic"})
            self.assertEqual([(r["target"], json.loads(r["payload"])["model"]) for r in json.loads(rows)],
                             [("/chat/completions", "grok-4"), ("/chat/completions", "llama3.2")])
            self.assertFalse(any(s.commands for s in servers))


if __name__ == "__main__":
    unittest.main()
