"""Compiled text adapters against independent loopback HTTPS endpoints."""

from contextlib import contextmanager, ExitStack
import json
import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

from build import HERE, SCRATCH, compile_app
from test_services import fixture
import test_services_http as http
from test_services_production import certificates


PROGRAM = r"""
import ai
import agent
import httpClient
import json
import testing
fn main() {
    op = arg(1)
    if op == "prompt" { print(ai.promptWith(arg(2), arg(3), "São Jorge")?) }
    if op == "tuned" { print(ai.promptUsing(arg(2), arg(3), "São Jorge", arg(4))?) }
    if op == "fallback" { print(ai.failover(arg(2), "São Jorge")?) }
    if op == "fallbackUsing" { print(ai.failoverUsing(arg(2), "São Jorge", arg(3))?) }
    if op == "structured" { print(ai.structuredWith(arg(2), "demo-1", "Count", arg(3))?) }
    if op == "embed" { print(ai.embedWith(arg(2), arg(3), "São Jorge")?) }
    if op == "raw" { print(httpClient.clientRequest(arg(2), "POST", arg(3), arg(4), "{}", 5)?) }
    if op == "stream" {
        stop = arg(3)
        ai.streamUsing(arg(2), "demo-1", "São Jorge", arg(4), fn[stop](piece) {
            if stop == "cancel" { return failure("consumer stopped") }
            print(piece)
            return success("")
        })?
    }
    if op == "fakeCompatible" {
        testing.preventStrayRequests()?
        testing.serviceReply("ai", "POST", "/chat/completions", 429, "{}")?
        testing.answer("synthetic")?
        print(ai.failover(arg(2), "fake")?)
        print(testing.recorded("ai", "POST")?)
    }
    if op == "fakeStream" {
        testing.preventStrayRequests()?
        testing.serviceReply("ai", "POST", "/chat/completions", 200, arg(3))?
        ai.streamTo(arg(2), "demo-1", "fake", fn[](piece) {
            print(piece)
            return success("")
        })?
    }
    if op == "approval" {
        testing.preventStrayRequests()?
        testing.toolCalls(arg(2))?
        testing.answer("accepted")?
        permitted = arg(3)
        print(agent.askWithApproval("demo", "lookup", "[\"catalog_lookup\"]", "{}", 2,
            fn[permitted](id, name, arguments) {
                key = json.getString(arguments, "key")
                return key.ok && key.value == permitted
            })?)
    }
    if op == "fake" {
        testing.preventStrayRequests()?
        testing.serviceReply("ai", "POST", "/messages", 529, "{}")?
        testing.serviceReply("ai", "POST", "/models/demo-1:generateContent", 200, arg(3))?
        print(ai.failover(arg(2), "fake")?)
        print(testing.recorded("ai", "POST")?)
    }
}
"""

CHAIN = [{"provider": name, "model": "demo-1"} for name in ("anthropic", "gemini", "openai")]
COMPATIBLE = ("groq", "mistral", "deepseek")
HOSTS = ("ANTHROPIC", "GEMINI", "AI", "GROQ", "MISTRAL", "DEEPSEEK")


def chat(text="OK", finish="stop"):
    return json.dumps({"choices": [{"finish_reason": finish,
                                    "message": {"role": "assistant", "content": text}}]}).encode()


def gemini(text="Answer", finish="STOP"):
    item = {"content": {"parts": [{"thought": True, "text": "hidden"}, {"text": text}]}}
    if finish:
        item["finishReason"] = finish
    return {"candidates": [item]}


def events(*items):
    return "".join("data: " + (item if isinstance(item, str) else json.dumps(item)) + "\n\n"
                   for item in items).encode()


class Providers(unittest.TestCase):
    invoke = http.Client.invoke

    @classmethod
    def setUpClass(cls):
        SCRATCH.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(prefix="ai-", dir=SCRATCH)
        cls.addClassCleanup(tmp.cleanup)
        cls.root = Path(tmp.name)
        cls.tls = certificates(cls.root)
        cls.program = cls.root / "compiled"
        for name in ("httpClient", "ai", "aiProviders", "agent", "aiTools", "testing"):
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
                server.status, server.context, server.size, server.body = 200, self.tls, 0, b"{}"
                servers.append(server)
                env[f"VELA_{name}_BASE"] = f"https://127.0.0.1:{server.server_address[1]}/v1"
                env[f"VELA_{name}_KEY"] = f"synthetic-{name}"
                env[f"VELA_{name}_CA"] = str(self.root / "ca.pem")
            with patch.dict(os.environ, env, clear=True):
                yield servers

    def test_text_adapters(self):
        with self.hosts() as (a, g, o, *_):
            a.body = json.dumps({"stop_reason": "end_turn", "content": [
                {"type": "thinking", "thinking": "hidden"}, {"type": "text", "text": "São "},
                {"type": "text", "text": "Jorge"}]}).encode()
            self.assertEqual(self.invoke("prompt", "anthropic", "demo"), "São Jorge")
            route, headers, payload = a.commands[0]
            self.assertEqual(route, "POST /v1/messages HTTP/1.1")
            self.assertEqual(headers["x-api-key"], "synthetic-ANTHROPIC")
            self.assertEqual(headers["anthropic-version"], "2023-06-01")
            self.assertNotIn("authorization", headers)
            self.assertEqual(payload, {"model": "demo", "max_tokens": 4096,
                                       "messages": [{"role": "user", "content": "São Jorge"}]})
            g.body = json.dumps(gemini()).encode()
            self.assertEqual(self.invoke("prompt", "gemini", "demo.2"), "Answer")
            route, headers, payload = g.commands[0]
            self.assertEqual(route, "POST /v1/models/demo.2:generateContent HTTP/1.1")
            self.assertEqual(headers["x-goog-api-key"], "synthetic-GEMINI")
            self.assertNotIn("authorization", headers)
            self.assertNotIn("x-api-key", headers)
            self.assertEqual(payload, {"contents": [{"role": "user", "parts": [{"text": "São Jorge"}]}]})
            del os.environ["VELA_ANTHROPIC_KEY"]
            self.invoke("prompt", "anthropic", "demo", error="VELA_ANTHROPIC_KEY")
            self.invoke("prompt", "gemini", "../other?key=bad", error="invalid AI")
            self.assertEqual([len(s.commands) for s in (a, g, o)], [1, 1, 0])

    def test_reject_untrusted_or_incomplete_responses(self):
        with self.hosts() as (a, g, o, *_):
            chain = json.dumps(CHAIN)
            with patch.dict(os.environ, VELA_ANTHROPIC_BASE="http://127.0.0.1/"):
                self.invoke("fallback", chain, error="HTTPS base URL")
            with patch.dict(os.environ, VELA_ANTHROPIC_CA=str(self.root / "missing")):
                self.invoke("fallback", chain, error="invalid HTTP CA")
            with patch.dict(os.environ, VELA_ANTHROPIC_KEY="bad\r\nvalue"):
                self.invoke("fallback", chain, error="invalid HTTP credential")
            self.assertFalse(any(s.commands for s in (a, g, o)))
            a.body = b'{"stop_reason":"end_turn","content":[{"type":"tool_use","name":"danger"}]}'
            self.invoke("fallback", chain, error="expected AI text")
            self.assertEqual(len(g.commands), 0)
            a.status = 529
            g.body = json.dumps(gemini("partial", "SAFETY")).encode()
            self.invoke("fallback", chain, error="incomplete chat response")
            g.status, o.status = 503, 429
            self.invoke("fallback", chain, error="HTTP status 429")
            self.assertEqual([len(s.commands) for s in (a, g, o)], [3, 2, 1])

    def test_ordered_failover(self):
        with self.hosts() as (a, g, o, *_):
            a.status, g.status = 429, 503
            o.body = b'{"choices":[{"finish_reason":"stop","message":{"content":"OK"}}]}'
            answer = json.loads(self.invoke("fallback", json.dumps(CHAIN)))
            self.assertEqual(answer, {**CHAIN[-1], "text": "OK"})
            self.assertEqual([len(s.commands) for s in (a, g, o)], [1, 1, 1])
            self.assertEqual(o.commands[0][1]["authorization"], "Bearer synthetic-AI")
            for status in (401, 403, 422, 302):
                a.status = status
                self.invoke("fallback", json.dumps(CHAIN), error="HTTP status " + str(status))
            a.status, a.body = 200, b'{"stop_reason":"max_tokens"}'
            self.invoke("fallback", json.dumps(CHAIN), error="incomplete chat response")
            self.assertEqual([len(s.commands) for s in (g, o)], [1, 1])

    def test_only_visible_gemini_text_is_an_answer(self):
        with self.hosts() as (_, g, o, *_):
            hidden = gemini()
            hidden["candidates"][0]["content"]["parts"].pop()
            g.body = json.dumps(hidden).encode()
            self.invoke("fallback", json.dumps(CHAIN[1:]), error="expected AI text")
            for flag in ("false", "true", None, 1):
                reply = gemini()
                reply["candidates"][0]["content"]["parts"][0]["thought"] = flag
                g.body = json.dumps(reply).encode()
                self.invoke("fallback", json.dumps(CHAIN[1:]), error="invalid AI thought flag")
            self.assertFalse(o.commands)
            g.events = True
            g.body = events(hidden)
            self.invoke("stream", "gemini", error="expected AI text")
            del hidden["candidates"][0]["finishReason"]
            visible = gemini()
            visible["candidates"][0]["content"]["parts"][1]["thought"] = False
            g.body = events(hidden, visible)
            self.assertEqual(self.invoke("stream", "gemini"), "Answer")

    def test_validate_before_network_and_fake_all_providers(self):
        with self.hosts() as servers:
            self.invoke("fallback", json.dumps(CHAIN + [{"provider": "unknown", "model": "x"}]), error="invalid AI")
            self.invoke("fallback", json.dumps(CHAIN * 2), error="one to four")
            self.invoke("fallback", "[]", error="one to four")
            os.environ["VELA_ENV"] = "testing"
            answer, rows = self.invoke("fake", json.dumps(CHAIN), json.dumps(gemini())).splitlines()
            self.assertEqual(json.loads(answer), {**CHAIN[1], "text": "Answer"})
            self.assertEqual([r["target"] for r in json.loads(rows)], ["/messages", "/models/demo-1:generateContent"])
            self.assertFalse(any(s.commands for s in servers))

    def test_approval_checks_every_proposal_before_execution(self):
        def proposal(name, key):
            return {"id": name, "type": "function",
                    "function": {"name": "catalog_lookup", "arguments": json.dumps({"key": key})}}
        with self.hosts() as servers, patch.dict(os.environ, VELA_ENV="testing"):
            good = proposal("first", "yes")
            self.assertEqual(self.invoke("approval", json.dumps([good]), "yes"), "accepted")
            # Executing the first proposal would report "invalid catalog key".
            # A denied second proposal must prevent the first from executing.
            both = [proposal("first", ""), proposal("second", "no")]
            self.invoke("approval", json.dumps(both), "", error="approval denied")
            self.invoke("approval", json.dumps([good, good]), "no", error="duplicate tool call ID")
            self.assertFalse(any(s.commands for s in servers))

    def test_streams_and_cancellation(self):
        with self.hosts() as (a, g, o, *_):
            a.events = g.events = o.events = True
            fragment = {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "São"}}
            a.body = events({"type": "ping"}, fragment, {"type": "message_delta", "delta": {"stop_reason": "end_turn"}},
                            {"type": "message_stop"})
            self.assertEqual(self.invoke("stream", "anthropic"), "São")
            self.assertTrue(a.commands[0][2]["stream"])
            self.invoke("stream", "anthropic", "cancel", error="consumer stopped")
            a.body = events(fragment, {"type": "message_stop"})
            self.invoke("stream", "anthropic", error="incomplete chat response")
            g.body = events(gemini("São", None), gemini("Jorge"))
            self.assertEqual(self.invoke("stream", "gemini"), "São\nJorge")
            self.assertEqual(g.commands[0][0], "POST /v1/models/demo-1:streamGenerateContent?alt=sse HTTP/1.1")
            g.body = events(gemini("partial", "MAX_TOKENS"))
            self.invoke("stream", "gemini", error="incomplete chat response")
            o.body = events({"choices": [{"delta": {"role": "assistant", "content": None}}]},
                            {"choices": [{"delta": {"content": "Open"}, "finish_reason": None}]},
                            {"choices": [{"delta": {}, "finish_reason": "stop"}]},
                            {"choices": [], "usage": {"total_tokens": 2}}, "[DONE]")
            self.assertEqual(self.invoke("stream", "openai"), "Open")
            o.body = events({"choices": [{"delta": {"content": "truncated"}}]})
            self.invoke("stream", "openai", error="event stream ended")

    def test_openai_stream_requires_stop_and_done(self):
        with self.hosts() as (_, _, o, *_):
            o.events = True
            content = {"choices": [{"delta": {"content": "partial"}}]}
            stop = {"choices": [{"delta": {}, "finish_reason": "stop"}]}
            o.body = events(content, "[DONE]")
            self.invoke("stream", "openai", error="incomplete chat response")
            o.body = events(content, stop)
            self.invoke("stream", "openai", error="event stream ended")
            for malformed in ({"choices": {}}, {"choices": []}, {"choices": [{"delta": 1}]},
                              {"choices": [{"delta": {"content": 7}}]},
                              {"choices": [{"delta": {}, "finish_reason": True}]}):
                with self.subTest(event=malformed):
                    o.body = events(content, malformed, stop, "[DONE]")
                    self.invoke("stream", "openai", error="invalid AI stream")

    def test_compatible_providers_use_dedicated_settings(self):
        with self.hosts() as servers:
            for name, server in zip(COMPATIBLE, servers[3:]):
                server.body = chat(name)
                self.assertEqual(self.invoke("prompt", name, "org/model-1"), name)
                route, headers, payload = server.commands[-1]
                self.assertEqual(route, "POST /v1/chat/completions HTTP/1.1")
                self.assertEqual(headers["authorization"], f"Bearer synthetic-{name.upper()}")
                self.assertFalse({"x-api-key", "x-goog-api-key"} & headers.keys())
                self.assertEqual(payload, {"model": "org/model-1",
                                           "messages": [{"role": "user", "content": "São Jorge"}]})
            self.assertEqual([len(s.commands) for s in servers], [0, 0, 0, 1, 1, 1])
            # The OpenAI settings never substitute for a missing provider setting.
            del os.environ["VELA_MISTRAL_KEY"]
            self.invoke("prompt", "mistral", "demo", error="set VELA_MISTRAL_KEY")
            del os.environ["VELA_DEEPSEEK_BASE"]
            self.invoke("prompt", "deepseek", "demo", error="set VELA_DEEPSEEK_BASE")
            with patch.dict(os.environ, VELA_GROQ_CA="ca.pem"):
                self.invoke("prompt", "groq", "demo", error="absolute HTTP CA path")
            with patch.dict(os.environ, VELA_GROQ_CA=str(self.root / "missing.pem")):
                self.invoke("prompt", "groq", "demo", error="invalid HTTP CA")
            with patch.dict(os.environ, VELA_GROQ_BASE="https://user:secret@127.0.0.1/v1"):
                self.invoke("prompt", "groq", "demo", error="HTTPS base URL")
            self.invoke("prompt", "groq", "", error="invalid AI provider")
            self.invoke("raw", "groq", "/embeddings", '{"Content-Type":"application/json"}', error="invalid AI route")
            self.invoke("raw", "gemini", "/models/x:countTokens", "{}", error="invalid AI route")
            for field in ("X-Goog-Api-Key", "X-Api-Key", "Anthropic-Version"):
                self.invoke("raw", "groq", "/chat/completions", json.dumps({field: "k"}), error="reserved HTTP header")
            self.invoke("raw", "together", "/chat/completions", "{}", error="unknown HTTP client")
            self.assertEqual([len(s.commands) for s in servers], [0, 0, 0, 1, 1, 1])

    def test_compatible_failover(self):
        chain = json.dumps([{"provider": name, "model": "demo-1"} for name in COMPATIBLE])
        with self.hosts() as (*_, groq, mistral, deepseek):
            groq.status, mistral.status, deepseek.body = 498, 503, chat("Deep")
            answer = json.loads(self.invoke("fallback", chain))
            self.assertEqual(answer, {"provider": "deepseek", "model": "demo-1", "text": "Deep"})
            mistral.status, mistral.body = 200, chat("cut", "length")
            self.invoke("fallback", chain, error="incomplete chat response")
            groq.status = 401
            self.invoke("fallback", chain, error="HTTP status 401")
            self.assertEqual([len(s.commands) for s in (groq, mistral, deepseek)], [3, 2, 1])
            # Only Groq defines 498 as a capacity signal.
            mistral.status = 498
            self.invoke("fallback", json.dumps([{"provider": "mistral", "model": "m"},
                                                {"provider": "deepseek", "model": "d"}]), error="HTTP status 498")
            self.assertEqual([len(s.commands) for s in (groq, mistral, deepseek)], [3, 3, 1])

    def test_compatible_streams_terminate(self):
        with self.hosts() as (*_, groq, mistral, deepseek):
            groq.events = mistral.events = deepseek.events = True
            groq.body = events({"choices": [{"delta": {"role": "assistant", "content": ""}}]},
                               {"choices": [{"delta": {"content": "Groq"}}]},
                               {"choices": [{"delta": {}, "finish_reason": "stop"}],
                                "x_groq": {"usage": {"total_tokens": 3}}}, "[DONE]")
            mistral.body = events({"choices": [{"delta": {"role": "assistant", "content": "Mis"}, "finish_reason": None}]},
                                  {"choices": [{"delta": {"content": "tral"}, "finish_reason": "stop"}],
                                   "usage": {"total_tokens": 3}}, "[DONE]")
            deepseek.body = events(
                {"choices": [{"delta": {"role": "assistant", "content": None, "reasoning_content": "hidden"}}]},
                {"choices": [{"delta": {"content": "Deep", "reasoning_content": None}}]},
                {"choices": [{"delta": {"content": ""}, "finish_reason": "stop"}]},
                {"choices": [], "usage": {"total_tokens": 3}}, "[DONE]")
            self.assertEqual(self.invoke("stream", "groq"), "Groq")
            self.assertEqual(self.invoke("stream", "mistral"), "Mis\ntral")
            self.assertEqual(self.invoke("stream", "deepseek"), "Deep")
            for server in (groq, mistral, deepseek):
                self.assertEqual(server.commands[-1][0], "POST /v1/chat/completions HTTP/1.1")
                self.assertTrue(server.commands[-1][2]["stream"])
            deepseek.body = events({"choices": [{"delta": {"content": "Deep"}}]}, {"error": {"message": "busy"}})
            self.invoke("stream", "deepseek", error="AI stream error")
            mistral.body = events({"choices": [{"delta": {"content": "cut"}, "finish_reason": "length"}]}, "[DONE]")
            self.invoke("stream", "mistral", error="incomplete chat response")
            groq.body = events({"choices": [{"delta": {"content": "Groq"}, "finish_reason": "stop"}]})
            self.invoke("stream", "groq", error="event stream ended")
            groq.body = events({"choices": [{"delta": {"content": "Groq"}}]}, "[DONE]")
            self.invoke("stream", "groq", "cancel", error="consumer stopped")
            self.invoke("stream", "groq", error="incomplete chat response")

    def test_response_controls(self):
        tuned = json.dumps({"maxTokens": 256, "temperature": 0.5})
        with self.hosts() as (a, g, o, groq, mistral, deepseek):
            o.body = mistral.body = chat()
            a.body = json.dumps({"stop_reason": "end_turn", "content": [{"type": "text", "text": "OK"}]}).encode()
            g.body = json.dumps(gemini("OK")).encode()
            for name in ("openai", "mistral", "anthropic", "gemini"):
                self.assertEqual(self.invoke("tuned", name, "demo-1", tuned), "OK")
            self.assertEqual({k: o.commands[-1][2].get(k) for k in ("max_completion_tokens", "max_tokens", "temperature")},
                             {"max_completion_tokens": 256, "max_tokens": None, "temperature": 0.5})
            self.assertEqual({k: mistral.commands[-1][2].get(k) for k in ("max_completion_tokens", "max_tokens")},
                             {"max_completion_tokens": None, "max_tokens": 256})
            self.assertEqual((a.commands[-1][2]["max_tokens"], a.commands[-1][2]["temperature"]), (256, 0.5))
            self.assertEqual(g.commands[-1][2]["generationConfig"], {"maxOutputTokens": 256, "temperature": 0.5})
            groq.events = True
            groq.body = events({"choices": [{"delta": {"content": "Fast"}, "finish_reason": "stop"}]}, "[DONE]")
            self.assertEqual(self.invoke("stream", "groq", "", '{"maxTokens":64}'), "Fast")
            self.assertEqual(groq.commands[-1][2]["max_completion_tokens"], 64)
            self.assertNotIn("temperature", groq.commands[-1][2])
            for options, message in (('{"maxTokens":0}', "maxTokens"), ('{"maxTokens":65537}', "maxTokens"),
                                     ('{"maxTokens":"5"}', "maxTokens"), ('{"maxTokens":1.5}', "maxTokens"),
                                     ('{"temperature":-1}', "temperature from 0 to 2"),
                                     ('{"temperature":2.5}', "temperature from 0 to 2"),
                                     ('{"temperature":0.12345}', "temperature"), ('{"top_p":1}', "unknown AI response"),
                                     ("[]", "JSON object"), ("nope", "JSON object")):
                with self.subTest(options=options):
                    self.invoke("tuned", "deepseek", "demo-1", options, error=message)
            self.invoke("tuned", "anthropic", "demo-1", '{"temperature":1.5}', error="temperature from 0 to 1")
            # A later entry's limits are checked before the first provider receives input.
            chain = json.dumps([{"provider": "groq", "model": "g"}, {"provider": "anthropic", "model": "a"}])
            self.invoke("fallbackUsing", chain, '{"temperature":1.5}', error="temperature from 0 to 1")
            self.assertEqual([len(s.commands) for s in (a, g, o, groq, mistral, deepseek)], [1, 1, 1, 1, 1, 0])

    def test_structured_output_and_gemini_embeddings(self):
        schema = {"type": "object", "properties": {"count": {"type": "integer"}},
                  "required": ["count"], "additionalProperties": False}
        with self.hosts() as (a, g, o, groq, mistral, deepseek):
            g.body = json.dumps(gemini('{"count":3}')).encode()
            self.assertEqual(json.loads(self.invoke("structured", "gemini", json.dumps(schema))), {"count": 3})
            route, _, payload = g.commands[-1]
            self.assertEqual(route, "POST /v1/models/demo-1:generateContent HTTP/1.1")
            self.assertEqual(payload["generationConfig"],
                             {"responseMimeType": "application/json", "responseJsonSchema": schema})
            g.body = json.dumps(gemini('{"count":"3"}')).encode()
            self.invoke("structured", "gemini", json.dumps(schema), error="schema")
            groq.body = chat('{"count":4}')
            self.assertEqual(json.loads(self.invoke("structured", "groq", json.dumps(schema))), {"count": 4})
            self.assertEqual(groq.commands[-1][2]["response_format"],
                             {"type": "json_schema", "json_schema": {"name": "answer", "strict": True, "schema": schema}})
            for name in ("deepseek", "anthropic"):
                self.invoke("structured", name, json.dumps(schema), error="structured output is unavailable")
            self.invoke("structured", "gemini", '{"type":"object"}', error="unsupported AI schema")
            g.body = json.dumps({"embedding": {"values": [0.5, -1.0, 0]}}).encode()
            self.assertEqual(json.loads(self.invoke("embed", "gemini", "demo-1")), [0.5, -1, 0])
            route, headers, payload = g.commands[-1]
            self.assertEqual(route, "POST /v1/models/demo-1:embedContent HTTP/1.1")
            self.assertEqual(headers["x-goog-api-key"], "synthetic-GEMINI")
            self.assertNotIn("authorization", headers)
            self.assertEqual(payload, {"model": "models/demo-1", "content": {"parts": [{"text": "São Jorge"}]}})
            for values, message in (([], "nonempty AI embedding"), ([False], "schema"), (["1"], "schema")):
                g.body = json.dumps({"embedding": {"values": values}}).encode()
                self.invoke("embed", "gemini", "demo-1", error=message)
            self.invoke("embed", "gemini", "../x", error="invalid AI provider")
            self.invoke("embed", "groq", "demo-1", error="embeddings require")
            self.assertEqual([len(s.commands) for s in (a, g, o, groq, mistral, deepseek)], [0, 6, 0, 1, 0, 0])

    def test_fakes_need_testing_but_no_credentials(self):
        chain = json.dumps([{"provider": "groq", "model": "demo-1"}, {"provider": "deepseek", "model": "demo-2"}])
        done = events({"choices": [{"delta": {"content": "Fake"}, "finish_reason": "stop"}]}, "[DONE]").decode()
        with self.hosts() as servers:
            self.invoke("fakeCompatible", chain, error="VELA_ENV=testing")
            for name in ("GROQ", "MISTRAL", "DEEPSEEK"):
                del os.environ[f"VELA_{name}_KEY"], os.environ[f"VELA_{name}_BASE"]
            os.environ["VELA_ENV"] = "testing"
            answer, rows = self.invoke("fakeCompatible", chain).splitlines()
            self.assertEqual(json.loads(answer), {"provider": "deepseek", "model": "demo-2", "text": "synthetic"})
            self.assertEqual([(r["target"], json.loads(r["payload"])["model"]) for r in json.loads(rows)],
                             [("/chat/completions", "demo-1"), ("/chat/completions", "demo-2")])
            self.assertEqual(self.invoke("fakeStream", "mistral", done), "Fake")
            self.invoke("fakeStream", "groq", done.rsplit("data: [DONE]", 1)[0], error="event stream ended")
            self.invoke("fakeStream", "deepseek", events({"error": {"message": "busy"}}).decode(), error="AI stream error")
            self.assertFalse(any(s.commands for s in servers))


if __name__ == "__main__":
    unittest.main()
