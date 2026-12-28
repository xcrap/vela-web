"""Exercise the same nested model API with each isolated database fixture."""

import json
from pathlib import Path
import shutil
import subprocess
import tempfile

from build import compile_app

SOURCE = r'''import orm
import ormfactory
import json

fn reject(value: Result) {
    if value.ok { fail("Unexpected successful relationship") }
}

fn setup(db: string) -> Result {
    orm.schema(db, "CREATE TABLE presses (id INTEGER PRIMARY KEY)")?
    orm.schema(db, "CREATE TABLE novels (id INTEGER PRIMARY KEY, press_id INTEGER, state VARCHAR(50))")?
    orm.schema(db, "CREATE TABLE reviews (id INTEGER PRIMARY KEY, novel_id INTEGER)")?
    orm.schema(db, "CREATE TABLE marks (id INTEGER PRIMARY KEY, subject_type VARCHAR(50), subject_id INTEGER)")?
    orm.schema(db, "CREATE TABLE novel_tag (novel_id INTEGER, label_id INTEGER)")?
    orm.schema(db, "CREATE TABLE labels (id INTEGER PRIMARY KEY)")?
    orm.insertMany(db, "presses", "[{\"id\":1},{\"id\":2},{\"id\":3}]")?
    orm.insertMany(db, "novels", "[{\"id\":1,\"press_id\":1,\"state\":\"ready\"},{\"id\":2,\"press_id\":1,\"state\":\"draft\"},{\"id\":3,\"press_id\":2,\"state\":\"ready\"}]")?
    orm.insertMany(db, "reviews", "[{\"id\":1,\"novel_id\":1},{\"id\":2,\"novel_id\":1},{\"id\":3,\"novel_id\":3}]")?
    orm.insertMany(db, "marks", "[{\"id\":1,\"subject_type\":\"press\",\"subject_id\":1},{\"id\":2,\"subject_type\":\"novel\",\"subject_id\":1},{\"id\":3,\"subject_type\":\"novel\",\"subject_id\":2},{\"id\":4,\"subject_type\":null,\"subject_id\":null}]")?
    orm.insertMany(db, "novel_tag", "[{\"novel_id\":1,\"label_id\":2},{\"novel_id\":2,\"label_id\":2},{\"novel_id\":3,\"label_id\":1}]")?
    orm.insertMany(db, "labels", "[{\"id\":1},{\"id\":2}]")?
    return success("")
}

fn graphs(db: string) -> Result {
    presses = orm.table(db, "presses")
    novels = orm.children("novels", "press_id")
    reviews = orm.children("reviews", "novel_id")
    labels = orm.manyToMany("labels", "novel_tag", "novel_id", "label_id")
    branch = orm.nested(orm.nested(novels, reviews), labels)
    before = orm.queryCount()
    print(orm.eager(presses, branch)?)
    print(orm.queryCount() - before)
    before = orm.queryCount()
    print(orm.eager(orm.table(db, "reviews"), orm.nested(orm.owner("novels", "novel_id"),
        orm.nested(orm.owner("presses", "press_id"), orm.counted(novels))))?)
    print(orm.queryCount() - before)
    before = orm.queryCount()
    print(orm.eager(orm.where(presses, "id", "3"), branch)?)
    print(orm.queryCount() - before)
    direct = orm.through("reviews", "novels", "press_id", "novel_id")
    result = orm.eager(presses, direct)?
    result = orm.load(db, result, orm.named(orm.oneThrough("reviews", "novels", "press_id", "novel_id"), "first"))?
    result = orm.load(db, result, orm.named(orm.latestChild("novels", "press_id"), "last"))?
    result = orm.load(db, result, orm.counted(direct))?
    result = orm.load(db, result, orm.counted(orm.matching(novels, "state", "ready")))?
    print(orm.load(db, result, orm.matching(novels, "state", "draft' OR 1 = 1 --"))?)
    print(orm.eager(orm.table(db, "novels"), orm.counted(labels))?)
    print(orm.stats()?)
    preview = orm.columns(novels, "state")
    print(orm.eagerOne(orm.where(presses, "id", "1"), preview)?)
    print(orm.eagerOne(orm.where(presses, "id", "99"), preview)?)
    first = orm.eagerCursor(presses, orm.nested(orm.columns(novels, "id"), reviews), "", 1)?
    print(first)
    print(orm.eagerCursor(presses, preview, json.getString(first, "next_cursor")?, 1)?)
    reject(orm.eagerCursor(presses, preview, "", 129))
    reject(orm.load(db, "[]", orm.nested(preview, reviews)))
    reject(orm.load(db, "[]", orm.columns(novels, "id, ID")))
    reject(orm.load(db, "[]", orm.columns(novels, "id FROM novels")))
    reject(orm.load(db, "[]", orm.columns(novels, "__vw_owner")))
    return success("")
}

fn subjects(db: string) -> Result {
    mapping = orm.morphTo("subject", "{\"novel\":\"novels\",\"press\":\"presses\"}")
    before = orm.queryCount()
    print(orm.eager(orm.table(db, "marks"), mapping)?)
    print(orm.queryCount() - before)
    print(orm.eager(orm.table(db, "presses"), orm.morphMany("marks", "subject", "press"))?)
    print(orm.eager(orm.table(db, "novels"), orm.morphOne("marks", "subject", "novel"))?)
    reject(orm.load(db, "[{\"subject_type\":\"other\",\"subject_id\":1}]", mapping))
    reject(orm.load(db, "[{\"subject_type\":null,\"subject_id\":1}]", mapping))
    reject(orm.load(db, "[]", orm.morphTo("subject", "{\"bad\":\"presses; DELETE\"}")))
    return success("")
}

fn limits(db: string) -> Result {
    novels = orm.children("novels", "press_id")
    reviews = orm.children("reviews", "novel_id")
    reject(orm.load(db, "[]", orm.nested(novels, orm.children("bad-table", "novel_id"))))
    reject(orm.load(db, "[]", orm.nested(orm.nested(novels, reviews), reviews)))
    reject(orm.load(db, "[]", orm.nested(orm.counted(novels), reviews)))
    reject(orm.load(db, "[]", orm.matching(novels, "state --", "draft")))
    reject(orm.load(db, "[]", orm.Relation("novels", "[\"where\",null,null,null]")))
    reject(orm.eager(orm.table(db, "presses"), orm.nested(novels, orm.named(reviews, "state"))))
    deep = novels
    for i in 0..8 { deep = orm.nested(novels, deep) }
    reject(orm.load(db, "[]", deep))
    seed = ormfactory.define("novels", "{\"id\":\"{index}\",\"press_id\":1,\"state\":\"ready\"}")
    ormfactory.create(db, ormfactory.startingAt(seed, 10), 130)?
    query = orm.where(orm.table(db, "presses"), "id", "1")
    before = orm.queryCount()
    print(orm.eager(query, orm.nested(novels, orm.counted(reviews)))?)
    print(orm.queryCount() - before)
    return success("")
}

fn main() {
    db = orm.connection("")
    setup(db)?
    graphs(db)?
    subjects(db)?
    limits(db)?
}
'''


def verify_graph(test, env):
    with tempfile.TemporaryDirectory(dir=test.base) as tmp:
        app = Path(tmp)
        for module in ("orm.vel", "ormfactory.vel"):
            shutil.copyfile(Path(__file__).parent / "starter" / module, app / module)
        (app / "main.vel").write_text(SOURCE)
        program = app / "graph"
        compile_app(app, program)
        run = subprocess.run([program], cwd=app, env=env, capture_output=True, timeout=30, text=True)
        test.assertEqual(run.returncode, 0, run.stderr + run.stdout[-400:])
    items = iter(json.loads(line) for line in run.stdout.splitlines())
    parents = next(items)
    test.assertEqual(next(items), 4)
    test.assertEqual(parents[2]["novels"], [])
    novels = [b for press in parents for b in press["novels"]]
    test.assertEqual([[r["id"] for r in b["reviews"]] for b in novels], [[1, 2], [], [3]])
    test.assertEqual([b["labels"] for b in novels], [[{"id": 2}], [{"id": 2}], [{"id": 1}]])
    test.assertEqual([r["novels"]["presses"]["novels_count"] for r in next(items)], [2, 2, 1])
    test.assertEqual(next(items), 4)
    test.assertEqual(next(items), [{"id": 3, "novels": []}])
    test.assertEqual(next(items), 2)
    rows = next(items)
    test.assertEqual([[r["id"] for r in row["reviews"]] for row in rows], [[1, 2], [3], []])
    test.assertEqual([r["first"]["id"] if r["first"] else None for r in rows], [1, 3, None])
    test.assertEqual([r["last"]["id"] if r["last"] else None for r in rows], [2, 3, None])
    test.assertEqual([row["reviews_count"] for row in rows], [2, 1, 0])
    test.assertEqual([row["novels_count"] for row in rows], [1, 1, 0])
    test.assertTrue(all(not row["novels"] for row in rows))
    test.assertEqual([row["labels_count"] for row in next(items)], [1, 1, 1])
    stats = next(items)
    test.assertEqual(stats["warnings"], [])
    test.assertEqual(stats["writes"], 12)
    test.assertEqual(stats["failed"], 0)
    test.assertEqual(next(items), {"id": 1, "novels": [{"state": "ready"}, {"state": "draft"}]})
    test.assertIsNone(next(items))
    page = next(items)
    test.assertEqual(page["data"][0]["novels"][1], {"id": 2, "reviews": []})
    test.assertIsNone(page["previous_cursor"])
    test.assertEqual(page["per_page"], 1)
    page = next(items)
    test.assertEqual(page["data"], [{"id": 2, "novels": [{"state": "ready"}]}])
    test.assertTrue(page["previous_cursor"])
    targets = [row["subject"] for row in next(items)]
    test.assertEqual(targets[0], {"id": 1})
    test.assertEqual([t["state"] for t in targets[1:3]], ["ready", "draft"])
    test.assertIsNone(targets[3])
    test.assertEqual(next(items), 3)
    test.assertEqual([[m["id"] for m in r["marks"]] for r in next(items)], [[1], [], []])
    test.assertEqual([r["marks"]["id"] if r["marks"] else None for r in next(items)], [2, 3, None])
    batch = next(items)[0]["novels"]
    test.assertEqual(len(batch), 132)
    test.assertEqual(sum(r["reviews_count"] for r in batch), 2)
    test.assertEqual(next(items), 4)
    test.assertEqual(list(items), [])
