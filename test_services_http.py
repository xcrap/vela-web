"""A compiled Vela client talks exclusively to a disposable HTTPS listener."""

from contextlib import contextmanager
from email.parser import BytesParser
from email.policy import default
import gzip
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
from checks import request
from transport import local_server
from test_services import fixture, HERE, SCRATCH, Relay
from test_services_production import certificates

PROGRAM = r"""
import httpClient
import ai
import agent
import testing
import web
import json

fn upload(r: web.Request) -> Result {
    if r.path == "/fake" {
        testing.preventStrayRequests()?
        testing.reply("POST", "/upload", 201, "done")?
    }
    key = json.getString(r.body, "key")?
    if r.path == "/many" {
        return httpClient.multipart("/upload", "fixture", "{}", json.raw(r.body, "files")?)
    }
    reply = httpClient.attach("/upload", "fixture", key, "document", "report.bin",
        "application/octet-stream", "{\"caption\":\"São Miguel\"}")?
    if r.path == "/fake" { return testing.recorded("http", "POST") }
    return success(reply)
}

fn main() {
    if web.header("X-Test-Upload") == "1" {
        sent = upload(web.request())
        if !sent.ok { web.send(web.error(422, sent.error)) }
        else { web.send(web.data(200, sent.value)) }
        return
    }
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
        again = httpClient.nextEvent(handle)
        if again.ok { fail("closed stream is still available") }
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
    if op == "form" { print(httpClient.form("/form", arg(2))?) }
    if op == "query" { print(httpClient.query(arg(2), arg(3))?) }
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
        if headers.get("content-type", "").startswith("multipart/form-data;"):
            message = BytesParser(policy=default).parsebytes(
                b"Content-Type: " + headers["content-type"].encode() + b"\r\n\r\n" + body)
            payload = [(part.get_param("name", header="Content-Disposition"), part.get_filename(),
                        part.get_content_type(), part.get_payload(decode=True)) for part in message.iter_parts()]
        elif headers.get("content-type") == "application/x-www-form-urlencoded":
            payload = body.decode("ascii")
        else:
            payload = json.loads(body) if body else {}
        self.server.commands.append((request, headers, payload))
        if getattr(self.server, "events", False):
            last = b'data: {"choices":[{"delta":{"content":"Jorge"}}]}\n\ndata: [DONE]\n\n' if getattr(self.server, "gate", None) else b""
            size = len(self.server.body) + len(last)
            self.wfile.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n"
                             + f"Content-Length: {size}\r\nConnection: close\r\n\r\n".encode())
            self.wfile.write(self.server.body)
            if last:
                for _ in range(500):
                    if self.server.gate.exists():
                        break
                    time.sleep(0.01)
                else:
                    return
                self.wfile.write(last)
            return
        size = self.server.size or len(self.server.body)
        coding = "Content-Encoding: gzip\r\n" if getattr(self.server, "compressed", False) else ""
        self.wfile.write(f"HTTP/1.1 {self.server.status} Test\r\nContent-Length: {size}\r\n"
                         f"{coding}Content-Type: application/json\r\nX-Test: hello\r\nConnection: close\r\n"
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
        for name in ("httpClient", "ai", "aiProviders", "testing", "agent", "aiTools",
                     "web", "validate", "accept", "input", "strings", "support"):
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

    def test_query_and_form(self):
        with self.server() as server:
            fields = json.dumps({"a&b": "São Jorge +/", "empty": "", "fragment": "#=1"})
            encoded = "a%26b=S%C3%A3o+Jorge+%2B%2F&empty=&fragment=%23%3D1"
            self.invoke("query", "/books?page=1", fields)
            self.assertEqual(server.commands[-1][0], f"GET /v1/books?page=1&{encoded} HTTP/1.1")
            self.invoke("query", "/books", "{}")
            self.assertEqual(server.commands[-1][0], "GET /v1/books HTTP/1.1")
            self.invoke("form", fields)
            request, headers, body = server.commands[-1]
            self.assertEqual(request, "POST /v1/form HTTP/1.1")
            self.assertEqual(headers["content-type"], "application/x-www-form-urlencoded")
            self.assertEqual(body, encoded)
            self.invoke("form", '{"bad":1}', error="expected a JSON string")
            self.invoke("form", json.dumps({str(i): "" for i in range(129)}), error="too many")
            self.assertEqual(len(server.commands), 3)

    def test_controlled_attachments(self):
        key = "12345678-1234-1234-1234-000000000001"
        binary = b"\x00\xff\x01\r\n\r\n--data"
        storage = self.root / "storage"
        uploads = storage / "uploads" / "fixture"
        uploads.mkdir(parents=True)
        (uploads / key).write_bytes(binary)
        (uploads / (key[:-1] + "2")).symlink_to(self.root / "main.vel")
        (uploads / (key[:-1] + "3")).write_bytes(b"a" * 1048576)
        with self.server() as server, patch.dict(os.environ, VELA_ENV="testing"), \
                local_server(self.root, self.program, storage / "test.sqlite3") as host:
            def send(path, **args):
                reply, body = request(host, {}, "POST", path, {"key": key, **args}, {"X-Test-Upload": "1"})
                return reply.status, json.loads(body)

            status, body = send("/single")
            self.assertEqual((status, body.get("status")), (200, 200), body)
            line, headers, payload = server.commands[-1]
            self.assertEqual(line, "POST /v1/upload HTTP/1.1")
            self.assertEqual(headers["authorization"], "Bearer fixture-http")
            self.assertEqual(payload, [("caption", None, "text/plain", "São Miguel".encode()),
                                       ("document", "report.bin", "application/octet-stream", binary)])
            part = {"key": key, "field": "first", "name": "a.bin", "type": "application/octet-stream"}
            self.assertEqual(send("/many", files=[part, dict(part, field="second")])[0], 200)
            self.assertEqual([p[0] for p in server.commands[-1][2]], ["first", "second"])
            status, calls = send("/fake")
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(calls[0]["payload"])["files"], [{"field": "document", "bytes": len(binary)}])
            self.assertNotIn(key, str(calls))
            self.assertNotIn("Miguel", str(calls))
            for bad in ("../main.vel", key[:-1] + "2", key[:-1] + "3", key[:-1] + "4"):
                self.assertEqual(send("/single", key=bad)[0], 422)
            for files in ([], [part] * 9, [None], [dict(part, field="a\r\nheader")],
                          [dict(part, name="../a.bin")], [dict(part, name="a\"")],
                          [dict(part, type="text/plain\r\nX-Test: yes")], [dict(part, key=1)]):
                self.assertEqual(send("/many", files=files)[0], 422)
            self.assertEqual(len(server.commands), 2)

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
            for path in ("/%2E%2E/file", "/%252e%252e/file", "/a%5Cb", "/one/../two"):
                self.invoke("get", path, error="relative path")
            self.invoke("request", "GET", '{"Host":"alternate"}', error="reserved HTTP header")
            os.environ["VELA_HTTP_CA"] = str(self.root / "missing.pem")
            self.invoke("get", "/", error="invalid HTTP CA")
            os.environ["VELA_HTTP_BASE"] = "http://127.0.0.1/"
            self.invoke("get", "/", error="HTTPS")

    def test_response_decoding_and_stream_validation(self):
        with self.server() as server:
            self.invoke("events", error="expected a successful event stream")
            server.body = b"\xff"
            self.invoke("get", "/bad-text", error="not UTF-8")
            server.compressed = True
            server.body = gzip.compress(b'{"decoded":true}')
            self.assertEqual(json.loads(self.invoke("get", "/small"))["body"], '{"decoded":true}')
            server.body = gzip.compress(b"x" * (4 * 1024 * 1024 + 1))
            self.invoke("get", "/expanded", error="exceeds")

    def test_bad_event_data(self):
        with self.server() as server:
            server.events = True
            server.body = b"data: malformed\xff\n\n"
            self.invoke("events", error="invalid event UTF-8")
            server.body = b"data: " + b"x" * 262144 + b"\n\n"
            self.invoke("events", error="event line too large")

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
