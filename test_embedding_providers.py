"""Application encoders, atomic batches and an explicit loopback compatibility profile."""

import json
import os
from pathlib import Path
import shutil
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from build import HERE, SCRATCH, compile_app
from services import prepare
import test_services_http as http
from test_services_production import certificates


PROGRAM = r'''import embeddings
import orm
import ormsearch
import ormSearchProfile
import ormSemantic
import ormVector

fn local(model: string, inputs: stringVector, mut rows: stringVector) -> Result<u64> {
    if model != "local" { return failure("unexpected model") }
    for input in inputs {
        if input == "Pico" { push(mut rows, "[0,1]") } else { push(mut rows, "[1,0]") }
    }
    return success(rows.len)
}

fn encode(input: string) -> Result {
    return embeddings.encodeWith(embeddings.Encoder("fixture", "local", 2), input, local)
}

fn main() {
    op = arg(1)
    model = arg(2)
    encoder = embeddings.Encoder("fixture", model, 2)
    items = stringVector()
    push(mut items, "São Jorge")
    push(mut items, "Pico")
    output = stringVector()
    if op == "single" {
        print(embeddings.encodeWith(encoder, items[0], embeddings.compatible)?)
    }
    if op == "compatible" || op == "local" {
        if op == "compatible" { embeddings.batchWith(encoder, items, mut output, embeddings.compatible)? }
        if op == "local" { embeddings.batchWith(encoder, items, mut output, local)? }
        print("[" + joinText(output, ",") + "]")
    }
    if op == "reject" {
        push(mut output, "[9,9]")
        result = embeddings.batchWith(encoder, items, mut output, fn[model](name, inputs, mut rows) {
            if inputs.len != 2 || rows.len != 0 { return failure("bad callback arguments") }
            push(mut rows, "[1,2]")
            if model == "stop" { return failure("cancelled") }
            if model == "missing" { return success(2) }
            push(mut rows, model)
            if model == "count" { return success(1) }
            if model == "extra" { push(mut rows, "[1,2]") }
            return success(2)
        })
        if result.ok || output.len != 1 || output[0] != "[9,9]" { fail("exposed invalid batch") }
        print(result.error)
    }
    if op == "bounds" {
        if model == "large" {
            for i in 0..31 { push(mut items, "extra") }
        }
        if model == "empty" { push(mut items, "") }
        if model == "bytes" {
            line = "x"
            for i in 0..16 { line = line + line }
            push(mut items, line)
            push(mut items, line)
        }
        if model == "invalid" { encoder.dimensions = 4097 }
        embeddings.batchWith(encoder, items, mut output, embeddings.compatible)?
    }
    if op == "cached" {
        encoder.deployment = arg(3)
        if arg(4) == "three" { encoder.dimensions = 3 }
        value = arg(7)
        print(embeddings.cachedWith(arg(5), arg(6), encoder, "private query", 3600,
            fn[value](name, inputs, mut rows) {
                if value == "miss" { return failure("unexpected cache miss") }
                push(mut rows, value)
                return success(1)
            })?)
    }
    if op == "semantic" {
        path = arg(2)
        ormsearch.install(path)?
        books = orm.table(path, "books")
        index = ormSemantic.Index("books_v1", "title", "embedding", 2)
        ormSearchProfile.watchEmbeddings(books, index)?
        orm.insert(path, "books", "{\"title\":\"Novel\"}")?
        report = ormSemantic.drain(books, index, 5, encode)?
        if report.succeeded != 1 { fail("expected one refresh") }
        print(ormSemantic.nearest(books, index, "Read", "id, title", ormVector.Options(5, 10, 0.4), encode)?)
    }
}
'''


class EmbeddingProviders(unittest.TestCase):
    invoke = http.Client.invoke
    server = http.Client.server

    @classmethod
    def setUpClass(cls):
        SCRATCH.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(prefix="embedding-providers-", dir=SCRATCH)
        cls.addClassCleanup(tmp.cleanup)
        cls.root = Path(tmp.name)
        cls.tls = certificates(cls.root)
        cls.program = cls.root / "example"
        for name in ("embeddings", "ai", "aiProviders", "httpClient", "services", "orm", "db",
                     "ormVector", "ormSearchProfile", "ormSearchQuery", "ormSemantic", "ormsearch",
                     "searchOutbox", "support", "strings"):
            shutil.copyfile(HERE / f"starter/{name}.vel", cls.root / f"{name}.vel")
        (cls.root / "main.vel").write_text(PROGRAM)
        compile_app(cls.root, cls.program)

    def setUp(self):
        env = patch.dict(os.environ, {"VELA_ENV": "testing", "HOME": str(self.root)}, clear=True)
        env.start()
        self.addCleanup(env.stop)

    def test_application_encoder_and_atomic_failures(self):
        self.assertEqual(json.loads(self.invoke("local", "local")), [[1, 0], [0, 1]])
        for name, message in (("stop", "cancelled"), ("missing", "count"), ("count", "count"),
                              ("extra", "count"), ("[1]", "dimension"), ("[0,0]", "nonzero"),
                              ('"[1,2]"', "nonzero"), ("[1,true]", "nonzero")):
            with self.subTest(name=name):
                self.assertIn(message, self.invoke("reject", name))

    def test_check_bounds_before_contacting_the_operator_profile(self):
        with self.server() as server:
            for name, error in (("large", "1 to 32"), ("empty", "invalid embedding input"),
                                ("invalid", "invalid embedding encoder"), ("bytes", "batch too large")):
                self.invoke("bounds", name, error=error)
            self.assertEqual(server.commands, [])

    def test_openai_compatible_contract_uses_only_the_configured_profile(self):
        with self.server() as server:
            os.environ.update(VELA_OLLAMA_KEY="unused", VELA_MISTRAL_KEY="unused")
            for model in ("mistral-embed", "nomic-embed-text"):
                server.body = b'{"data":[{"index":0,"embedding":[0.5,-1]}]}'
                self.assertEqual(json.loads(self.invoke("single", model)), [0.5, -1])
                server.body = b'{"data":[{"index":1,"embedding":[1,2]},{"index":0,"embedding":[3,4]}]}'
                self.assertEqual(json.loads(self.invoke("compatible", model)), [[3, 4], [1, 2]])
                for i, (route, headers, body) in enumerate(server.commands[-2:]):
                    self.assertEqual(route, "POST /v1/embeddings HTTP/1.1")
                    self.assertEqual(headers["authorization"], "Bearer fixture-ai")
                    self.assertEqual(body, {"model": model, "input": ["São Jorge", "Pico"][:i + 1]})
            del os.environ["VELA_AI_KEY"]
            self.invoke("compatible", "demo", error="set VELA_AI_KEY")
            os.environ["VELA_AI_BASE"] = os.environ["VELA_AI_BASE"].replace("https:", "http:")
            self.invoke("compatible", "demo", error="HTTPS")
            self.assertEqual(len(server.commands), 4)

    def test_invalid_compatible_reply_is_never_an_embedding(self):
        with self.server() as server:
            row = {"index": 0, "embedding": [1, 2]}
            for data, error in (([{"index": 0, "embedding": [1]}], "dimension mismatch"),
                                ([{"index": 1, "embedding": [1, 2]}], "invalid embedding index"),
                                ([json.dumps(row)], "expected a JSON object"),
                                ([row, None], "unexpected embedding count")):
                server.body = json.dumps({"data": data}).encode()
                self.invoke("single", "demo", error=error)

    def test_cache_scopes_validates_hits_and_does_not_store_failures(self):
        db = self.root / "cache.sqlite3"
        prepare(db)

        def cached(value, model="demo", deployment="fixture", size="two", tenant="one", error=None):
            return self.invoke("cached", model, deployment, size, str(db), tenant, value, error=error)

        cached("[0,0]", error="nonzero")
        self.assertEqual(cached("[1,2]"), "[1,2]")
        self.assertEqual(cached("miss"), "[1,2]")
        self.assertEqual(cached("[3,4]", tenant="two"), "[3,4]")
        self.assertEqual(cached("[4,5]", model="v2"), "[4,5]")
        self.assertEqual(cached("[5,6]", deployment="private"), "[5,6]")
        self.assertEqual(cached("[6,7,8]", size="three"), "[6,7,8]")
        con = sqlite3.connect(db, isolation_level=None)
        self.addCleanup(con.close)
        keys = con.execute("SELECT key FROM _vx_cache").fetchall()
        self.assertEqual(len(keys), 5)
        self.assertNotIn("private", str(keys))
        con.execute("UPDATE _vx_cache SET value='[1]'")
        cached("miss", error="dimension mismatch")

    def test_local_encoder_refreshes_and_queries_semantic_index(self):
        path = self.root / "books.sqlite3"
        con = sqlite3.connect(path, isolation_level=None)
        self.addCleanup(con.close)
        con.execute("CREATE TABLE books (id INTEGER PRIMARY KEY, title TEXT, embedding TEXT)")
        result = json.loads(self.invoke("semantic", str(path)))
        self.assertEqual([hit["row"] for hit in result], [{"id": 1, "title": "Novel"}])
        self.assertEqual(con.execute("SELECT embedding FROM books").fetchone()[0], "[1,0]")
