"""One query and mutation fixture shared by all four database integrations."""

import json
from pathlib import Path
import shutil
import subprocess
import tempfile

from build import compile_app


SOURCE = r'''import orm

fn reject(value: Result) {
    if value.ok { fail("Unexpected successful joined operation") }
}

fn seed(db: string) -> Result {
    orm.schema(db, "CREATE TABLE stock_cards (id INTEGER PRIMARY KEY, tenant INTEGER, sku VARCHAR(15), cost INTEGER, label VARCHAR(40))")?
    orm.schema(db, "CREATE TABLE price_events (id INTEGER PRIMARY KEY, tenant INTEGER, sku VARCHAR(15), price INTEGER, title VARCHAR(40), state VARCHAR(15))")?
    orm.insertMany(db, "stock_cards", arg(1))?
    return orm.insertMany(db, "price_events", arg(2))
}

fn pairs(cards: orm.Query, events: orm.Query, keys: orm.Join) -> Result {
    cheaper = orm.andOn(keys, orm.on("cost", "<", "price"))
    print(orm.joinOn(cards, events, cheaper, "id", "id as change_id")?)
    print(orm.leftJoinOn(cards, events, cheaper, "id", "id as change_id")?)
    print(orm.rightJoinOn(cards, events, cheaper, "id", "id as change_id")?)
    print(orm.fullJoinOn(cards, events, keys, "id", "id as change_id")?)
    page = orm.page(orm.orderBy(cards, "change_id", true), 1, 2)
    print(orm.fullJoinOn(page, events, orm.onNullSafe("sku", "sku"), "id", "id as change_id")?)
    print(orm.crossJoin(orm.page(cards, 2, 2), events, "id", "id as change_id")?)
    // Repeated projections retain multiplicity even for a full join.
    print(orm.fullJoinOn(cards, events, keys, "tenant", "tenant as owner")?)
    return success("")
}

fn presence(cards: orm.Query, events: orm.Query, keys: orm.Join) -> Result {
    print(orm.pluck(orm.whereExists(cards, events, keys), "id")?)
    print(orm.pluck(orm.whereNotExists(cards, events, keys), "id")?)
    print(orm.count(orm.whereExists(cards, events, orm.onNullSafe("sku", "sku")))?)
    alternate = orm.orOn(keys, orm.on("cost", "=", "price"))
    print(orm.count(orm.whereExists(cards, events, alternate))?)
    print(orm.pluck(orm.whereExists(cards, cards, orm.on("id", "<", "id")), "id")?)
    selected = orm.whereExists(events, cards, orm.on("sku", "=", "sku"))
    print(orm.pluck(orm.whereExists(cards, selected, keys), "id")?)
    print(orm.intersect(cards, events, "tenant, sku")?)
    print(orm.except(events, cards, "tenant, sku")?)
    print(orm.intersect(events, events, "tenant")?)
    print(orm.except(cards, events, "sku")?)
    return success("")
}

fn writes(db: string, cards: orm.Query, events: orm.Query, keys: orm.Join) -> Result {
    all = orm.table(db, "stock_cards")
    columns = "price AS cost, title AS label"
    orm.observe(db, "stock_cards")?
    orm.begin(db)?
    print(orm.updateFromSum(cards, events, keys, "cost", "+", "price")?)
    print(orm.pluck(all, "cost")?)
    print(orm.updateFromSum(cards, events, keys, "cost", "-", "price")?)
    print(orm.pluck(all, "cost")?)
    before = orm.queryCount()
    print(orm.updateFrom(cards, events, keys, columns)?)
    print(orm.queryCount() - before)
    print(orm.select(all, "cost, label")?)
    print(orm.updateFromLatest(cards, events, keys, columns)?)
    print(orm.select(all, "cost, label")?)
    print(orm.update(orm.whereNotExists(cards, events, keys), "{\"label\":\"absent\"}")?)
    print(orm.pluck(all, "label")?)
    orm.rollback(db)?
    print(orm.events(db)?)
    print(orm.pluck(all, "cost")?)
    only = orm.where(cards, "id", "1")
    print(orm.updateFrom(only, events, orm.andOn(keys, orm.on("cost", "<", "price")), columns)?)
    print(orm.updateFrom(only, orm.where(events, "state", "unseen"), keys, columns)?)
    print(orm.events(db)?)
    print(orm.pluck(all, "cost")?)
    return success("")
}

fn invalid(db: string, cards: orm.Query, events: orm.Query, keys: orm.Join) -> Result {
    bad = orm.on("id", "= 0 OR", "id")
    reject(orm.updateFrom(orm.table(db, "stock_cards"), events, keys, "sku"))
    reject(orm.updateFrom(cards, cards, keys, "sku"))
    reject(orm.updateFrom(orm.page(cards, 1, 2), events, keys, "sku"))
    reject(orm.updateFrom(cards, orm.orderBy(events, "id", true), keys, "sku"))
    reject(orm.updateFrom(cards, events, keys, "id"))
    reject(orm.updateFrom(cards, events, keys, "price AS Id"))
    reject(orm.updateFrom(cards, events, keys, "price AS cost, id AS COST"))
    reject(orm.updateFrom(cards, events, keys, "price AS cost + 1"))
    reject(orm.updateFrom(cards, events, bad, "price AS cost"))
    reject(orm.updateFromSum(cards, events, keys, "cost", "+1", "price"))
    reject(orm.updateFromSum(cards, events, keys, "id", "+", "price"))
    reject(orm.joinOn(cards, events, orm.orOn(keys, bad), "id", "sku"))
    reject(orm.fullJoinOn(cards, events, keys, "id", "ID"))
    reject(orm.leftJoinOn(cards, events, orm.on("id OR", "=", "id"), "id", "price"))
    reject(orm.rightJoinOn(cards, events, orm.on("id", "=", "id;"), "id", "price"))
    reject(orm.delete(orm.whereNotExists(cards, orm.table("other", "price_events"), keys)))
    reject(orm.delete(orm.whereNotExists(cards, orm.page(events, 1, 1), keys)))
    reject(orm.delete(orm.whereNotExists(cards, events, bad)))
    reject(orm.intersect(cards, events, "tenant, tenant"))
    reject(orm.except(cards, events, "tenant FROM price_events"))
    deep = keys
    for i in 0..17 { deep = orm.andOn(deep, keys) }
    reject(orm.delete(orm.whereExists(cards, events, deep)))
    // A missing target column must never resolve to the source column.
    reject(orm.updateFrom(orm.where(cards, "price", "7"), events, keys, "price AS cost"))
    reject(orm.updateFrom(cards, events, keys, "missing AS cost"))
    reject(orm.delete(orm.whereNotExists(cards, orm.where(events, "cost", "7"), keys)))
    print(orm.select(orm.table(db, "stock_cards"), "cost, label")?)
    return success("")
}

fn typed(db: string) -> Result {
    orm.schema(db, "CREATE TABLE profiles (id INTEGER PRIMARY KEY, prefs TEXT, created VARCHAR(24))")?
    orm.insertMany(db, "profiles", arg(3))?
    q = orm.table(db, "profiles")
    print(orm.pluck(orm.whereJson(q, "prefs", "config.seats", "3"), "id")?)
    print(orm.pluck(orm.whereJson(q, "prefs", "config.seats", "\"3\""), "id")?)
    print(orm.pluck(orm.whereJson(q, "prefs", "tags[0]", "\"pt\""), "id")?)
    print(orm.pluck(orm.whereJson(q, "prefs", "config.color", "null"), "id")?)
    print(orm.pluck(orm.whereJsonHasKey(q, "prefs", "config.color"), "id")?)
    print(orm.pluck(orm.whereJsonLength(q, "prefs", "tags", ">", 1), "id")?)
    print(orm.pluck(orm.whereJsonContains(q, "prefs", "tags", "\"pt\""), "id")?)
    print(orm.pluck(orm.whereJsonContains(q, "prefs", "tags", "true"), "id")?)
    print(orm.pluck(orm.whereDate(q, "created", ">=", "2024-02-29"), "id")?)
    print(orm.pluck(orm.whereTime(q, "created", "<", "12:00:00"), "id")?)
    print(orm.pluck(orm.whereDatePart(q, "created", "month", "=", 2), "id")?)
    print(orm.pluck(orm.whereDatePart(q, "created", "hour", ">", 12), "id")?)
    reject(orm.delete(orm.whereJsonHasKey(q, "prefs", "config..color")))
    reject(orm.delete(orm.whereJson(q, "prefs", "tags[*]", "3")))
    reject(orm.delete(orm.whereJsonContains(q, "prefs", "tags", "null, true")))
    reject(orm.delete(orm.whereJsonLength(q, "prefs", "tags", "OR", 0)))
    reject(orm.delete(orm.whereDate(q, "created", "=", "2023-02-29")))
    reject(orm.delete(orm.whereTime(q, "created", "=", "12:00:60")))
    reject(orm.delete(orm.whereDatePart(q, "created", "day", "=", 0)))
    reject(orm.delete(orm.whereDatePart(q, "created", "month)", "=", 2)))
    print(orm.count(q)?)
    return success("")
}

fn main() {
    db = orm.connection("")
    seed(db)?
    cards = orm.where(orm.table(db, "stock_cards"), "tenant", "7")
    events = orm.where(orm.table(db, "price_events"), "state", "live")
    keys = orm.andOn(orm.on("tenant", "=", "tenant"), orm.on("sku", "=", "sku"))
    pairs(cards, orm.where(events, "tenant", "7"), keys)?
    presence(cards, orm.where(events, "tenant", "7"), keys)?
    writes(db, cards, events, keys)?
    invalid(db, cards, events, keys)?
    print(orm.distinct(events, "tenant")?)
    typed(db)?
}
'''


def verify_joins(test, env):
    cards = [
        dict(id=i, tenant=t, sku=k, cost=c, label="old")
        for i, t, k, c in [(1, 7, "A", 5), (2, 7, "B", 3), (3, 7, None, 4), (4, 8, "A", 9)]
    ]
    events = [
        dict(id=i, tenant=t, sku=k, price=p, title=f"v{i}", state="closed" if i == 16 else "live")
        for i, t, k, p in [(10, 7, "A", 4), (11, 7, "A", 7), (12, 7, "B", 2),
                           (13, 7, "C", 11), (14, 7, None, 4), (15, 8, "A", 999), (16, 7, "A", 0)]
    ]
    profiles = [
        dict(id=1, prefs=json.dumps(dict(config=dict(seats=3, color=None), tags=["pt", True])),
             created="2024-02-29 11:00:00"),
        dict(id=2, prefs=json.dumps(dict(config=dict(seats="3", color="blue"), tags=["en", "pt", 1])),
             created="2023-02-28 15:10:00"),
        dict(id=3, prefs=json.dumps(dict(tags="pt")), created="2024-03-01 12:00:00"),
        dict(id=4, prefs=None, created=None),
    ]
    with tempfile.TemporaryDirectory(dir=test.base) as tmp:
        app = Path(tmp)
        shutil.copyfile(Path(__file__).parent / "starter/orm.vel", app / "orm.vel")
        (app / "main.vel").write_text(SOURCE)
        program = app / "joins"
        compile_app(app, program)
        result = subprocess.run([program, json.dumps(cards), json.dumps(events), json.dumps(profiles)], cwd=app,
                                env=env, capture_output=True, timeout=30, text=True)
        test.assertEqual(result.returncode, 0, result.stderr + result.stdout)
    rows = iter(json.loads(line) for line in result.stdout.splitlines())
    for expected in [
        [(1, 11)],
        [(1, 11), (2, None), (3, None)],
        [(1, 11), (None, 10), (None, 12), (None, 13), (None, 14)],
        [(1, 10), (1, 11), (2, 12), (3, None), (None, 13), (None, 14)],
        [(3, 14), (None, 13)],
        [(1, 12), (1, 13)],
    ]:
        test.assertEqual([(r["id"], r["change_id"]) for r in next(rows)], expected)
    test.assertEqual([(r["tenant"], r["owner"]) for r in next(rows)],
                     [(7, 7)] * 3 + [(7, None), (None, 7), (None, 7)])
    test.assertEqual([next(rows) for _ in range(6)], [[1, 2], [3], 3, 3, [1, 2], [1, 2]])
    test.assertCountEqual(next(rows), [{"tenant": 7, "sku": k} for k in ("A", "B", None)])
    test.assertEqual(next(rows), [{"tenant": 7, "sku": "C"}])
    test.assertEqual(next(rows), [{"tenant": 7}])
    test.assertEqual(next(rows), [])
    test.assertEqual([next(rows) for _ in range(4)], [2, [16, 5, 4, 9], 2, [5, 3, 4, 9]])
    test.assertEqual(next(rows), 2)
    test.assertEqual(next(rows), 1)
    for first in [(4, "v10"), (7, "v11")]:
        if first[0] == 7:
            test.assertEqual(next(rows), 2)
        test.assertEqual([(r["cost"], r["label"]) for r in next(rows)],
                         [first, (2, "v12"), (4, "old"), (9, "old")])
    test.assertEqual(next(rows), 1)
    test.assertEqual(next(rows), ["v11", "v12", "absent", "old"])
    test.assertEqual(next(rows), [])
    test.assertEqual(next(rows), [5, 3, 4, 9])
    test.assertEqual([next(rows), next(rows)], [1, 0])
    test.assertEqual(next(rows), [{"model": "stock_cards", "event": "updated", "operation": "updateFrom",
                                   "affected": 1, "id": "1"}])
    test.assertEqual(next(rows), [7, 3, 4, 9])
    test.assertEqual([(r["cost"], r["label"]) for r in next(rows)],
                     [(7, "v11"), (3, "old"), (4, "old"), (9, "old")])
    test.assertEqual(next(rows), [{"tenant": 7}, {"tenant": 8}])
    test.assertEqual([next(rows) for _ in range(13)],
                     [[1], [2], [1], [1], [1, 2], [1, 2], [1, 2], [1], [1, 3], [1], [1, 2], [2], 4])
    test.assertEqual(list(rows), [])
