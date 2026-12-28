"""Generate and insert a three-level graph using only checked Vela callbacks."""

import json
from pathlib import Path
import shutil
import subprocess
import tempfile

from build import compile_app


# These fixtures share one database with the schema migration tests on each driver.
SOURCE = r'''import orm
import ormfactory
import faker
import json

fn reject(result: Result) {
    if result.ok { fail("Unexpected successful factory operation") }
}

fn seedPeople(seed: u64, first: u64, count: u64) -> Result<ormfactory.Factory> {
    base = ormfactory.define("factory_writers", "{\"id\":\"{index}\",\"role\":\"author\"}")
    return ormfactory.sequenceWith(ormfactory.startingAt(base, first), count, fn[seed](index) {
        return faker.person(seed, index)
    })
}

fn chapter(db: string, book: string, index: u64) -> Result {
    chapters = ormfactory.define("factory_chapters", "{\"id\":\"{index}\",\"book_id\":0}")
    linked = ormfactory.forParent(chapters, "book_id", book)?
    return ormfactory.create(db, ormfactory.startingAt(linked, index), 1)
}

fn books(db: string, writer: string, index: u64) -> Result {
    books = ormfactory.define("factory_books", "{\"id\":\"{index}\",\"title\":\"Book {index}\"}")
    series = ormfactory.sequence(books, "[{\"volume\":1},{\"volume\":2}]")
    linked = ormfactory.forParent(series, "writer_id", writer)?
    return ormfactory.createEach(db, ormfactory.startingAt(linked, index * 2), 2, chapter)
}

fn previews() -> Result {
    print(faker.sample(0, 0))
    print(faker.number(987, 21, 0, 18446744073709551615)?)
    print(faker.number(0, 0, 4, 17)?)
    reversed = faker.number(1, 1, 7, 6)
    if faker.number(1, 1, 7, 7)? != 7 || reversed.ok { return failure("Invalid range") }
    print(json.quote(faker.pick(0, 0, " [ \"a\", \"b\", \"Café\" ] ")?))
    reject(faker.pick(0, 1, "[]"))
    reject(faker.pick(0, 1, "[\"x\",1]"))
    reject(faker.pick(0, 1, "[\"x\"] trailing"))
    reject(faker.pick(0, 1, "{}"))
    people = seedPeople(42, 3, 3)?
    print(ormfactory.batch(people, 3)?)
    print(ormfactory.batch(seedPeople(42, 4, 2)?, 2)?)
    print(ormfactory.make(seedPeople(43, 3, 1)?)?)
    earlier = ormfactory.state(people, "{\"name\":\"First\"}")
    final = ormfactory.state(earlier, "{\"name\":\"Override {index}\"}")
    print(ormfactory.batch(final, 3)?)
    print(ormfactory.make(people)?)
    print(ormfactory.make(ormfactory.forParent(people, "editor_id", "{\"id\":\"a'\\\"b\"}")?)?)
    invalid = "[{},{\"id\":null},{\"id\":false},{\"id\":{}},{\"id\":\"\"},{\"id\":\"{index}\"}]"
    for i in 0..6 {
        parent = ormfactory.forParent(people, "editor_id", json.at(invalid, i)?)
        if parent.ok { return failure("Accepted a bad parent ID") }
    }
    bad = ormfactory.sequenceWith(people, 1, fn[](i) { return success("{},{}") })
    if bad.ok { return failure("Accepted two states at one index") }
    stopped = ormfactory.sequenceWith(people, 3, fn[](i) {
        if i == 4 { return failure("Stop at four") }
        return success("{}")
    })
    if stopped.ok || stopped.error != "Stop at four" { return failure("Lost generator error") }
    zero = seedPeople(1, 1, 0)
    huge = seedPeople(1, 1, 1001)
    overflow = seedPeople(1, 9223372036854775807, 2)
    if zero.ok || huge.ok || overflow.ok { return failure("Invalid generated count") }
    return success("")
}

fn main() {
    previews()?
    db = orm.connection("")
    orm.schema(db, "CREATE TABLE factory_writers (id INTEGER PRIMARY KEY, name TEXT, role VARCHAR(32), email VARCHAR(100) UNIQUE)")?
    orm.schema(db, "CREATE TABLE factory_books (id INTEGER PRIMARY KEY, title TEXT, writer_id INTEGER NOT NULL, volume INTEGER, FOREIGN KEY(writer_id) REFERENCES factory_writers(id))")?
    orm.schema(db, "CREATE TABLE factory_chapters (id INTEGER PRIMARY KEY, book_id INTEGER NOT NULL, FOREIGN KEY(book_id) REFERENCES factory_books(id))")?
    authors = seedPeople(42, 3, 3)?
    writers = orm.table(db, "factory_writers")
    orm.observe(db, "factory_writers")?
    orm.observe(db, "factory_books")?
    orm.observe(db, "factory_chapters")?
    stop = 5
    failed = ormfactory.createEach(db, authors, 3, fn[stop](connection, parent, index) {
        books(connection, parent, index)?
        if index == stop { return failure("Stop graph") }
        return success("")
    })
    if failed.ok || failed.error != "Stop graph" { fail("Lost visitor failure") }
    if orm.count(writers)? != "0" || orm.events(db)? != "[]" { fail("Graph escaped rollback") }
    ignored = ormfactory.createEach(db, authors, 1, fn[](connection, parent, index) {
        books(connection, parent, index)?
        reject(orm.insert(connection, "factory_chapters", "{\"id\":6,\"book_id\":6}"))
        return success("")
    })
    reject(ignored)
    if orm.count(writers)? != "0" || orm.events(db)? != "[]" { fail("Failed insert left an open transaction") }
    orm.begin(db)?
    ormfactory.createEach(db, authors, 3, books)?
    orm.rollback(db)?
    if orm.count(writers)? != "0" || orm.events(db)? != "[]" { fail("Graph escaped outer savepoint") }
    print(ormfactory.createEach(db, authors, 3, books)?)
    chain = orm.nested(orm.children("factory_books", "writer_id"), orm.children("factory_chapters", "book_id"))
    print(orm.eager(writers, chain)?)
    print(orm.events(db)?)
}
'''


def verify_factories(test, env):
    with tempfile.TemporaryDirectory(dir=test.base) as tmp:
        app = Path(tmp)
        for module in ("orm.vel", "ormfactory.vel", "faker.vel"):
            shutil.copyfile(Path(__file__).parent / "starter" / module, app / module)
        (app / "main.vel").write_text(SOURCE)
        program = app / "factories"
        compile_app(app, program)
        result = subprocess.run([program], cwd=app, env=env, capture_output=True, timeout=30, text=True)
        test.assertEqual(result.returncode, 0, result.stderr)
    (sample, full, bounded, choice, people, suffix, other, overrides, original, linked,
     count, graph, events) = map(json.loads, result.stdout.splitlines())
    test.assertEqual(sample, 0xE220A8397B1DCDAF)
    test.assertEqual(full, mixed(987, 21))
    test.assertEqual((bounded, choice), (4 + sample % 14, ["a", "b", "Café"][sample % 3]))
    test.assertEqual(suffix, people[1:])
    test.assertEqual([p["email"] for p in people], [f"user-42-{i}@example.test" for i in range(3, 6)])
    test.assertNotEqual(other["email"], people[0]["email"])
    test.assertEqual(overrides, [dict(p, name=f"Override {p['id']}") for p in people])
    test.assertEqual(original, people[0])
    test.assertEqual(linked, dict(original, editor_id="a'\"b"))
    test.assertEqual(count, 3)
    for p in people:
        p["factory_books"] = [{"id": i, "writer_id": p["id"], "title": f"Book {i}", "volume": i % 2 + 1,
                       "factory_chapters": [{"id": i, "book_id": i}]}
                      for i in range(2 * p["id"], 2 * p["id"] + 2)]
    test.assertEqual(graph, people)
    test.assertEqual([(e["model"], e["affected"]) for e in events],
                     [("factory_writers", 3)] + [("factory_books", 2), ("factory_chapters", 1), ("factory_chapters", 1)] * 3)


def mixed(seed, index):
    mask = 2 ** 64 - 1
    n = (seed + (index + 1) * 0x9E3779B97F4A7C15) & mask
    n = (n ^ (n >> 30)) * 0xBF58476D1CE4E5B9 & mask
    n = (n ^ (n >> 27)) * 0x94D049BB133111EB & mask
    return n ^ (n >> 31)
