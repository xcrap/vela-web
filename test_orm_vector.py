"""Exact vector queries exercise the same private fixtures as the ORM."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from build import compile_app
import test_orm


APP = r'''import ai
import orm
import ormVector
import testing

fn reject(result: Result) {
    if result.ok { fail("Unexpected vector search success") }
}

fn main() {
    db = arg(1)
    orm.schema(db, "CREATE TABLE passages (id INTEGER PRIMARY KEY, tenant TEXT, title TEXT, embedding TEXT)")?
    orm.insertMany(db, "passages", arg(2))?
    all = orm.table(db, "passages")
    q = orm.where(all, "tenant", "main")
    options = ormVector.Options(3, 5, -1.0)
    testing.preventStrayRequests()?
    testing.embedding("[1,0]")?
    target = ai.embedWith("openai", "demo", "Find the café")?
    before = orm.queryCount()
    print(ormVector.nearest(q, "embedding", target, "id, title", options)?)
    if orm.queryCount() != before + 1 { fail("Unexpected number of queries") }
    print(ormVector.nearest(q, "embedding", target, "id", ormVector.Options(5, 5, 0.6))?)
    print(ormVector.nearest(q, "embedding", target, "id", ormVector.Options(5, 5, -1.0))?)
    none = orm.where(all, "tenant", "missing")
    print(ormVector.nearest(none, "embedding", target, "id", options)?)
    reject(ormVector.nearest(q, "embedding", target, "id", ormVector.Options(3, 4, 1.0)))
    reject(ormVector.nearest(q, "embedding", target, "id", ormVector.Options(0, 5, 0.0)))
    reject(ormVector.nearest(q, "embedding", target, "id", ormVector.Options(101, 200, 0.0)))
    reject(ormVector.nearest(q, "embedding", target, "id", ormVector.Options(1, 1000, 0.0)))
    reject(ormVector.nearest(q, "embedding", target, "id", ormVector.Options(6, 5, 0.0)))
    reject(ormVector.nearest(q, "embedding", target, "id", ormVector.Options(1, 5, 1.1)))
    reject(ormVector.nearest(q, "embedding", target, "id, EMBEDDING", options))
    reject(ormVector.nearest(q, "embedding", target, "id,id", options))
    reject(ormVector.nearest(q, "embedding", target, "id + 1", options))
    reject(ormVector.nearest(q, "embedding,title", target, "id", options))
    reject(ormVector.nearest(orm.page(q, 1, 2), "embedding", target, "id", options))
    reject(ormVector.nearest(orm.orderBy(q, "title", true), "embedding", target, "id", options))
    reject(ormVector.nearest(none, "embedding", "[0,0]", "id", options))
    reject(ormVector.nearest(q, "embedding", "[1,2,3]", "id", options))
    reject(ormVector.nearest(orm.where(all, "tenant", "broken"), "embedding", target, "id", options))
    reject(ormVector.nearest(orm.where(all, "tenant", "zero"), "embedding", target, "id", options))
    testing.assertCount("ai", "POST", 1)?
}
'''


class Vectors(unittest.TestCase):
    server = test_orm.Models.server
    test_postgres = test_orm.Models.test_postgres
    test_mariadb = test_orm.Models.test_mariadb
    test_oracle_mysql = test_orm.Models.test_oracle_mysql

    @classmethod
    def setUpClass(cls):
        scratch = test_orm.ROOT / ".build"
        scratch.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(prefix="ormv-", dir=scratch)
        cls.addClassCleanup(tmp.cleanup)
        cls.base = Path(tmp.name)
        cls.env = {"PATH": os.environ["PATH"], "TMPDIR": tmp.name, "HOME": tmp.name,
                   "LC_ALL": "C.UTF-8" if test_orm.LINUX else "C"}
        for name in ("orm", "ormVector", "strings", "support", "embeddings", "ai", "aiProviders",
                     "services", "httpClient", "testing"):
            shutil.copyfile(test_orm.HERE / f"starter/{name}.vel", cls.base / f"{name}.vel")
        (cls.base / "main.vel").write_text(APP)
        cls.exe = cls.base / "vectors"
        compile_app(cls.base, cls.exe)

    def test_sqlite(self):
        self.verify_database(self.base / "vectors.db")

    def verify_database(self, database):
        title = 'Café "Blue"'
        data = [(7, "main", "late tie", "[8,0]"), (1, "main", "negative", "[-2,0]"),
                (2, "main", title, "[1e140,0]"), (3, "main", None, "[3,4]"),
                (4, "main", "skipped", None), (6, "main", "orthogonal", "[0,1]"),
                (8, "broken", "external", "bogus"), (9, "zero", "invalid", "[0,0]")]
        rows = [dict(id=i, tenant=t, title=label, embedding=vector) for i, t, label, vector in data]
        run = subprocess.run([self.exe, str(database), json.dumps(rows)], cwd=self.base,
                             env=dict(self.env, VELA_ENV="testing"),
                             capture_output=True, text=True, timeout=30)
        self.assertEqual(run.returncode, 0, run.stderr + run.stdout)
        hits, threshold, full, empty = map(json.loads, run.stdout.splitlines())
        self.assertEqual(hits, [{"row": {"id": 2, "title": title}, "score": 1},
                                {"row": {"id": 7, "title": "late tie"}, "score": 1},
                                {"row": {"id": 3, "title": None}, "score": 0.6}])
        self.assertEqual([item["row"] for item in full], [{"id": i} for i in [2, 7, 3, 6, 1]])
        self.assertEqual([item["score"] for item in full], [1, 1, 0.6, 0, -1])
        self.assertEqual(threshold, full[:3])
        self.assertEqual(empty, [])


if __name__ == "__main__":
    unittest.main()
