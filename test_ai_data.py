"""Typed model decisions, tenant-scoped caching and local vector search."""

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

PROGRAM = r'''import testing
import classify
import embeddings
import json

fn main() {
    testing.preventStrayRequests()?
    op = arg(1)
    if op == "near" {
        keys = stringVector()
        data = stringVector()
        for i in 0..4 {
            push(mut keys, "item-" + text(i))
            push(mut data, json.at(arg(3), i)?)
        }
        print(embeddings.nearest(arg(2), keys, data, 3)?)
        return
    }
    if op == "batch" {
        path = "/embeddings"
        if arg(2) == "gemini" { path = "/models/demo:batchEmbedContents" }
        testing.serviceReply("ai", "POST", path, 200, arg(3))?
        items = stringVector()
        push(mut items, "a")
        push(mut items, "b")
        responses = stringVector()
        embeddings.batch(arg(2), "demo", items, mut responses)?
        print("[" + joinText(responses, ",") + "]")
        testing.assertCount("ai", "POST", 1)?
        return
    }
    if op == "cached" {
        testing.embedding("[0.5,-1]")?
        testing.embedding("[1,2]")?
        print(embeddings.cached(arg(2), "a", "openai", "demo", "private query", 3600)?)
        print(embeddings.cached(arg(2), "a", "openai", "demo", "private query", 3600)?)
        print(embeddings.cached(arg(2), "b", "openai", "demo", "private query", 3600)?)
        testing.assertCount("ai", "POST", 2)?
        return
    }
    if op == "fallback" { testing.serviceReply("ai", "POST", "/chat/completions", 429, "{}")? }
    testing.answer(arg(3))?
    if op == "decide" || op == "fallback" {
        print(classify.decide(arg(2), "Does the request concern a refund?")?)
    }
    if op == "rate" { print(classify.rate(arg(2), "Rate the evidence", 1, 5)?) }
    if op == "choose" {
        labels = stringVector()
        push(mut labels, "billing")
        push(mut labels, "São Miguel")
        print(classify.choose(arg(2), "Pick a team", labels)?)
    }
}
'''


class ModelData(unittest.TestCase):
    invoke = http.Client.invoke
    chain = '[{"provider":"openai","model":"small"}]'

    @classmethod
    def setUpClass(cls):
        SCRATCH.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(dir=SCRATCH)
        cls.addClassCleanup(tmp.cleanup)
        cls.root = Path(tmp.name)
        cls.program = cls.root / "example"
        for name in ("embeddings", "classify", "testing", "ai", "aiProviders", "httpClient", "services"):
            shutil.copyfile(HERE / f"starter/{name}.vel", cls.root / f"{name}.vel")
        (cls.root / "main.vel").write_text(PROGRAM)
        compile_app(cls.root, cls.program)

    def setUp(self):
        env = patch.dict(os.environ, {"VELA_ENV": "testing", "HOME": str(self.root)}, clear=True)
        env.start()
        self.addCleanup(env.stop)

    def test_decisions_and_schema_validation(self):
        self.assertEqual(self.invoke("decide", self.chain, '{"answer":false}'), "false")
        self.assertEqual(self.invoke("choose", self.chain, '{"answer":"São Miguel"}'), "São Miguel")
        self.assertEqual(self.invoke("rate", self.chain, '{"answer":4}'), "4")
        for op, bad in [("decide", 1), ("rate", 0), ("rate", True), ("choose", "unknown")]:
            self.invoke(op, self.chain, json.dumps({"answer": bad}), error="does not match")
        chain = '[{"provider":"openai","model":"a"},{"provider":"groq","model":"b"}]'
        self.assertEqual(self.invoke("fallback", chain, '{"answer":true}'), "true")

    def test_batch_checks_row_indexes_and_dimensions(self):
        rows = [{"index": 1, "embedding": [1, 2]}, {"index": 0, "embedding": [3, 4]}]
        data = json.dumps({"data": rows})
        self.assertEqual(json.loads(self.invoke("batch", "openai", data)), [[3, 4], [1, 2]])
        data = json.dumps({"embeddings": [{"values": [3, 4]}, {"values": [1, 2]}]})
        self.assertEqual(json.loads(self.invoke("batch", "gemini", data)), [[3, 4], [1, 2]])
        for i in (0, 3, "1"):
            rows[0]["index"] = i
            self.invoke("batch", "openai", json.dumps({"data": rows}), error="invalid embedding index")
        rows[0] = {"index": 1, "embedding": [1]}
        self.invoke("batch", "openai", json.dumps({"data": rows}), error="dimension mismatch")

    def test_scaled_cosine_and_ties(self):
        vectors = [[-1, 0], [1, 1], [1e200, 0], [2, 2]]
        result = json.loads(self.invoke("near", "[2,0]", json.dumps(vectors)))
        self.assertEqual([x["key"] for x in result], ["item-2", "item-1", "item-3"])
        self.assertAlmostEqual(result[0]["score"], 1)
        self.assertAlmostEqual(result[1]["score"], 2 ** -.5)
        for query in ("[0,0]", "[true,1]", '["1",2]', "[]"):
            self.invoke("near", query, json.dumps(vectors), error="expected a nonzero")
        self.invoke("near", "[1]", json.dumps(vectors), error="dimension mismatch")

    def test_cache_scopes_and_key_privacy(self):
        db = self.root / "cache.sqlite3"
        prepare(db)
        self.assertEqual(self.invoke("cached", str(db)).splitlines(), ["[0.5,-1]", "[0.5,-1]", "[1,2]"])
        con = sqlite3.connect(db)
        self.addCleanup(con.close)
        keys = con.execute("SELECT key FROM _vx_cache").fetchall()
        self.assertEqual(len(keys), 2)
        self.assertNotIn("private query", str(keys))
