"""Runtime tool policies, scoped nearest rows and private HTTPS hosted tools."""

import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile
import unittest

from build import HERE, SCRATCH, compile_app
from test_services import fixture
import test_services_http as http
from test_services_production import certificates


APP = r'''import aiDynamic
import aiHosted
import aiSimilarity
import httpClient
import json
import orm
import ormVector
import testing

fn search(database: string, arguments: string) -> Result {
    scope = orm.where(orm.table(database, "guides"), "tenant", "public")
    return aiSimilarity.invoke(scope, "embedding", "id, title", ormVector.Options(3, 10, 0.5), arguments,
        fn[](input) {
            if input != "Olá" { return failure("wrong query") }
            return success("[1,0]")
        })
}

fn main() {
    op = arg(1)
    if op == "openai" {
        reply = aiHosted.openai("demo", "Olá", arg(2) == "web", arg(3), 2)?
        print(aiHosted.completed(reply)?)
        return
    }
    if op == "gemini" {
        reply = aiHosted.gemini("demo", "Olá", arg(2))?
        print(aiHosted.geminiText(reply)?)
        return
    }
    if op == "raw" {
        print(httpClient.clientRequest("groq", "POST", "/responses",
            "{\"Content-Type\":\"application/json\"}", "{}", 2)?)
        return
    }
    testing.preventStrayRequests()?
    tools = aiDynamic.register("[]", arg(2), "Look up a color", arg(3))?
    tools = aiSimilarity.register(tools, "Find public guides")?
    testing.toolCalls(arg(4))?
    if op == "repeat" { testing.toolCalls(arg(4))? }
    testing.answer("found")?
    database = arg(5)
    print(aiDynamic.ask("demo", "choose a tool", tools, 2,
        fn[](id, name, args) { return id != "denied" },
        fn[database](id, name, args) {
            print("invoking " + id)
            if name == "similarity_search" { return search(database, args) }
            if name == "color" { return json.getString(args, "key") }
            return failure("unmapped application tool")
        })?)
    print(testing.recorded("ai", "POST")?)
}
'''

SCHEMA = {"type": "object", "properties": {"key": {"type": "string"}},
          "required": ["key"], "additionalProperties": False}


def call(name="color", key="item1", **arguments):
    return {"id": key, "type": "function",
            "function": {"name": name, "arguments": json.dumps(arguments or {"key": "blue"})}}


class ExtendedTools(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        SCRATCH.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(prefix="tools-", dir=SCRATCH)
        cls.addClassCleanup(tmp.cleanup)
        cls.root = Path(tmp.name)
        cls.tls = certificates(cls.root)
        cls.program = cls.root / "compiled"
        for name in ("ai", "aiProviders", "aiTools", "agent", "aiDynamic", "aiSimilarity", "aiHosted",
                     "orm", "ormVector", "embeddings", "httpClient", "testing", "services", "strings", "support"):
            shutil.copyfile(HERE / f"starter/{name}.vel", cls.root / f"{name}.vel")
        (cls.root / "main.vel").write_text(APP)
        compile_app(cls.root, cls.program)

    def invoke(self, *args, error=None, config=None):
        env = {"HOME": str(self.root), "TMPDIR": str(self.root), "VELA_ENV": "testing"}
        if config:
            env.update(config)
        p = subprocess.run([self.program, *args], cwd=self.root, env=env, capture_output=True, timeout=20, text=True)
        self.assertEqual(p.returncode == 0, not error, p.stderr[:500])
        if error:
            self.assertIn(error, p.stderr)
        return p.stdout.splitlines()

    def dynamic(self, *calls, name="color", schema=SCHEMA, op="run", error=None):
        args = (op, name, json.dumps(schema), json.dumps(calls), self.root / "items.db")
        return self.invoke(*args, error=error)

    def test_runtime_schema_and_dispatch(self):
        lines = self.dynamic(call())
        self.assertEqual(lines[:-1], ["invoking item1", "found"])
        first, second = [json.loads(row["payload"]) for row in json.loads(lines[-1])]
        self.assertEqual(first["tools"][0]["function"], {"name": "color", "strict": True,
                         "description": "Look up a color", "parameters": SCHEMA})
        self.assertEqual(second["messages"][-1], {"role": "tool", "content": "blue", "tool_call_id": "item1"})

    def test_denial_or_bad_second_call_prevents_entire_turn(self):
        self.assertEqual(self.dynamic(call(), call(key="denied"), error="approval denied"), [])
        self.assertEqual(self.dynamic(call(), call("unlisted", "second"), error="not allowed"), [])
        self.assertEqual(self.dynamic(call(), call("color", "second", wrong=True), error="schema"), [])

    def test_reserved_names_duplicate_names_and_non_strict_schema(self):
        for name in ("text_bytes", "similarity_search"):
            self.assertEqual(self.dynamic(call(), name=name, error="duplicate or reserved"), [])
        self.assertEqual(self.dynamic(call(), schema={"type": "object"}, error="unsupported AI schema"), [])

    def test_repeated_id_across_turns(self):
        self.assertEqual(self.dynamic(call(), op="repeat", error="duplicate tool call ID"), ["invoking item1"])

    def test_similarity_only_exposes_public_projection(self):
        db = sqlite3.connect(self.root / "items.db", isolation_level=None)
        self.addCleanup(db.close)
        db.executescript("""
            CREATE TABLE guides(id INTEGER PRIMARY KEY, title TEXT, tenant TEXT, embedding TEXT);
            INSERT INTO guides VALUES (1,'Private','other','[1,0]'),(2,'Pico','public','[1,0]'),
                (3,'Unrelated','public','[0,1]');
        """)
        lines = self.dynamic(call("similarity_search", query="Olá"))
        last = json.loads(json.loads(lines[-1])[-1]["payload"])["messages"][-1]
        self.assertEqual(json.loads(last["content"]), [{"score": 1, "row": {"id": 2, "title": "Pico"}}])

    def host(self, server):
        server.status, server.context, server.size = 200, self.tls, 0
        env = {"VELA_ENV": "production"}
        for prefix in ("AI", "GEMINI", "GROQ"):
            env[f"VELA_{prefix}_BASE"] = f"https://127.0.0.1:{server.server_address[1]}/v1"
            env[f"VELA_{prefix}_KEY"] = f"synthetic-{prefix}"
            env[f"VELA_{prefix}_CA"] = str(self.root / "ca.pem")
        return env

    def test_openai_responses_use_scoped_web_and_file_tools(self):
        with fixture(http.API) as server:
            config = self.host(server)
            server.body = json.dumps({"status": "completed", "output": [
                {"type": "reasoning", "summary": "internal"},
                {"type": "web_search_call", "status": "completed"},
                {"type": "file_search_call", "status": "completed"},
                {"type": "message", "role": "assistant", "status": "completed",
                 "content": [{"type": "output_text", "text": "São "}, {"type": "output_text", "text": "Jorge"}]}
            ]}).encode()
            self.assertEqual(self.invoke("openai", "web", "vs_public", config=config), ["São Jorge"])
            path, headers, body = server.commands[0]
            self.assertEqual(path, "POST /v1/responses HTTP/1.1")
            self.assertEqual(headers["authorization"], "Bearer synthetic-AI")
            self.assertEqual(body, {"input": "Olá", "model": "demo", "max_tool_calls": 2, "store": False,
                                    "tools": [{"type": "web_search"},
                                              {"type": "file_search", "vector_store_ids": ["vs_public"]}]})

    def test_incomplete_or_unexpected_output_fails(self):
        with fixture(http.API) as server:
            config = self.host(server)
            server.body = b'{"status":"incomplete","output":[]}'
            self.invoke("openai", "web", "", config=config, error="incomplete hosted response")
            server.body = b'{"status":"completed","output":[{"type":"function_call","status":"completed"}]}'
            self.invoke("openai", "web", "", config=config, error="unexpected hosted output")

    def test_gemini_host_executes_no_local_commands(self):
        with fixture(http.API) as server:
            config = self.host(server)
            server.body = json.dumps({"candidates": [{"finishReason": "STOP", "content": {"parts": [
                {"thought": True, "text": "internal"}, {"executableCode": {"code": "example"}},
                {"codeExecutionResult": {"output": "intermediate"}}, {"text": "final"}]}}]}).encode()
            for tool, field in (("web_search", "googleSearch"), ("web_fetch", "urlContext"),
                                ("code_execution", "codeExecution")):
                self.assertEqual(self.invoke("gemini", tool, config=config), ["final"])
                path, headers, body = server.commands[-1]
                self.assertEqual(path, "POST /v1/models/demo:generateContent HTTP/1.1")
                self.assertEqual(headers["x-goog-api-key"], "synthetic-GEMINI")
                self.assertEqual(body["tools"], [{field: {}}])

    def test_no_default_capability_or_route_fallback(self):
        with fixture(http.API) as server:
            config = self.host(server)
            self.invoke("openai", "", "", config=config, error="choose a hosted tool")
            self.invoke("openai", "web", "bad/id", config=config, error="vector store ID")
            self.invoke("gemini", "unknown", config=config, error="unsupported Gemini")
            self.invoke("raw", config=config, error="invalid AI route")
            self.assertEqual(server.commands, [])
