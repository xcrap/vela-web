"""Grouped predicates, subqueries and ranked relation loads on each ORM driver."""

import json
from pathlib import Path
import shutil
import subprocess
import tempfile

from build import compile_app


SOURCE = r'''import orm

fn reject(value: Result) {
    if value.ok { fail("Unexpected successful operation") }
}

fn seed(db: string) -> Result {
    orm.schema(db, "CREATE TABLE teams (id INTEGER PRIMARY KEY)")?
    orm.schema(db, "CREATE TABLE entries (id INTEGER PRIMARY KEY, team_id INTEGER, score INTEGER, goal INTEGER, kind VARCHAR(40))")?
    orm.schema(db, "CREATE TABLE team_picks (team_id INTEGER, entry_id INTEGER, priority INTEGER, note VARCHAR(40), PRIMARY KEY(team_id, entry_id))")?
    orm.insertMany(db, "teams", "[{\"id\":1},{\"id\":2},{\"id\":3}]")?
    orm.insertMany(db, "entries", "[{\"id\":1,\"team_id\":1,\"score\":5,\"goal\":4,\"kind\":\"red\"},{\"id\":2,\"team_id\":1,\"score\":9,\"goal\":10,\"kind\":\"blue\"},{\"id\":3,\"team_id\":1,\"score\":9,\"goal\":8,\"kind\":\"gold\"},{\"id\":4,\"team_id\":2,\"score\":12,\"goal\":14,\"kind\":\"blue\"},{\"id\":5,\"team_id\":2,\"score\":null,\"goal\":1,\"kind\":\"red\"}]")?
    return orm.insertMany(db, "team_picks", "[{\"team_id\":1,\"entry_id\":1,\"priority\":2,\"note\":\"ok\"},{\"team_id\":1,\"entry_id\":2,\"priority\":7,\"note\":\"ok\"},{\"team_id\":2,\"entry_id\":1,\"priority\":8,\"note\":null}]")
}

fn winning(q: orm.Query) -> orm.Query {
    return orm.whereColumn(q, "score", ">", "goal")
}

fn predicates(db: string) -> Result {
    entries = orm.table(db, "entries")
    team = orm.where(entries, "team_id", "1")
    kind = "blue"
    choices = orm.whereAny(team, fn[kind](q) {
        return orm.where(orm.whereBetween(q, "score", "4", "6"), "kind", kind)
    })
    print(orm.pluck(choices, "id")?)
    print(orm.pluck(orm.scope(choices, winning), "id")?)
    print(orm.pluck(orm.whereNot(entries, winning), "id")?)
    print(orm.pluck(orm.whereNotBetween(entries, "score", "6", "10"), "id")?)
    print(orm.pluck(orm.whereNotIn(entries, "id", "[1,2,4]"), "id")?)
    teams = orm.table(db, "teams")
    selected = orm.whereInQuery(teams, "id", orm.scope(entries, winning), "team_id")
    print(orm.all(selected)?)
    print(orm.pluck(orm.whereAny(entries, fn[](q) {
        return orm.whereNull(orm.scope(q, winning), "score")
    }), "id")?)
    print(orm.pluck(orm.whereCompare(entries, "kind", "LIKE", "b%"), "id")?)
    reject(orm.all(orm.whereCompare(entries, "kind", "= ? --", "red")))
    orm.begin(db)?
    print(orm.delete(choices)?)
    print(orm.pluck(entries, "id")?)
    orm.rollback(db)?
    reject(orm.delete(orm.whereAny(entries, fn[](q) { return q })))
    reject(orm.all(orm.scope(entries, fn[](q) { return orm.page(q, 1, 1) })))
    reject(orm.all(orm.scope(entries, fn[](q) { return orm.where(orm.table(q.database, "teams"), "id", "1") })))
    reject(orm.all(orm.whereInQuery(entries, "id", orm.table("elsewhere", "teams"), "id")))
    reject(orm.all(orm.whereInQuery(entries, "id", orm.page(teams, 1, 2), "id")))
    reject(orm.all(orm.whereInQuery(entries, "id", teams, "id) --")))
    // Missing inner columns must fail even when the outer table has them.
    reject(orm.all(orm.whereInQuery(entries, "team_id", teams, "team_id")))
    unseen = orm.scope(teams, fn[](q) { return orm.where(q, "kind", "blue") })
    reject(orm.all(orm.whereInQuery(entries, "team_id", unseen, "id")))
    reject(orm.all(orm.whereColumn(entries, "score", "= 1 OR", "goal")))
    reject(orm.all(orm.whereColumn(entries, "score", "=", "goal OR id")))
    reject(orm.delete(orm.whereNotIn(entries, "id", "[]")))
    deep = entries
    for i in 0..9 { deep = orm.whereInQuery(entries, "id", deep, "id") }
    reject(orm.all(deep))
    if orm.count(entries)? != "5" { return failure("Invalid filter changed rows") }
    return success("")
}

fn ranks(db: string) -> Result {
    teams = orm.table(db, "teams")
    entries = orm.children("entries", "team_id")
    top = orm.takeRelated(orm.orderRelated(entries, "score", true), 2)
    before = orm.queryCount()
    print(orm.eager(teams, orm.columns(top, "kind"))?)
    print(orm.queryCount() - before)
    best = orm.ofMany(orm.matchingCompare(entries, "kind", "<>", "blue"), "score", true)
    print(orm.eager(teams, orm.columns(best, "id"))?)
    print(orm.eager(teams, orm.columns(orm.ofMany(entries, "score", false), "id"))?)
    reject(orm.load(db, "[]", orm.orderRelated(entries, "id,goal", true)))
    reject(orm.load(db, "[]", orm.takeRelated(entries, 0)))
    reject(orm.load(db, "[]", orm.takeRelated(entries, 1001)))
    reject(orm.load(db, "[]", orm.takeRelated(top, 3)))
    reject(orm.load(db, "[]", orm.counted(top)))
    reject(orm.load(db, "[]", orm.columns(top, "__vw_rank")))
    reject(orm.all(orm.whereHas(teams, top)))
    reject(orm.load(db, "[]", orm.matchingCompare(entries, "id", "= 0 OR", "1")))
    return success("")
}

fn groups(db: string) -> Result {
    entries = orm.table(db, "entries")
    group = orm.groupBy("team_id")
    print(orm.groupCount(orm.whereNotNull(entries, "score"), group)?)
    print(orm.groupSum(entries, orm.having(group, ">", "12.5"), "score")?)
    print(orm.groupAvg(orm.where(entries, "kind", "blue"), group, "score")?)
    print(orm.groupMin(orm.page(orm.orderBy(entries, "aggregate", true), 1, 1), group, "score")?)
    print(orm.groupMax(entries, orm.having(orm.groupBy("team_id, kind"), ">=", "10"), "score")?)
    reject(orm.groupCount(entries, orm.groupBy("team_id, TEAM_ID")))
    reject(orm.groupCount(entries, orm.groupBy("aggregate")))
    reject(orm.groupCount(entries, orm.groupBy("team_id HAVING 1")))
    reject(orm.groupCount(entries, orm.having(group, "= 1 OR", "0")))
    reject(orm.groupCount(entries, orm.having(group, ">", "1 OR 1 = 1")))
    reject(orm.groupCount(entries, orm.having(group, ">", "1.")))
    reject(orm.groupCount(orm.orderBy(entries, "id", false), group))
    reject(orm.groupSum(entries, group, "score) FROM entries"))
    return success("")
}

fn sets(db: string) -> Result {
    entries = orm.table(db, "entries")
    teams = orm.whereCompare(orm.table(db, "teams"), ">BAD", ">", "0")
    reject(orm.join(entries, teams, "team_id", "id", "id", "id AS team"))
    teams = orm.whereCompare(orm.table(db, "teams"), "id", ">", "1")
    picked = orm.where(entries, "kind", "blue")
    print(orm.join(teams, picked, "id", "team_id", "id", "id AS selected, score")?)
    print(orm.leftJoin(teams, picked, "id", "team_id", "id", "id AS selected")?)
    first = orm.where(entries, "team_id", "1")
    print(orm.union(first, picked, "id, kind")?)
    print(orm.unionAll(orm.page(orm.orderBy(first, "id", true), 1, 4), picked, "id")?)
    reject(orm.join(entries, teams, "team_id", "id", "id", "id"))
    reject(orm.join(entries, teams, "team_id", "id", "id", "id AS team_id;"))
    reject(orm.leftJoin(entries, teams, "team_id OR 1", "id", "id", "id AS team"))
    reject(orm.union(entries, orm.table("other", "entries"), "id"))
    reject(orm.union(entries, orm.page(entries, 1, 1), "id"))
    reject(orm.unionAll(entries, picked, "id FROM entries"))
    reject(orm.union(orm.page(entries, 1, 1001), picked, "id"))
    return success("")
}

fn picks(db: string) -> Result {
    teams = orm.table(db, "teams")
    links = orm.manyToMany("entries", "team_picks", "team_id", "entry_id")
    ordered = orm.orderByPivot(links, "priority", true)
    details = orm.withPivot(orm.columns(ordered, "id"), "priority, note")
    print(orm.eager(teams, orm.takeRelated(details, 1))?)
    print(orm.related(orm.link(db, "teams", "1", details))?)
    ok = orm.wherePivot(links, "note", "ok")
    print(orm.eager(orm.whereHas(teams, ok), orm.counted(ok))?)
    print(orm.all(orm.whereHas(teams, orm.wherePivot(links, "note", "ok' OR 1 = 1 --")))?)
    reject(orm.attach(orm.link(db, "teams", "1", details), "[3]"))
    reject(orm.load(db, "[]", orm.withPivot(links, "note,NOTE")))
    reject(orm.load(db, "[]", orm.withPivot(links, "priority FROM team_picks")))
    reject(orm.load(db, "[]", orm.counted(details)))
    reject(orm.load(db, "[]", orm.wherePivot(orm.children("entries", "team_id"), "note", "ok")))
    reject(orm.load(db, "[]", orm.orderByPivot(orm.children("entries", "team_id"), "id", true)))
    return success("")
}

fn tags(db: string) -> Result {
    orm.schema(db, "CREATE TABLE topic_tags (id INTEGER PRIMARY KEY)")?
    orm.schema(db, "CREATE TABLE tag_links (subject_id INTEGER, subject_type VARCHAR(24), tag_id INTEGER, note VARCHAR(40) NOT NULL, PRIMARY KEY(subject_type,subject_id,tag_id))")?
    orm.insertMany(db, "topic_tags", "[{\"id\":1},{\"id\":2},{\"id\":3}]")?
    teams = orm.morphToMany("topic_tags", "tag_links", "subject", "tag_id", "team")
    entries = orm.morphToMany("topic_tags", "tag_links", "subject", "tag_id", "entry")
    team = orm.link(db, "teams", "1", teams)
    entry = orm.link(db, "entries", "1", entries)
    orm.attachWithPivot(team, "[1,2]", "{\"note\":\"team only\"}")?
    orm.attachWithPivot(entry, "[1]", "{\"note\":\"entry only\"}")?
    orm.attachWithPivot(team, "[2]", "{\"note\":\"ignore\"}")?
    reject(orm.updatePivot(team, "1", "{\"SUBJECT_TYPE\":\"entry\"}"))
    reject(orm.updatePivot(team, "1", "{\"tag_id\":3}"))
    reject(orm.attachWithPivot(team, "[3]", "{\"subject_id\":2}"))
    reject(orm.attachWithPivot(team, "[3]", "{\"note\":[]}"))
    reject(orm.updatePivot(team, "3", "{\"note\":\"missing\"}"))
    reject(orm.updatePivot(team, "1", "{\"note\":\"first\",\"NOTE\":\"last\"}"))
    reject(orm.updatePivot(team, "1", "{\"note\":null}"))
    print(orm.updatePivot(team, "1", "{\"note\":\"first\"}")?)
    fields = orm.withPivot(teams, "note")
    print(orm.related(orm.link(db, "teams", "1", fields))?)
    reject(orm.syncWithPivot(team, "[3]", "{\"note\":null}"))
    print(orm.related(team)?)
    print(orm.syncWithPivot(team, "[2,3]", "{\"note\":\"synced\"}")?)
    print(orm.eager(orm.table(db, "teams"), fields)?)
    inverse = orm.morphedByMany("teams", "tag_links", "subject", "tag_id", "team")
    print(orm.eager(orm.whereHas(orm.table(db, "topic_tags"), inverse), inverse)?)
    orm.detach(orm.link(db, "topic_tags", "2", inverse), "[1]")?
    print(orm.related(team)?)
    print(orm.related(orm.link(db, "entries", "1", orm.withPivot(entries, "note")))?)
    reject(orm.load(db, "[]", orm.morphToMany("topic_tags", "tag_links", "subject", "subject_type", "team")))
    reject(orm.load(db, "[]", orm.morphToMany("topic_tags", "tag_links", "subject", "tag_id", "")))
    return success("")
}

fn batches(db: string) -> Result {
    // At 128 keys both the data and the owner/type bindings require batching.
    keys = ""
    rows = ""
    for i in 10..138 {
        if i != 10 {
            keys = keys + ","
            rows = rows + ","
        }
        keys = keys + text(i)
        rows = rows + "{\"id\":" + text(i) + "}"
    }
    keys = "[" + keys + "]"
    orm.insertMany(db, "topic_tags", "[" + rows + "]")?
    tags = orm.morphToMany("topic_tags", "tag_links", "subject", "tag_id", "team")
    link = orm.link(db, "teams", "2", tags)
    orm.observe(db, "tag_links")?
    orm.attachWithPivot(link, keys, "{\"note\":\"new\"}")?
    reject(orm.attachWithPivot(link, "[1]", "{\"note\":\"overflow\"}"))
    orm.syncWithPivot(link, keys, "{\"note\":\"saved\"}")?
    selected = orm.where(orm.table(db, "teams"), "id", "2")
    print(orm.eagerOne(selected, orm.counted(orm.wherePivot(tags, "note", "saved")))?)
    orm.sync(link, "[]")?
    print(orm.events(db)?)
    print(orm.related(link)?)
    return success("")
}

fn main() {
    db = orm.connection("")
    seed(db)?
    predicates(db)?
    groups(db)?
    sets(db)?
    ranks(db)?
    picks(db)?
    tags(db)?
    batches(db)?
}
'''


def verify_scopes(test, env):
    with tempfile.TemporaryDirectory(dir=test.base) as tmp:
        app = Path(tmp)
        shutil.copyfile(Path(__file__).parent / "starter/orm.vel", app / "orm.vel")
        (app / "main.vel").write_text(SOURCE)
        program = app / "scopes"
        compile_app(app, program)
        result = subprocess.run([program], cwd=app, env=env, capture_output=True, timeout=30, text=True)
        test.assertEqual(result.returncode, 0, result.stderr + result.stdout)
    rows = iter(json.loads(line) for line in result.stdout.splitlines())
    test.assertEqual([next(rows) for _ in range(10)], [
        [1, 2], [1], [2, 4], [1, 4], [3, 5], [{"id": 1}], [1, 3, 5], [2, 4], 2, [3, 4, 5],
    ])
    # Exact numeric driver values may arrive as strings.
    for expected in [([1, 2], [3, 1]), ([1], [23]), ([1, 2], [9, 12]), ([2], [12]), ([2], [12])]:
        data = next(rows)
        test.assertEqual(([r["team_id"] for r in data], [float(r["aggregate"]) for r in data]), expected)
    test.assertEqual(data[0]["kind"], "blue")
    test.assertEqual(next(rows), [{"id": 2, "selected": 4, "score": 12}])
    test.assertEqual(next(rows), [{"id": 2, "selected": 4}, {"id": 3, "selected": None}])
    test.assertEqual([r["id"] for r in next(rows)], [1, 2, 3, 4])
    test.assertEqual([r["id"] for r in next(rows)], [4, 3, 2, 2])
    test.assertEqual([p["entries"] for p in next(rows)], [
        [{"kind": "blue"}, {"kind": "gold"}], [{"kind": "blue"}, {"kind": "red"}], [],
    ])
    test.assertEqual(next(rows), 2)
    test.assertEqual([p["entries"] for p in next(rows)], [{"id": 3}, {"id": 5}, None])
    test.assertEqual([p["entries"] for p in next(rows)], [{"id": 1}, {"id": 4}, None])
    best = {"id": 2, "pivot": {"priority": 7, "note": "ok"}}
    test.assertEqual([p["entries"] for p in next(rows)], [
        [best], [{"id": 1, "pivot": {"priority": 8, "note": None}}], [],
    ])
    test.assertEqual(next(rows), [best, {"id": 1, "pivot": {"priority": 2, "note": "ok"}}])
    test.assertEqual(next(rows), [{"id": 1, "entries_count": 2}])
    test.assertEqual(next(rows), [])
    test.assertEqual(next(rows), 1)
    test.assertEqual(next(rows), [{"id": 1, "pivot": {"note": "first"}}, {"id": 2, "pivot": {"note": "team only"}}])
    test.assertEqual(next(rows), [{"id": 1}, {"id": 2}])
    test.assertEqual(next(rows), {"attached": [3], "detached": [1]})
    test.assertEqual([t["topic_tags"] for t in next(rows)], [
        [{"id": i, "pivot": {"note": "synced"}} for i in [2, 3]], [], [],
    ])
    test.assertEqual(next(rows), [{"id": i, "teams": [{"id": 1}]} for i in [2, 3]])
    test.assertEqual(next(rows), [{"id": 3}])
    test.assertEqual(next(rows), [{"id": 1, "pivot": {"note": "entry only"}}])
    test.assertEqual(next(rows), {"id": 2, "topic_tags_count": 128})
    test.assertEqual([(event["event"], event["affected"]) for event in next(rows)],
                     [("created", 128), ("updated", 128), ("deleted", 128)])
    test.assertEqual(next(rows), [])
    test.assertEqual(list(rows), [])
