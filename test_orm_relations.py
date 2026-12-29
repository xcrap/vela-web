"""Public Vela relationship, cursor and model-event behavior on each real driver."""

import json
from pathlib import Path
import shutil
import subprocess
import tempfile

from build import compile_app

HERE = Path(__file__).resolve().parent

SOURCE = r'''import orm
import ormfactory
import json

fn reject(result: Result) {
    if result.ok { fail("Unexpected successful operation") }
}

fn setup(db: string) -> Result {
    orm.schema(db, "CREATE TABLE members (id INTEGER PRIMARY KEY, name VARCHAR(50) NOT NULL, score INTEGER NOT NULL)")?
    orm.schema(db, "CREATE TABLE topics (id INTEGER PRIMARY KEY, title VARCHAR(50) NOT NULL)")?
    orm.schema(db, "CREATE TABLE comments (id INTEGER PRIMARY KEY, member_id INTEGER, FOREIGN KEY (member_id) REFERENCES members(id))")?
    orm.schema(db, "CREATE TABLE member_topic (member_id INTEGER NOT NULL, topic_id INTEGER NOT NULL, PRIMARY KEY (member_id,topic_id), FOREIGN KEY(member_id) REFERENCES members(id), FOREIGN KEY(topic_id) REFERENCES topics(id))")?
    orm.insertMany(db, "members", "[{\"id\":1,\"name\":\"Ana\",\"score\":2},{\"id\":2,\"name\":\"Eva\",\"score\":2},{\"id\":3,\"name\":\"Isa\",\"score\":2},{\"id\":4,\"name\":\"Ola\",\"score\":1},{\"id\":5,\"name\":\"Uma\",\"score\":1}]")?
    orm.insertMany(db, "topics", "[{\"id\":1,\"title\":\"Films\"},{\"id\":2,\"title\":\"Art\"},{\"id\":3,\"title\":\"Sports\"}]")?
    orm.insertMany(db, "comments", "[{\"id\":1,\"member_id\":1},{\"id\":2,\"member_id\":1},{\"id\":3,\"member_id\":2},{\"id\":4,\"member_id\":null}]")?
    return success("")
}

fn readers(db: string) -> Result {
    members = orm.table(db, "members")
    comments = orm.table(db, "comments")
    print(orm.statements(db)?)
    rows = orm.eager(members, orm.children("comments", "member_id"))?
    print(orm.statements(db)?)
    print(orm.load(db, rows, orm.named(orm.oneChild("comments", "member_id"), "first"))?)
    print(orm.eager(comments, orm.named(orm.owner("members", "member_id"), "author"))?)
    reject(orm.eager(members, orm.named(orm.children("comments", "member_id"), "name")))
    reject(orm.eager(members, orm.children("comments; DROP TABLE members", "member_id")))
    reject(orm.load(db, "[{}]", orm.children("comments", "member_id")))
    print(orm.load(db, "[]", orm.children("comments", "member_id"))?)
    a = orm.bind(members, "id", "1")
    b = orm.bind(members, "name", "Ana")
    if a.status != 200 || b.status != 200 || json.getString(b.row, "name")? != "Ana" { return failure("Binding failed") }
    check = orm.bind(members, "id", "1x")
    if check.status != 404 { return failure("Coerced id") }
    check = orm.bind(members, "id", "999")
    if check.status != 404 { return failure("Missing record") }
    check = orm.bind(orm.where(comments, "member_id", "2"), "id", "1")
    if check.status != 404 { return failure("Scope lost") }
    check = orm.bind(orm.table(db, "missing"), "id", "1")
    if check.status != 500 { return failure("Database failure hidden") }
    return success("")
}

fn cursors(db: string) -> Result {
    q = orm.table(db, "members")
    ranked = orm.orderBy(q, "score", true)
    first = orm.cursor(ranked, "", 2)?
    print(first)
    token = json.getString(first, "next_cursor")?
    second = orm.cursor(ranked, token, 2)?
    print(second)
    third = orm.cursor(ranked, json.getString(second, "next_cursor")?, 2)?
    print(third)
    print(orm.cursor(ranked, json.getString(third, "previous_cursor")?, 2)?)
    print(orm.cursor(ranked, json.getString(second, "previous_cursor")?, 2)?)
    subset = orm.where(q, "score", "2")
    one = orm.cursor(subset, "", 2)?
    print(orm.cursor(subset, json.getString(one, "next_cursor")?, 2)?)
    reject(orm.cursor(q, token, 2))
    reject(orm.cursor(orm.orderBy(q, "score", false), token, 2))
    reject(orm.cursor(q, "abc!?", 2))
    reject(orm.cursor(q, "", 0))
    reject(orm.cursor(orm.page(q, 1, 2), "", 2))
    reject(orm.cursor(orm.orderBy(orm.table(db, "comments"), "member_id", false), "", 10))
    return success("")
}

fn links(db: string) -> Result {
    rel = orm.manyToMany("topics", "member_topic", "member_id", "topic_id")
    ana = orm.link(db, "members", "1", rel)
    eva = orm.link(db, "members", "2", rel)
    print(orm.attach(ana, "[1,2]")?)
    print(orm.attach(ana, "[2]")?)
    print(orm.sync(eva, "[1]")?)
    print(orm.related(ana)?)
    print(orm.statements(db)?)
    print(orm.eager(orm.table(db, "members"), rel)?)
    print(orm.statements(db)?)
    reject(orm.attach(ana, "[2,2]"))
    reject(orm.attach(ana, "[true]"))
    reject(orm.sync(ana, "[\"1x\"]"))
    reject(orm.sync(ana, "[3,999]"))
    reject(orm.attach(orm.link(db, "members", "900", rel), "[1]"))
    print(orm.sync(ana, "[2,3]")?)
    print(orm.toggle(ana, "[1,2]")?)
    print(orm.detach(ana, "[1]")?)
    orm.begin(db)?
    orm.sync(ana, "[]")?
    orm.rollback(db)?
    print(orm.related(ana)?)
    print(orm.related(eva)?)
    return success("")
}

fn listeners(db: string) -> Result {
    q = orm.where(orm.table(db, "members"), "id", "6")
    orm.observe(db, "members")?
    orm.begin(db)?
    orm.insert(db, "members", "{\"id\":6,\"name\":\"Jim\",\"score\":1}")?
    reject(orm.events(db))
    orm.begin(db)?
    orm.update(q, "{\"name\":\"nested\"}")?
    orm.rollback(db)?
    orm.commit(db)?
    reject(orm.insert(db, "members", "{\"id\":6,\"name\":\"Jim\",\"score\":1}"))
    reject(orm.find("other.db", "members", "1"))
    orm.increment(q, "score", i64(1))?
    print(orm.nextEvent(db)?)
    print(orm.events(db)?)
    orm.begin(db)?
    orm.begin(db)?
    orm.delete(q)?
    orm.commit(db)?
    orm.rollback(db)?
    print(orm.nextEvent(db)?)
    orm.mute(db, "members")?
    orm.update(q, "{\"score\":3}")?
    orm.observe(db, "members")?
    orm.delete(q)?
    orm.delete(q)?
    print(orm.events(db)?)
    print(orm.events(db)?)
    return success("")
}

fn factories(db: string) -> Result {
    members = orm.table(db, "members")
    factory = ormfactory.define("members", "{\"id\":\"{index}\",\"name\":\"New {index}\",\"score\":0}")
    sequence = ormfactory.sequence(factory, "[{\"score\":2},{\"score\":3}]")
    sample = ormfactory.state(ormfactory.state(sequence, "{\"score\":4}"), "{\"score\":5}")
    print(ormfactory.make(sample)?)
    print(ormfactory.batch(ormfactory.startingAt(sequence, 10), 3)?)
    reject(ormfactory.batch(ormfactory.sequence(factory, "[]"), 1))
    reject(ormfactory.batch(ormfactory.state(factory, "{\"score\":{}}"), 1))
    reject(ormfactory.batch(factory, 0))
    reject(ormfactory.batch(factory, 1001))
    reject(ormfactory.batch(ormfactory.startingAt(factory, 9223372036854775807), 2))
    if orm.count(members)? != "5" { return failure("Factory preview persisted rows") }
    test = ormfactory.startingAt(sequence, 10)
    orm.mute(db, "members")?
    orm.insert(db, "members", "{\"id\":100,\"name\":\"Duplicate\",\"score\":2}")?
    orm.observe(db, "members")?
    reject(ormfactory.create(db, test, 100))
    if orm.count(members)? != "6" { return failure("Partial factory batch persisted") }
    if orm.events(db)? != "[]" { return failure("Factory emitted a failed event") }
    orm.begin(db)?
    print(ormfactory.create(db, test, 85)?)
    print(orm.count(members)?)
    orm.rollback(db)?
    if orm.count(members)? != "6" { return failure("Nested factory persisted rows") }
    print(ormfactory.create(db, test, 85)?)
    print(orm.events(db)?)
    return success("")
}

fn limits(db: string) -> Result {
    members = orm.table(db, "members")
    children = orm.children("comments", "member_id")
    factory = ormfactory.define("members", "{\"id\":\"{index}\",\"name\":\"New {index}\",\"score\":0}")
    orm.begin(db)?
    ormfactory.create(db, ormfactory.startingAt(factory, 200), 129)?
    reject(orm.eager(orm.page(members, 1, 129), children))
    orm.eager(orm.page(members, 1, 128), children)?
    notes = ormfactory.define("comments", "{\"id\":\"{index}\",\"member_id\":1}")
    ormfactory.create(db, ormfactory.startingAt(notes, 10), 998)?
    owner = orm.where(members, "id", "1")
    orm.eager(owner, children)?
    orm.insert(db, "comments", "{\"id\":1008,\"member_id\":1}")?
    reject(orm.eager(owner, children))
    // Rank in SQL before applying the 1,000-row graph budget.
    top = orm.takeRelated(orm.orderRelated(children, "id", true), 2)
    sample = json.raw(orm.eagerOne(owner, top)?, "comments")?
    if json.get(json.at(sample, 1)?, "id")? != "1007" { return failure("Wrong related page") }
    latest = orm.eagerOne(owner, orm.latestChild("comments", "member_id"))?
    if json.get(json.raw(latest, "comments")?, "id")? != "1008" { return failure("Lost latest child") }
    orm.rollback(db)?
    return success("")
}

fn main() {
    db = orm.connection("")
    setup(db)?
    readers(db)?
    cursors(db)?
    links(db)?
    listeners(db)?
    factories(db)?
    limits(db)?
}
'''


def verify_relations(test, env):
    with tempfile.TemporaryDirectory(dir=test.base) as tmp:
        app = Path(tmp)
        for module in ("orm.vel", "ormfactory.vel"):
            shutil.copyfile(HERE / "starter" / module, app / module)
        (app / "main.vel").write_text(SOURCE)
        program = app / "relations"
        compile_app(app, program)
        out = subprocess.run([program], cwd=app, env=env, capture_output=True, timeout=30, text=True)
        test.assertEqual(out.returncode, 0, out.stderr + out.stdout[-800:])
    rows = iter(json.loads(line) for line in out.stdout.splitlines())
    before = next(rows)
    test.assertEqual(next(rows) - before, 2)
    parents = next(rows)
    test.assertEqual([[r["id"] for r in p["comments"]] for p in parents], [[1, 2], [3], [], [], []])
    test.assertEqual([p["first"]["id"] if p["first"] else None for p in parents], [1, 3, None, None, None])
    test.assertEqual([c["author"]["name"] if c["author"] else None for c in next(rows)], ["Ana", "Ana", "Eva", None])
    test.assertEqual(next(rows), [])
    first, second, third, back, start, scoped = (next(rows) for _ in range(6))
    test.assertEqual([[u["id"] for u in page["data"]] for page in [first, second, third, scoped]],
                     [[1, 2], [3, 4], [5], [3]])
    test.assertEqual(first, start)
    test.assertEqual(second, back)
    test.assertIsNone(first["previous_cursor"])
    test.assertIsNone(third["next_cursor"])
    test.assertIsNone(scoped["next_cursor"])
    test.assertEqual(next(rows), {"attached": [1, 2], "detached": []})
    test.assertEqual(next(rows), {"attached": [], "detached": []})
    test.assertEqual(next(rows), {"attached": [1], "detached": []})
    test.assertEqual(next(rows), [{"id": 1, "title": "Films"}, {"id": 2, "title": "Art"}])
    before, linked, after = next(rows), next(rows), next(rows)
    test.assertEqual(after - before, 2)
    test.assertEqual([[r["id"] for r in p["topics"]] for p in linked], [[1, 2], [1], [], [], []])
    test.assertEqual(next(rows), {"attached": [3], "detached": [1]})
    test.assertEqual(next(rows), {"attached": [1], "detached": [2]})
    test.assertEqual(next(rows), {"attached": [], "detached": [1]})
    test.assertEqual(next(rows), [{"id": 3, "title": "Sports"}])
    test.assertEqual(next(rows), [{"id": 1, "title": "Films"}])
    event = {"model": "members", "operation": "insert", "event": "created", "affected": 1, "id": 6}
    test.assertEqual(next(rows), event)
    test.assertEqual(next(rows), [dict(event, operation="increment", event="updated", id="6")])
    test.assertIsNone(next(rows))
    test.assertEqual(next(rows), [dict(event, operation="delete", event="deleted", id="6")])
    test.assertEqual(next(rows), [])
    test.assertEqual(next(rows), {"id": 1, "name": "New 1", "score": 5})
    test.assertEqual(next(rows), [{"id": i, "name": f"New {i}", "score": 2 + i % 2} for i in range(10, 13)])
    test.assertEqual([next(rows), next(rows), next(rows)], [85, 91, 85])
    test.assertEqual(next(rows), [dict(event, operation="insertMany", affected=85, id=None)])
    test.assertEqual(list(rows), [])
