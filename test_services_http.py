"""A compiled Vela client talks exclusively to a disposable HTTPS listener."""

from contextlib import contextmanager
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

from build import compile_app
from test_services import fixture, HERE, SCRATCH, Relay
from test_services_production import certificates

PROGRAM = r"""
import httpClient
import ai
import agent
import testing
fn main() {
    op = arg(1)
    if op == "tools" {
        testing.preventStrayRequests()?
        testing.toolCalls(arg(2))?
        if arg(4) != "" { testing.toolCalls(arg(4))? }
        testing.answer("done")?
        cap = 3
        if arg(5) == "once" { cap = 1 }
        answer = agent.ask("local", "look up A", arg(3), "{\"A\":{\"title\":\"São Jorge\"},\"B\":\"omit me\"}", cap)?
        print(answer)
        print(testing.recorded("ai", "POST")?)
    }
    if op == "stream" {
        handle = ai.stream("demo", "stream")?
        first = ai.next(handle)?
        writeFile("first.txt", first)?
        print(first)
        print(ai.next(handle)?)
        if ai.next(handle)? != "" { fail("missing terminator") }
    }
    if op == "events" {
        handle = httpClient.events("/events", 10)?
        print(httpClient.nextEvent(handle)?)
        httpClient.closeEvents(handle)?
    }
    if op == "pool" { print(httpClient.pool(arg(2), 5)?) }
    if op == "fake" {
        testing.preventStrayRequests()?
        testing.reply("GET", "/retry", 503, "busy")?
        testing.reply("GET", "/retry", 200, "ok")?
        testing.answer("synthetic")?
        testing.embedding("[1,2]")?
        print(httpClient.requireSuccess(httpClient.retry("/retry", 3, 10)?)?)
        print(ai.prompt("model", "hello")?)
        print(ai.embed("model", "hello")?)
        testing.assertCount("http", "GET", 2)?
        testing.assertCount("ai", "POST", 2)?
        stray = httpClient.get("/retry")
        if stray.ok { fail("unexpected external request") }
        print(stray.error)
    }
    if op == "get" { print(httpClient.get(arg(2))?) }
    if op == "post" { print(httpClient.post("/echo", arg(2))?) }
    if op == "status" {
        response = httpClient.get("/")?
        print(text(httpClient.status(response)))
        print(httpClient.header(response, "x-test")?)
        print(httpClient.requireSuccess(response)?)
    }
    if op == "request" { print(httpClient.request(arg(2), "/", arg(3), "", 3)?) }
    if op == "prompt" { print(ai.prompt("demo", arg(2))?) }
    if op == "structured" { print(ai.structured("demo", arg(2), arg(3))?) }
    if op == "embed" { print(ai.embed("vectors", arg(2))?) }
}
"""


class API(Relay):
    def handle(self):
        request = self.rfile.readline().decode().strip()
        headers = {}
        for line in self.rfile:
            if line == b"\r\n":
                break
            key, value = line.decode().split(":", 1)
            headers[key.lower()] = value.strip()
        body = self.rfile.read(int(headers.get("content-length", 0)))
        self.server.commands.append((request, headers, json.loads(body) if body else {}))
        if getattr(self.server, "events", False):
            self.wfile.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n"
                             b"Connection: close\r\n\r\n")
            self.wfile.write(self.server.body)
            if getattr(self.server, "gate", None):
                for _ in range(500):
                    if self.server.gate.exists():
                        break
                    time.sleep(0.01)
                else:
                    return
                self.wfile.write(b'data: {"choices":[{"delta":{"content":"Jorge"}}]}\n\ndata: [DONE]\n\n')
            return
        size = self.server.size or len(self.server.body)
        self.wfile.write(f"HTTP/1.1 {self.server.status} Test\r\nContent-Length: {size}\r\n"
                         f"Content-Type: application/json\r\nX-Test: hello\r\nConnection: close\r\n"
                         f"Location: /redirected\r\n\r\n".encode() + self.server.body)


class Client(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        SCRATCH.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(prefix="services-http-", dir=SCRATCH)
        cls.addClassCleanup(tmp.cleanup)
        cls.root = Path(tmp.name)
        cls.tls = certificates(cls.root)
        cls.program = cls.root / "compiled"
        for name in ("httpClient", "ai", "testing", "agent", "aiTools"):
            shutil.copyfile(HERE / f"starter/{name}.vel", cls.root / f"{name}.vel")
        (cls.root / "main.vel").write_text(PROGRAM)
        compile_app(cls.root, cls.program)

    @contextmanager
    def server(self):
        with fixture(API) as server:
            server.status, server.context, server.size, server.body = 200, self.tls, 0, b'{"ok":true}'
            base = f"https://127.0.0.1:{server.server_address[1]}/v1"
            ca = str(self.root / "ca.pem")
            with patch.dict(os.environ, {"HOME": str(self.root), "TMPDIR": str(self.root), "VELA_ENV": "production",
                            "VELA_HTTP_BASE": base, "VELA_HTTP_TOKEN": "fixture-http", "VELA_HTTP_CA": ca,
                            "VELA_AI_BASE": base, "VELA_AI_KEY": "fixture-ai", "VELA_AI_CA": ca}, clear=True):
                yield server

    def invoke(self, *args, error=None):
        p = subprocess.run([self.program, *args], cwd=self.root, capture_output=True, timeout=15, text=True)
        self.assertEqual(p.returncode == 0, not error, p.stderr[:500])
        if error:
            self.assertIn(error, p.stderr)
        return p.stdout.removesuffix("\n")

    def test_stream_and_pool(self):
        with self.server() as server:
            results = json.loads(self.invoke("pool", '["/x","/y"]'))
            self.assertEqual([r["status"] for r in results], [200, 200])
            self.invoke("pool", "[]", error="1 to 8 paths")
            server.events = True
            server.body = b": comment\r\nid: 9\r\ndata: First\r\ndata: second\r\n\r\n"
            self.assertEqual(self.invoke("events"), "First\nsecond")
            server.gate = self.root / "first.txt"
            server.body = 'data: {"choices":[{"delta":{"content":"São "}}]}\r\n\r\n'.encode()
            self.assertEqual(self.invoke("stream"), "São \nJorge")
            self.assertEqual(server.gate.read_text(), "São ")
            self.assertTrue(server.commands[-1][2]["stream"])

    def test_fake_requests(self):
        with self.server() as server:
            self.invoke("fake", error="VELA_ENV=testing")
            os.environ["VELA_ENV"] = "testing"
            values = self.invoke("fake").splitlines()
            self.assertEqual(values[:3], ["ok", "synthetic", "[1,2]"])
            self.assertIn("unexpected HTTP", values[-1])
            self.assertEqual(server.commands, [])

    def test_allowed_tools_and_results(self):
        calls = [{"id": "request-1", "type": "function", "function": {
                      "name": "catalog_lookup", "arguments": json.dumps({"key": "A"})}},
                 {"id": "request-2", "type": "function", "function": {
                      "name": "text_bytes", "arguments": json.dumps({"text": "São"})}}]
        with self.server() as server, patch.dict(os.environ, VELA_ENV="testing"):
            answer, requests = self.invoke("tools", json.dumps(calls), '["catalog_lookup","text_bytes"]').splitlines()
            self.assertEqual(answer, "done")
            outbound = [json.loads(row["payload"]) for row in json.loads(requests)]
            self.assertEqual(len(outbound), 2)
            specs = [item["function"] for item in outbound[0]["tools"]]
            self.assertEqual([item["name"] for item in specs], ["catalog_lookup", "text_bytes"])
            self.assertTrue(all(item["strict"] for item in specs))
            messages = outbound[-1]["messages"]
            self.assertEqual(messages[1]["tool_calls"], calls)
            self.assertEqual([m["tool_call_id"] for m in messages[2:]], ["request-1", "request-2"])
            self.assertEqual(json.loads(messages[2]["content"])["record"]["title"], "São Jorge")
            self.assertEqual(json.loads(messages[3]["content"]), {"bytes": 4})
            self.assertNotIn("omit me", requests)
            self.assertEqual(server.commands, [])

    def test_tool_rejection_and_limits(self):
        def call(name, arguments, ref="one"):
            return {"id": ref, "type": "function", "function": {"name": name, "arguments": arguments}}
        allowed = '["text_bytes"]'
        first = call("text_bytes", '{"text":"hello"}')
        later = call("text_bytes", '{"text":"more"}', "two")
        one = json.dumps([first])
        with self.server() as server, patch.dict(os.environ, VELA_ENV="testing"):
            self.invoke("tools", one, '["unsupported"]', error="unregistered")
            self.invoke("tools", one, '["catalog_lookup"]', error="not allowed")
            self.invoke("tools", one, '["text_bytes","text_bytes"]', error="duplicate tool name")
            self.invoke("tools", json.dumps([first, call("exec", "{}", "bad")]), allowed, error="not allowed")
            self.invoke("tools", json.dumps([call("text_bytes", '{"text":"x","extra":1}')]), allowed, error="schema")
            self.invoke("tools", json.dumps([call("text_bytes", "[]")]), allowed, error="schema")
            self.invoke("tools", json.dumps([first, first]), allowed, error="duplicate tool call ID")
            self.invoke("tools", one, allowed, one, error="duplicate tool call ID")
            self.invoke("tools", one, allowed, json.dumps([later]), "once", error="round limit")
            self.assertEqual(server.commands, [])

    def test_https(self):
        with self.server() as server:
            self.assertEqual(self.invoke("status"), '200\nhello\n{"ok":true}')
            self.invoke("post", '{"message":"São Jorge"}')
            path, headers, body = server.commands[-1]
            self.assertEqual(path, "POST /v1/echo HTTP/1.1")
            self.assertEqual(headers["authorization"], "Bearer fixture-http")
            self.assertEqual(body["message"], "São Jorge")
            server.status = 302
            result = json.loads(self.invoke("get", "/first?key=one"))
            self.assertEqual(result["status"], 302)
            self.assertEqual(len(server.commands), 3)
            server.status = 503
            self.invoke("status", error="HTTP status 503")
            server.status, server.size = 200, 4194305
            self.invoke("get", "/large", error="exceeds")
            self.invoke("get", "//127.0.0.1", error="relative path")
            self.invoke("get", "/%2E%2E/file", error="relative path")
            self.invoke("request", "GET", '{"Host":"alternate"}', error="reserved HTTP header")
            os.environ["VELA_HTTP_CA"] = str(self.root / "missing.pem")
            self.invoke("get", "/", error="invalid HTTP CA")
            os.environ["VELA_HTTP_BASE"] = "http://127.0.0.1/"
            self.invoke("get", "/", error="HTTPS")

    def test_ai(self):
        schema = json.dumps({"type": "object", "properties": {"count": {"type": "integer"}},
                             "required": ["count"], "additionalProperties": False})
        def answer(text):
            return json.dumps({"choices": [{"message": {"content": text}, "finish_reason": "stop"}]}).encode()
        with self.server() as server:
            server.body = answer("Hi!")
            self.assertEqual(self.invoke("prompt", '"Hello"'), "Hi!")
            path, headers, body = server.commands[-1]
            self.assertEqual(path, "POST /v1/chat/completions HTTP/1.1")
            self.assertEqual(headers["authorization"], "Bearer fixture-ai")
            self.assertEqual(body["messages"][0]["content"], '"Hello"')
            self.invoke("structured", "Count", '{"type":"object"}', error="unsupported AI schema")
            self.assertEqual(len(server.commands), 1)
            server.body = answer('{"count":3}')
            self.assertEqual(json.loads(self.invoke("structured", "Count", schema)), {"count": 3})
            self.assertTrue(server.commands[-1][2]["response_format"]["json_schema"]["strict"])
            server.body = answer('{"count":false}')
            self.invoke("structured", "Count", schema, error="schema")
            server.body = b'{"data":[{"embedding":[0.5,-1.0,0]}]}'
            self.assertEqual(json.loads(self.invoke("embed", "test")), [0.5,-1,0])
            self.assertEqual(server.commands[-1][0], "POST /v1/embeddings HTTP/1.1")
            server.body = b'{"data":[{"embedding":[false]}]}'
            self.invoke("embed", "test", error="schema")
            del os.environ["VELA_AI_KEY"]
            self.invoke("prompt", "test", error="VELA_AI_KEY")


if __name__ == "__main__":
    unittest.main()
