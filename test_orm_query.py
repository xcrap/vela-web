"""One query and relationship contract for all four isolated model drivers."""

import json
from pathlib import Path
import shutil
import subprocess
import tempfile

from build import compile_app


SOURCE = r'''import orm
import json

fn reject(value: Result) {
    if value.ok { fail("Unexpected successful operation") }
}

fn upserts(db: string) -> Result {
    orm.schema(db, "CREATE TABLE stock_rates (id INTEGER PRIMARY KEY, area INTEGER, code VARCHAR(30), price INTEGER, note VARCHAR(40), UNIQUE (area, code))")?
    orm.observe(db, "stock_rates")?
    rates = orm.table(db, "stock_rates")
    keys = "area, code"
    first = "[{\"id\":1,\"area\":7,\"code\":\"a'\",\"price\":8,\"note\":\"old\"}]"
    mixed = "[{\"id\":2,\"area\":7,\"code\":\"a'\",\"price\":9,\"note\":\"ignored\"},{\"id\":3,\"area\":8,\"code\":\"a'\",\"price\":1,\"note\":null}]"
    orm.upsert(db, "stock_rates", first, keys, "price")?
    before = orm.queryCount()
    if orm.upsert(db, "stock_rates", mixed, keys, "price")? != "2" { return failure("Missing upsert") }
    if orm.queryCount() - before != 1 { return failure("Expected one upsert statement") }
    row = orm.findOrFail(db, "stock_rates", "1")?
    if json.get(row, "price")? != "9" || json.getString(row, "note")? != "old" { return failure("Bad merge") }
    events = orm.events(db)?
    if json.getString(json.at(events, 1)?, "event")? != "upserted" { return failure("Lost upsert event") }
    // The second row collides on an unrelated primary key. Neither row may persist.
    corrupt = "[{\"id\":4,\"area\":1,\"code\":\"x\",\"price\":1},{\"id\":1,\"area\":2,\"code\":\"x\",\"price\":100}]"
    reject(orm.upsert(db, "stock_rates", corrupt, keys, "price"))
    if orm.count(rates)? != "2" || orm.value(rates, "price")? != "9" { return failure("Wrong conflict target") }
    reject(orm.upsert(db, "stock_rates", first, keys, "area"))
    reject(orm.upsert(db, "stock_rates", first, "area,area", "price"))
    reject(orm.upsert(db, "stock_rates", first, keys, "price = 0"))
    reject(orm.upsert(db, "stock_rates", first, "missing", "price"))
    reject(orm.upsert(db, "stock_rates", "[]", keys, "price"))
    reject(orm.upsert(db, "stock_rates", first + "[]", keys, "price"))
    reject(orm.upsert(db, "stock_rates", "[{\"id\":null,\"price\":3}]", "id", "price"))
    reject(orm.upsert(db, "stock_rates", "[{\"id\":1,\"price\":3},{\"id\":1,\"price\":4}]", "id", "price"))
    orm.begin(db)?
    orm.upsert(db, "stock_rates", first, keys, "price,note")?
    orm.rollback(db)?
    if orm.events(db)? != "[]" || orm.value(rates, "price")? != "9" { return failure("Upsert escaped rollback") }
    return success("")
}

fn lookups(db: string) -> Result {
    orm.schema(db, "CREATE TABLE aliases (id INTEGER PRIMARY KEY, code VARCHAR(80) UNIQUE, label VARCHAR(80) DEFAULT 'new')")?
    reject(orm.findOrFail(db, "aliases", "1"))
    key = "a' OR 1 = 1"
    inserted = orm.firstOrCreate(db, "aliases", "code", key, "{\"id\":1}")?
    if json.getString(inserted, "label")? != "new" { return failure("Lost default") }
    same = orm.firstOrCreate(db, "aliases", "code", key, "{\"id\":2}")?
    if json.get(same, "id")? != "1" { return failure("Unexpected duplicate") }
    changed = orm.updateOrCreate(db, "aliases", "code", key, "{\"label\":\"revised\"}")?
    if json.getString(changed, "label")? != "revised" { return failure("Update lost") }
    orm.begin(db)?
    reject(orm.updateOrCreate(db, "aliases", "code", key, "{\"code\":\"moved\"}"))
    reject(orm.updateOrCreate(db, "aliases", "code", key, "{\"id\":42}"))
    reject(orm.firstOrCreate(db, "aliases", "code", "fresh", "{\"id\":1}"))
    orm.updateOrCreate(db, "aliases", "code", "fresh", "{\"id\":2,\"label\":\"revised\"}")?
    reject(orm.updateOrCreate(db, "aliases", "label", "revised", "{\"label\":\"all\"}"))
    orm.rollback(db)?
    stored = orm.findOrFail(db, "aliases", "1")?
    if json.getString(stored, "code")? != key || orm.count(orm.table(db, "aliases"))? != "1" {
        return failure("Lookup rollback lost")
    }
    return success("")
}

fn main() {
    db = orm.connection("")
    upserts(db)?
    lookups(db)?
    orm.schema(db, "CREATE TABLE shelves (id INTEGER PRIMARY KEY)")?
    orm.schema(db, "CREATE TABLE cards (id INTEGER PRIMARY KEY, shelf_id INTEGER, points REAL, state VARCHAR(40), FOREIGN KEY(shelf_id) REFERENCES shelves(id))")?
    orm.schema(db, "CREATE TABLE stickers (id INTEGER PRIMARY KEY, card_id INTEGER, points REAL)")?
    orm.schema(db, "CREATE TABLE card_link (shelf_id INTEGER, card_id INTEGER)")?
    orm.insertMany(db, "shelves", "[{\"id\":1},{\"id\":2},{\"id\":3}]")?
    shelves = orm.table(db, "shelves")
    cards = orm.table(db, "cards")
    first = orm.first(shelves)?
    second = orm.find(db, "shelves", "2")?
    orm.observe(db, "cards")?
    orm.createRelated(db, "cards", "shelf_id", first, "[{\"id\":11,\"points\":2.5,\"state\":\"ready\"},{\"id\":12,\"points\":7.5,\"state\":\"draft\"}]")?
    orm.createRelated(db, "cards", "shelf_id", second, "{\"id\":13,\"state\":\"ready\"}")?
    reject(orm.createRelated(db, "cards", "shelf_id", first, "{\"id\":99,\"SHELF_ID\":3}"))
    reject(orm.createRelated(db, "cards", "shelf_id", "{\"id\":null}", "{\"id\":99}"))
    reject(orm.createRelated(db, "cards", "shelf_id", first, "[{\"id\":99},{\"id\":11}]"))
    if orm.count(cards)? != "3" { fail("Partial create") }
    item = orm.where(cards, "id", "13")
    reject(orm.dissociate(cards, "shelf_id"))
    reject(orm.associate(item, "shelf_id", "{\"id\":false}"))
    orm.begin(db)?
    orm.dissociate(item, "shelf_id")?
    if orm.value(item, "shelf_id")? != "null" { fail("Expected null foreign key") }
    orm.associate(item, "shelf_id", first)?
    if orm.value(item, "shelf_id")? != "1" { fail("Expected new parent") }
    orm.rollback(db)?
    print(orm.events(db)?)
    print(orm.pluck(cards, "shelf_id")?)
    print(orm.value(orm.where(cards, "id", "0"), "state")?)
    reject(orm.pluck(cards, "id, state"))
    children = orm.children("cards", "shelf_id")
    ready = orm.matching(children, "state", "ready")
    filtered = orm.whereHas(shelves, ready)
    before = orm.queryCount()
    print(orm.paginate(filtered, 1, 1)?)
    print(orm.queryCount() - before)
    before = orm.queryCount()
    print(orm.simplePaginate(filtered, 2, 1)?)
    print(orm.queryCount() - before)
    print(orm.simplePaginate(orm.orderBy(filtered, "id", true), 1, 1)?)
    print(orm.paginate(orm.where(shelves, "id", "99"), 1, 10)?)
    reject(orm.paginate(shelves, 0, 0))
    reject(orm.simplePaginate(shelves, 1, 1001))
    reject(orm.simplePaginate(shelves, 18446744073709551615, 2))
    print(orm.pluck(orm.whereCount(shelves, children, ">=", 2), "id")?)
    print(orm.pluck(orm.whereMissing(shelves, ready), "id")?)
    print(orm.pluck(orm.whereCount(shelves, children, "=", 0), "id")?)
    print(orm.count(orm.whereHas(shelves, orm.matching(children, "state", "x' OR 1 = 1 --")))?)
    reject(orm.all(orm.whereCount(shelves, children, ">= 1 OR", 2)))
    reject(orm.all(orm.whereHas(shelves, orm.counted(children))))
    reject(orm.all(orm.whereHas(shelves, orm.columns(children, "id"))))
    reject(orm.eager(shelves, orm.withSum(children, "x) FROM cards")))
    reject(orm.eager(shelves, orm.withMax(orm.withMin(children, "id"), "id")))
    before = orm.queryCount()
    rows = orm.eager(shelves, orm.withSum(children, "points"))?
    rows = orm.load(db, rows, orm.withAvg(children, "points"))?
    rows = orm.load(db, rows, orm.withMin(children, "points"))?
    rows = orm.load(db, rows, orm.withMax(children, "points"))?
    rows = orm.load(db, rows, orm.withExists(ready))?
    print(rows)
    print(orm.queryCount() - before)
    orm.insertMany(db, "stickers", "[{\"id\":1,\"card_id\":11,\"points\":3.5},{\"id\":2,\"card_id\":12,\"points\":5.5}]")?
    path = orm.through("stickers", "cards", "shelf_id", "card_id")
    print(orm.eager(orm.whereHas(shelves, path), orm.withSum(path, "points"))?)
    orm.insertMany(db, "card_link", "[{\"shelf_id\":3,\"card_id\":11},{\"shelf_id\":3,\"card_id\":12}]")?
    pivot = orm.manyToMany("cards", "card_link", "shelf_id", "card_id")
    print(orm.eager(orm.whereCount(shelves, pivot, "=", 2), orm.withMax(pivot, "points"))?)
    owner = orm.owner("shelves", "shelf_id")
    print(orm.value(orm.whereHas(cards, orm.matching(owner, "id", "2")), "id")?)
}
'''


def verify_queries(test, env):
    with tempfile.TemporaryDirectory(dir=test.base) as tmp:
        app = Path(tmp)
        shutil.copyfile(Path(__file__).parent / "starter/orm.vel", app / "orm.vel")
        (app / "main.vel").write_text(SOURCE)
        program = app / "queries"
        compile_app(app, program)
        result = subprocess.run([program], cwd=app, env=env, capture_output=True, timeout=30, text=True)
        test.assertEqual(result.returncode, 0, result.stderr + result.stdout)
    (events, keys, missing, first, cost, last, simple_cost, descending, empty, many, absent,
     none, literal, stats, reads, through, pivot, owner) = map(json.loads, result.stdout.splitlines())
    test.assertEqual([(e["event"], e["affected"]) for e in events], [("created", 2), ("created", 1)])
    test.assertEqual([e["id"] for e in events], [None, 13])
    test.assertEqual((keys, missing), ([1, 1, 2], None))
    test.assertEqual((cost, simple_cost), (2, 1))
    test.assertEqual(first, {"data": [{"id": 1}], "current_page": 1, "per_page": 1, "from": 1, "to": 1,
                             "prev_page": None, "next_page": 2, "has_more_pages": True, "total": 2, "last_page": 2})
    test.assertEqual(last, {"data": [{"id": 2}], "current_page": 2, "per_page": 1, "from": 2, "to": 2,
                           "prev_page": 1, "next_page": None, "has_more_pages": False})
    test.assertEqual((descending["data"], descending["next_page"]), ([{"id": 2}], 2))
    test.assertEqual([empty[k] for k in ("data", "from", "to", "total", "last_page")], [[], None, None, 0, 1])
    test.assertEqual((many, absent, none, literal), ([1], [3], [3], 0))
    test.assertEqual(reads, 6)
    test.assertEqual(stats, [
        {"id": 1, "cards_sum_points": 10, "cards_avg_points": 5, "cards_min_points": 2.5,
         "cards_max_points": 7.5, "cards_exists": True},
        *[{"id": i, "cards_sum_points": 0, "cards_avg_points": None, "cards_min_points": None,
           "cards_max_points": None, "cards_exists": i == 2} for i in [2, 3]],
    ])
    test.assertEqual(through, [{"id": 1, "stickers_sum_points": 9}])
    test.assertEqual(pivot, [{"id": 3, "cards_max_points": 7.5}])
    test.assertEqual(owner, 13)
