"""Checked model scopes, transaction callbacks and keyset batches on each driver."""

from pathlib import Path
import shutil
import subprocess
import tempfile

from build import compile_app

SOURCE = r'''import orm
import json

fn reject(result: Result) {
    if result.ok { fail("Unexpected successful operation") }
}

fn pending(db: string) -> orm.Query {
    return orm.where(orm.table(db, "work_items"), "state", "pending")
}

fn archive(db: string, rows: string) -> Result {
    first = json.get(json.at(rows, 0)?, "id")?
    if first == "1" {
        orm.insert(db, "work_items", "{\"id\":11,\"state\":\"pending\"}")?
    }
    i = 0
    row = json.at(rows, i)
    while row.ok {
        target = orm.where(pending(db), "id", json.get(row.value, "id")?)
        if orm.update(target, "{\"state\":\"done\"}")? != "1" { return failure("Repeated item") }
        i = i + 1
        row = json.at(rows, i)
    }
    return success("")
}

fn stopEarly(db: string, rows: string) -> Result {
    if json.get(json.at(rows, 0)?, "id")? == "4" { return failure("Cancel batch") }
    return archive(db, rows)
}

fn main() {
    db = orm.connection("")
    orm.schema(db, "CREATE TABLE work_items (id INTEGER PRIMARY KEY, state VARCHAR(16) NOT NULL)")?
    rows = "[{\"id\":1,\"state\":\"pending\"},{\"id\":2,\"state\":\"skip\"},{\"id\":3,\"state\":\"pending\"},{\"id\":4,\"state\":\"pending\"},{\"id\":8,\"state\":\"pending\"},{\"id\":10,\"state\":\"pending\"}]"
    inserted = orm.transaction(db, fn[rows](connection) {
        return orm.insertMany(connection, "work_items", rows)
    })?
    if inserted != "6" { fail("Transaction lost its return value") }
    items = pending(db)
    upper = "8"
    limited = orm.when(items, true, fn[upper](q) {
        return orm.whereBetween(q, "id", "3", upper)
    })
    unchanged = orm.when(items, false, fn[](q) {
        return orm.where(q, "id", "0")
    })
    if orm.count(limited)? != "3" || orm.count(unchanged)? != "5" { fail("Bad scope") }

    orm.begin(db)?
    orm.insert(db, "work_items", "{\"id\":12,\"state\":\"outer\"}")?
    failed = orm.transaction(db, fn[rows](connection) {
        orm.delete(orm.where(pending(connection), "id", "3"))?
        orm.insertMany(connection, "work_items", rows)?
        return success("unexpected")
    })
    reject(failed)
    if orm.count(items)? != "5" { fail("Lost nested rollback") }
    ignored = orm.transaction(db, fn[rows](connection) {
        reject(orm.insertMany(connection, "work_items", rows))
        return success("ignored")
    })
    reject(ignored)
    if orm.find(db, "work_items", "12")? == "null" { fail("Lost outer transaction") }
    orm.rollback(db)?

    reject(orm.chunkById(items, 0, archive))
    reject(orm.chunkById(items, 1001, archive))
    reject(orm.chunkById(orm.orderBy(items, "state", false), 2, archive))
    reject(orm.chunkById(orm.page(items, 1, 2), 2, archive))
    orm.schema(db, "CREATE TABLE work_codes (id VARCHAR(16) PRIMARY KEY)")?
    orm.insert(db, "work_codes", "{\"id\":\"004\"}")?
    reject(orm.chunkById(orm.table(db, "work_codes"), 2, archive))
    empty = orm.where(items, "id", "0")
    if orm.chunkById(empty, 2, stopEarly)? != "0" { fail("Called empty chunk") }

    stopped = orm.transaction(db, fn[](connection) {
        return orm.chunkById(pending(connection), 2, stopEarly)
    })
    if stopped.ok || stopped.error != "Cancel batch" { fail("Lost visitor failure") }
    if orm.count(items)? != "5" { fail("Chunk changes survived rollback") }
    if orm.chunkById(items, 2, archive)? != "3" { fail("Wrong batch count") }
    if orm.count(items)? != "1" { fail("Skipped or overran the original range") }
    if orm.exists(orm.where(items, "id", "11"))? != "true" { fail("Processed appended record") }
}
'''


def verify_callbacks(test, env):
    with tempfile.TemporaryDirectory(dir=test.base) as tmp:
        app = Path(tmp)
        shutil.copyfile(Path(__file__).parent / "starter/orm.vel", app / "orm.vel")
        (app / "main.vel").write_text(SOURCE)
        program = app / "batches"
        compile_app(app, program)
        result = subprocess.run([program], cwd=app, env=env, capture_output=True, timeout=30, text=True)
        test.assertEqual(result.returncode, 0, result.stderr)
