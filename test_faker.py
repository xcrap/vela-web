"""Seeded fixture generators and factory foreign keys in a compiled synthetic Vela program."""

import calendar
from contextlib import closing
from datetime import datetime, timedelta, timezone
import ipaddress
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unicodedata
import unittest
from uuid import UUID, RFC_4122

from build import compile_app
from test_orm_factory import mixed

HERE = Path(__file__).resolve().parent
SCRATCH = HERE.parents[1] / ".build"
MODULES = ("faker", "fakerText", "fakerFormats", "fakerTime", "fakerPlaces", "orm", "ormfactory")
MASK = 2 ** 64 - 1
LATEST = 253402300799
GIVEN = ["Ana", "João", "Sofia", "Luís", "Diana", "Miguel", "Inês", "Rui"]
FAMILY = ["Silva", "Santos", "Matos", "Sousa", "Costa", "Reis", "Lima", "Paz"]
AREAS = ["202", "303", "312", "415", "512", "617", "702", "808"]
PALETTE = ["red", "green", "blue", "amber", "Café"]
WEIGHTS = {"active": 6, "invited": 3, "banned": 1, "never": 0}
SYMBOLS = "0123456789abcdefghijklmnopqrstuvwxyz"
PATTERN = "Olá ??-####-**"
SWEEP = 633505751
EDGES = [0, 86399, 86400, 68169600, 951782399, 951782400, 4107542399, 4107542400, LATEST]
SEED = 2026

PROGRAM = r'''import faker
import fakerText
import fakerFormats
import fakerTime
import fakerPlaces
import ormfactory
import orm
import json

fn unsigned(value: string) -> u64 {
    result = 0
    for c in value {
        if c < '0' || c > '9' { fail("Expected an unsigned argument") }
        result = result * 10 + c - '0'
    }
    return result
}

fn flag(value: bool) -> string {
    if value { return "true" }
    return "false"
}

fn palette() -> string { return "[\"red\",\"green\",\"blue\",\"amber\",\"Café\"]" }
fn weights() -> string { return "{\"active\":6,\"invited\":3,\"banned\":1,\"never\":0}" }

fn row(seed: u64, index: u64) -> Result {
    out = "{\"seed\":" + text(seed) + ",\"index\":" + text(index)
    out = out + ",\"sample\":" + text(faker.sample(seed, index)) + ",\"draw\":" + text(faker.draw(seed, index, 5))
    out = out + ",\"number\":" + text(faker.number(seed, index, 10, 99)?)
    out = out + ",\"name\":" + json.quote(faker.name(seed, index)?)
    out = out + ",\"first\":" + json.quote(faker.firstName(seed, index)?)
    out = out + ",\"last\":" + json.quote(faker.lastName(seed, index)?)
    out = out + ",\"username\":" + json.quote(faker.username(seed, index)?)
    out = out + ",\"namedEmail\":" + json.quote(faker.namedEmail(seed, index)?)
    out = out + ",\"email\":" + json.quote(faker.email(seed, index))
    out = out + ",\"profile\":" + faker.profile(seed, index)? + ",\"person\":" + faker.person(seed, index)?
    out = out + ",\"chance\":" + flag(faker.chance(seed, index, 30)?)
    out = out + ",\"weighted\":" + json.quote(faker.weighted(seed, index, weights())?)
    out = out + ",\"choose\":" + faker.choose(seed, index, palette(), 3)?
    out = out + ",\"word\":" + json.quote(fakerText.word(seed, index)?)
    out = out + ",\"words\":" + json.quote(fakerText.words(seed, index, 5)?)
    out = out + ",\"sentence\":" + json.quote(fakerText.sentence(seed, index, 7)?)
    out = out + ",\"paragraph\":" + json.quote(fakerText.paragraph(seed, index, 3)?)
    out = out + ",\"title\":" + json.quote(fakerText.title(seed, index, 4)?)
    out = out + ",\"slug\":" + json.quote(fakerText.slug(seed, index)?)
    out = out + ",\"uuid\":" + json.quote(fakerFormats.uuid(seed, index)?)
    out = out + ",\"hex\":" + json.quote(fakerFormats.hex(seed, index, 37)?)
    out = out + ",\"color\":" + json.quote(fakerFormats.color(seed, index)?)
    out = out + ",\"ipv4\":" + json.quote(fakerFormats.ipv4(seed, index))
    out = out + ",\"ipv6\":" + json.quote(fakerFormats.ipv6(seed, index)?)
    out = out + ",\"domain\":" + json.quote(fakerFormats.domain(seed, index)?)
    out = out + ",\"url\":" + json.quote(fakerFormats.url(seed, index)?)
    out = out + ",\"phone\":" + json.quote(fakerFormats.phone(seed, index)?)
    out = out + ",\"amount\":" + json.quote(fakerFormats.amount(seed, index, 100, 99999, 2)?)
    out = out + ",\"serial\":" + json.quote(fakerFormats.serial("INV-", index, 6)?)
    out = out + ",\"code\":" + json.quote(fakerFormats.code(seed, index, "ORD-", 5)?)
    out = out + ",\"pattern\":" + json.quote(fakerFormats.pattern(seed, index, "Olá ??-####-**")?)
    out = out + ",\"instant\":" + text(fakerTime.instant(seed, index, 0, fakerTime.latest())?)
    out = out + ",\"dateTime\":" + json.quote(fakerTime.dateTime(seed, index, 0, fakerTime.latest())?)
    out = out + ",\"date\":" + json.quote(fakerTime.date(seed, index, 1700000000, 1710000000)?)
    out = out + ",\"between\":" + json.quote(fakerTime.between(seed, index, "2024-02-28", "2024-03-01T12:00:00Z")?)
    out = out + ",\"timeOfDay\":" + json.quote(fakerTime.timeOfDay(seed, index, 32400, 61200)?)
    out = out + ",\"after\":" + text(fakerTime.after(seed, index, 1700000000, 86400)?)
    out = out + ",\"address\":" + fakerPlaces.address(seed, index)?
    out = out + ",\"street\":" + json.quote(fakerPlaces.street(seed, index)?)
    out = out + ",\"city\":" + json.quote(fakerPlaces.city(seed, index)?)
    out = out + ",\"region\":" + json.quote(fakerPlaces.region(seed, index)?)
    out = out + ",\"postcode\":" + json.quote(fakerPlaces.postcode(seed, index))
    out = out + ",\"country\":" + json.quote(fakerPlaces.country(seed, index)?)
    out = out + ",\"company\":" + json.quote(fakerPlaces.company(seed, index)?)
    out = out + ",\"department\":" + json.quote(fakerPlaces.department(seed, index)?)
    out = out + ",\"jobTitle\":" + json.quote(fakerPlaces.jobTitle(seed, index)?)
    return success(out + "}")
}

fn uniqueList(seed: u64, count: u64, low: u64, high: u64) -> Result {
    out = "["
    for i in 0..count {
        if i != 0 { out = out + "," }
        out = out + text(faker.unique(seed, i, low, high)?)
    }
    return success(out + "]")
}

fn uniqueChecks() -> Result {
    print(uniqueList(9, 10, 100, 109)?)
    print(uniqueList(9, 1000, 0, 999)?)
    print(uniqueList(9, 1000, 5, 1000000)?)
    print(uniqueList(3, 5, 0, 18446744073709551615)?)
    print(uniqueList(5, 5, 9223372036854775800, 18446744073709551614)?)
    print(uniqueList(5, 1, 7, 7)?)
    codes = "["
    for i in 0..1000 {
        if i != 0 { codes = codes + "," }
        codes = codes + json.quote(fakerFormats.code(11, i, "", 3)?)
    }
    print(codes + "]")
    return success("")
}

fn choiceChecks() -> Result {
    hits = 0
    for i in 0..1000 {
        if faker.chance(1, i, 30)? { hits = hits + 1 }
        never = faker.chance(1, i, 0)?
        always = faker.chance(1, i, 100)?
        if never || !always { return failure("Chance bounds") }
    }
    print(text(hits))
    picks = "["
    for i in 0..1000 {
        if i != 0 { picks = picks + "," }
        picks = picks + json.quote(faker.weighted(4, i, weights())?)
    }
    print(picks + "]")
    orders = "["
    for i in 0..20 {
        if i != 0 { orders = orders + "," }
        orders = orders + faker.choose(2, i, palette(), 5)?
    }
    print(orders + "]")
    return success("")
}

fn timeChecks() -> Result {
    inputs = "[\"1970-01-01\",\"1972-02-29\",\"2000-02-29\",\"2024-02-29T15:40:09Z\",\"2100-03-01\",\"9999-12-31T23:59:59Z\",\"2038-01-19T03:14:08Z\"]"
    parsed = "["
    for i in 0..7 {
        if i != 0 { parsed = parsed + "," }
        parsed = parsed + text(fakerTime.utc(json.at(inputs, i)?)?)
    }
    print(parsed + "]")
    edges = "[\"0\",\"86399\",\"86400\",\"68169600\",\"951782399\",\"951782400\",\"4107542399\",\"4107542400\",\"253402300799\"]"
    stamps = "["
    for i in 0..409 {
        instant = i * 633505751
        if i >= 400 { instant = unsigned(json.at(edges, i - 400)?) }
        formatted = fakerTime.iso(instant)?
        if fakerTime.utc(formatted)? != instant { return failure("Round trip failed for " + formatted) }
        if fakerTime.day(instant)? + "T" != slice(formatted, 0, 11)? { return failure("Day mismatch") }
        if i != 0 { stamps = stamps + "," }
        stamps = stamps + json.quote(formatted)
    }
    print(stamps + "]")
    if fakerTime.after(1, 1, fakerTime.latest(), 0)? != fakerTime.latest() { return failure("Latest instant") }
    return success("")
}

fn expect(outcome: Result, message: string) {
    if outcome.ok { fail("Unexpected success, expected: " + message) }
    if !contains(outcome.error, message) { fail("Expected '" + message + "' but got: " + outcome.error) }
}

fn expectNumber(outcome: Result<u64>, message: string) {
    if outcome.ok { fail("Unexpected success, expected: " + message) }
    if !contains(outcome.error, message) { fail("Expected '" + message + "' but got: " + outcome.error) }
}

fn expectFlag(outcome: Result<bool>, message: string) {
    if outcome.ok { fail("Unexpected success, expected: " + message) }
    if !contains(outcome.error, message) { fail("Expected '" + message + "' but got: " + outcome.error) }
}

fn expectFactory(outcome: Result<ormfactory.Factory>, message: string) {
    if outcome.ok { fail("Unexpected factory, expected: " + message) }
    if !contains(outcome.error, message) { fail("Expected '" + message + "' but got: " + outcome.error) }
}

fn errorChecks() -> Result {
    expectNumber(faker.number(1, 1, 7, 6), "ordered number range")
    expectNumber(faker.unique(1, 0, 5, 4), "ordered number range")
    expectNumber(faker.unique(1, 10, 100, 109), "exhausted")
    expectNumber(faker.unique(1, 1, 7, 7), "exhausted")
    expectFlag(faker.chance(1, 1, 101), "percentage")
    expect(faker.weighted(1, 1, "{}"), "positive total weight")
    expect(faker.weighted(1, 1, "{\"a\":0,\"b\":0}"), "positive total weight")
    expect(faker.weighted(1, 1, "{\"a\":-1}"), "integer weights")
    expect(faker.weighted(1, 1, "{\"a\":1.5}"), "integer weights")
    expect(faker.weighted(1, 1, "{\"a\":1e3}"), "integer weights")
    expect(faker.weighted(1, 1, "{\"a\":\"2\"}"), "integer weights")
    expect(faker.weighted(1, 1, "{\"a\":1000001}"), "integer weights")
    expect(faker.weighted(1, 1, "[1]"), "object of integer weights")
    malformed = faker.weighted(1, 1, "{\"a\":1")
    if malformed.ok { fail("Accepted malformed weights") }
    expect(faker.choose(1, 1, palette(), 0), "distinct choices")
    expect(faker.choose(1, 1, palette(), 6), "distinct choices")
    expect(faker.choose(1, 1, "[]", 1), "at least one choice")
    expect(faker.choose(1, 1, "[\"a\",2]", 1), "text choice")
    expect(fakerText.words(1, 1, 0), "1 to 64 words")
    expect(fakerText.words(1, 1, 65), "1 to 64 words")
    expect(fakerText.sentence(1, 1, 65), "1 to 64 words")
    expect(fakerText.paragraph(1, 1, 0), "1 to 16 sentences")
    expect(fakerText.paragraph(1, 1, 17), "1 to 16 sentences")
    expect(fakerText.title(1, 1, 17), "1 to 16 title words")
    expect(fakerFormats.hex(1, 1, 0), "hexadecimal")
    expect(fakerFormats.hex(1, 1, 4097), "hexadecimal")
    expect(fakerFormats.amount(1, 1, 0, 9, 10), "decimal places")
    expect(fakerFormats.amount(1, 1, 9, 0, 2), "ordered number range")
    expect(fakerFormats.serial("A", 1, 21), "width")
    prefix = ""
    for i in 0..65 { prefix = prefix + "x" }
    expect(fakerFormats.serial(prefix, 1, 2), "prefix")
    expect(fakerFormats.code(1, 1, prefix, 2), "prefix")
    expect(fakerFormats.code(1, 1, "", 0), "width from 1 to 18")
    expect(fakerFormats.code(1, 1, "", 19), "width from 1 to 18")
    expect(fakerFormats.code(1, 1000, "", 3), "exhausted")
    marks = ""
    for i in 0..1025 { marks = marks + "#" }
    expect(fakerFormats.pattern(1, 1, marks), "Pattern exceeds 1 KiB")
    invalid = "[\"\",\"2024-2-29\",\"2023-02-29\",\"2024-13-01\",\"2024-00-10\",\"2024-04-31\",\"1969-12-31\"," +
        "\"2024-02-29T24:00:00Z\",\"2024-02-29T23:60:00Z\",\"2024-02-29T23:59:60Z\",\"2024-02-29T15:40:00+01:00\"," +
        "\"2024-02-29 15:40:00Z\",\"2024/02/29\",\"10000-01-01\",\"2024-02-29T15:40:00z\",\"+024-02-29\"]"
    for i in 0..16 { expectNumber(fakerTime.utc(json.at(invalid, i)?), "Expected YYYY-MM-DD") }
    expect(fakerTime.iso(253402300800), "outside")
    expect(fakerTime.day(253402300800), "outside")
    expectNumber(fakerTime.instant(1, 1, 5, 4), "ordered Unix seconds")
    expectNumber(fakerTime.instant(1, 1, 0, 253402300800), "ordered Unix seconds")
    expect(fakerTime.date(1, 1, 0, 253402300800), "ordered Unix seconds")
    expect(fakerTime.timeOfDay(1, 1, 0, 86400), "within one day")
    expect(fakerTime.timeOfDay(1, 1, 5, 4), "within one day")
    expectNumber(fakerTime.after(1, 1, 253402300799, 1), "no later than 9999")
    expectNumber(fakerTime.after(1, 1, 253402300800, 0), "no later than 9999")
    expect(fakerTime.between(1, 1, "2024-03-01", "2024-02-01"), "ordered Unix seconds")
    expect(fakerTime.between(1, 1, "2024-02-30", "2024-03-01"), "Expected YYYY-MM-DD")
    base = ormfactory.define("faker_posts", "{\"id\":\"{index}\"}")
    expectFactory(ormfactory.forParents(base, "writer_id", "[]", 3), "at least one parent")
    expectFactory(ormfactory.forParents(base, "writer_id", "{}", 3), "array of parents")
    expectFactory(ormfactory.forParents(base, "writer_id", "[null]", 3), "integer or text parent ID")
    expectFactory(ormfactory.forParents(base, "writer_id", "[true]", 3), "integer or text parent ID")
    expectFactory(ormfactory.forParents(base, "writer_id", "[1.5]", 3), "integer or text parent ID")
    expectFactory(ormfactory.forParents(base, "writer_id", "[[1]]", 3), "integer or text parent ID")
    expectFactory(ormfactory.forParents(base, "writer_id", "[1,\"\"]", 3), "nonempty parent ID")
    expectFactory(ormfactory.forParents(base, "writer_id", "[\"a{index}\"]", 3), "Unexpected template")
    missing = ormfactory.forParents(base, "writer_id", "[{\"name\":\"no id\"}]", 3)
    padded = ormfactory.forParents(base, "writer_id", "[{\"id\":01}]", 3)
    if missing.ok || padded.ok { fail("Accepted a parent without a valid ID") }
    expectFactory(ormfactory.forParents(base, "writer_id", "[1]", 0), "1 to 1000 states")
    expectFactory(ormfactory.forParents(base, "writer_id", "[1]", 1001), "1 to 1000 states")
    expectFactory(ormfactory.forParents(ormfactory.startingAt(base, 9223372036854775807), "writer_id", "[1]", 2),
        "signed integer indexes")
    expectFactory(ormfactory.forParents(ormfactory.sequence(base, "[1]"), "writer_id", "[1]", 2), "Invalid factory sequence")
    expectFactory(ormfactory.forParents(ormfactory.sequence(base, "[]"), "writer_id", "[1]", 2), "Invalid factory sequence")
    outside = ormfactory.forParentsWith(base, "writer_id", "[1,2]", 3, fn[](index, total) {
        return success(total)
    })
    expectFactory(outside, "out of range")
    stopped = ormfactory.forParentsWith(base, "writer_id", "[1,2]", 3, fn[](index, total) {
        if index == 2 { return failure("Stop at two") }
        return success(0)
    })
    expectFactory(stopped, "Stop at two")
    wide = ormfactory.sequence(base, "[{\"body\":\"" + prefix + prefix + "\"}]")
    expectFactory(ormfactory.forParents(wide, "writer_id", "[1]", 1000), "exceeds 64 KiB")
    huge = "1"
    for i in 0..20 { huge = huge + "," + huge }
    expectFactory(ormfactory.forParents(base, "writer_id", "[" + huge + "]", 3), "1 MiB")
    return success("")
}

fn comments(db: string, seed: u64, first: u64, count: u64) -> Result<ormfactory.Factory> {
    base = ormfactory.startingAt(ormfactory.define("faker_comments", "{\"id\":\"{index}\"}"), first)
    texts = ormfactory.sequenceWith(base, count, fn[seed](index) {
        return success("{\"body\":" + json.quote(fakerText.sentence(seed, index, 8)?) +
            ",\"created\":" + json.quote(fakerTime.between(seed, index, "2025-01-01", "2025-06-30T23:59:59Z")?) + "}")
    })?
    posts = orm.all(orm.orderBy(orm.table(db, "faker_posts"), "id", false))?
    tags = orm.pluck(orm.orderBy(orm.table(db, "faker_tags"), "code", false), "code")?
    linked = ormfactory.forParentsWith(texts, "post_id", posts, count, fn[seed](index, total) {
        return faker.number(seed, index, 0, total - 1)
    })?
    return ormfactory.forParentsWith(linked, "tag_code", tags, count, fn[seed](index, total) {
        return faker.number(seed + 1, index, 0, total - 1)
    })
}

fn databaseChecks() -> Result {
    seed = 2026
    db = orm.connection("")
    orm.schema(db, "CREATE TABLE faker_writers (id INTEGER PRIMARY KEY, first_name TEXT NOT NULL, last_name TEXT NOT NULL, username VARCHAR(64) NOT NULL UNIQUE, email VARCHAR(100) NOT NULL UNIQUE)")?
    orm.schema(db, "CREATE TABLE faker_tags (id INTEGER PRIMARY KEY, code VARCHAR(32) NOT NULL UNIQUE, label TEXT NOT NULL)")?
    orm.schema(db, "CREATE TABLE faker_posts (id INTEGER PRIMARY KEY, writer_id INTEGER NOT NULL, uuid CHAR(36) NOT NULL UNIQUE, slug VARCHAR(100) NOT NULL UNIQUE, title TEXT NOT NULL, status VARCHAR(16) NOT NULL, published VARCHAR(20) NOT NULL, FOREIGN KEY(writer_id) REFERENCES faker_writers(id))")?
    orm.schema(db, "CREATE TABLE faker_comments (id INTEGER PRIMARY KEY, post_id INTEGER NOT NULL, tag_code VARCHAR(32) NOT NULL, body TEXT NOT NULL, created VARCHAR(20) NOT NULL, FOREIGN KEY(post_id) REFERENCES faker_posts(id), FOREIGN KEY(tag_code) REFERENCES faker_tags(code))")?
    writers = ormfactory.sequenceWith(ormfactory.define("faker_writers", "{\"id\":\"{index}\"}"), 4, fn[seed](index) {
        return faker.profile(seed, index)
    })?
    print(ormfactory.create(db, writers, 4)?)
    print(ormfactory.create(db, ormfactory.define("faker_tags", "{\"code\":\"tag-{index}\",\"label\":\"Tag {index}\"}"), 3)?)
    posts = ormfactory.sequenceWith(ormfactory.define("faker_posts", "{\"id\":\"{index}\"}"), 12, fn[seed](index) {
        return success("{\"uuid\":" + json.quote(fakerFormats.uuid(seed, index)?) +
            ",\"slug\":" + json.quote(fakerText.slug(seed, index)?) +
            ",\"title\":" + json.quote(fakerText.title(seed, index, 3)?) +
            ",\"status\":" + json.quote(faker.weighted(seed, index, "{\"published\":3,\"draft\":1}")?) +
            ",\"published\":" + json.quote(fakerTime.between(seed, index, "2024-01-01", "2024-12-31T23:59:59Z")?) + "}")
    })?
    ids = orm.pluck(orm.orderBy(orm.table(db, "faker_writers"), "id", false), "id")?
    print(ormfactory.create(db, ormfactory.forParents(posts, "writer_id", ids, 12)?, 12)?)
    print(ormfactory.batch(comments(db, seed, 1, 96)?, 96)?)
    print(ormfactory.batch(comments(db, seed, 49, 48)?, 48)?)
    print(ormfactory.create(db, comments(db, seed, 1, 96)?, 96)?)
    cycle = ormfactory.sequence(ormfactory.define("faker_posts", "{\"id\":\"{index}\",\"writer_id\":0}"),
        "[{\"status\":\"a\",\"writer_id\":9},{\"status\":\"b\"}]")
    print(ormfactory.batch(ormfactory.forParents(cycle, "writer_id", "[3,\"x\",5]", 7)?, 8)?)
    return success("")
}

fn main() {
    op = arg(1)
    if op == "values" {
        seed = unsigned(arg(2))
        first = unsigned(arg(3))
        last = unsigned(arg(4))
        for index in first..last { print(row(seed, index)?) }
    }
    if op == "unique" { uniqueChecks()? }
    if op == "choices" { choiceChecks()? }
    if op == "time" { timeChecks()? }
    if op == "errors" { errorChecks()? }
    if op == "database" { databaseChecks()? }
}
'''


def draw(seed, index, part):
    return mixed(mixed(seed, index), part)


def permute(seed, value, size, bits):
    x = value
    for step in range(3):
        x = (x * ((mixed(seed, 256 + step) * 2 + 1) & MASK) + mixed(seed, 512 + step)) & MASK
        if size:
            x %= size
        x ^= x >> (bits // 2 + 1)
    return x


def unique(seed, index, low, high):
    span = (high - low + 1) & MASK
    if span == 0:
        return mixed(seed, index)
    size, bits = 2, 1
    while size != 0 and size < span:
        size, bits = (size * 2) & MASK, bits + 1
    value = permute(seed, index, size, bits)
    while value >= span:
        value = permute(seed, value, size, bits)
    return low + value


def handle(name):
    return unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode().lower()


def weighted(seed, index, weights):
    target = draw(seed, index, 2) % sum(weights.values())
    for key, weight in weights.items():
        if target < weight:
            return key
        target -= weight


def iso(seconds):
    moment = datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(seconds=seconds)
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def ranged(seed, index, part, first, last):
    return first + mixed(draw(seed, index, part), 0) % (last - first + 1)


class Generators:
    """Reference implementations of the documented derivations."""

    def __init__(self):
        source = (HERE / "starter/fakerText.vel").read_text()
        self.vocabulary = re.findall(r'\\"([a-z]+)\\"', source)

    def words(self, seed, index, count):
        row = draw(seed, index, 11)
        return " ".join(self.vocabulary[mixed(row, j) % 64] for j in range(count))

    def sentence(self, seed, index, count):
        text = self.words(draw(seed, index, 12), 0, count)
        return text[0].upper() + text[1:] + "."

    def paragraph(self, seed, index, count):
        row = draw(seed, index, 13)
        return " ".join(self.sentence(row, k, 6 + mixed(row, k) % 7) for k in range(count))

    def title(self, seed, index, count):
        row = draw(seed, index, 14)
        return " ".join(self.vocabulary[mixed(row, j) % 64].capitalize() for j in range(count))

    def slug(self, seed, index):
        row = draw(seed, index, 15)
        return f"{self.vocabulary[mixed(row, 0) % 64]}-{self.vocabulary[mixed(row, 1) % 64]}-{index}"

    def profile(self, seed, index):
        first, last = GIVEN[mixed(seed, index) % 8], FAMILY[mixed(seed + 1, index) % 8]
        username = f"{handle(first)}.{handle(last)}{index}"
        return {"first_name": first, "last_name": last, "username": username, "email": username + "@example.test"}

    @staticmethod
    def uuid(seed, index):
        high, low = mixed(seed, index), draw(seed, index, 20)
        h = lambda value, width: f"{value % 16 ** width:0{width}x}"
        return (f"{h(high >> 32, 8)}-{h(high >> 16, 4)}-4{h(high >> 4, 3)}-"
                f"{h(8 + low % 4, 1)}{h(high, 1)}{h(low >> 2, 2)}-{h(low >> 10, 12)}")

    @staticmethod
    def pattern(seed, index, template):
        row, output = draw(seed, index, 29), bytearray()
        for i, c in enumerate(template.encode()):
            value = mixed(row, i)
            if c == ord("#"):
                output += SYMBOLS[value % 10].encode()
            elif c == ord("?"):
                output += SYMBOLS[10 + value % 26].encode()
            elif c == ord("*"):
                output += SYMBOLS[value % 36].encode()
            else:
                output.append(c)
        return output.decode()


class Faker(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        SCRATCH.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(prefix="faker-", dir=SCRATCH)
        cls.addClassCleanup(tmp.cleanup)
        cls.root = Path(tmp.name)
        for module in MODULES:
            shutil.copyfile(HERE / "starter" / f"{module}.vel", cls.root / f"{module}.vel")
        (cls.root / "main.vel").write_text(PROGRAM, encoding="utf-8")
        cls.program = cls.root / "fixtures"
        compile_app(cls.root, cls.program)
        cls.env = {"PATH": os.environ["PATH"], "HOME": str(cls.root), "TMPDIR": str(cls.root),
                   "LC_ALL": "C.UTF-8" if sys.platform == "linux" else "C", "VELA_ENV": "production"}
        cls.ref = Generators()

    def run_program(self, *args, env=None):
        result = subprocess.run([self.program, *map(str, args)], cwd=self.root, env=env or self.env,
                                capture_output=True, encoding="utf-8", timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr[-2000:])
        return [json.loads(line) for line in result.stdout.splitlines()]

    def test_vocabulary_source(self):
        self.assertEqual(len(self.ref.vocabulary), 64)
        self.assertEqual(len(set(self.ref.vocabulary)), 64)

    def test_rows_match_reference(self):
        for seed in (7, 42):
            rows = self.run_program("values", seed, 0, 60)
            self.assertEqual([r["index"] for r in rows], list(range(60)))
            for r in rows:
                with self.subTest(seed=seed, index=r["index"]):
                    self.check_people(r)
                    self.check_text(r)
                    self.check_formats(r)
                    self.check_time(r)
                    self.check_places(r)
            for key in ("uuid", "username", "slug", "domain", "url", "code", "namedEmail", "email"):
                self.assertEqual(len({r[key] for r in rows}), 60, key)

    def check_people(self, r):
        seed, index = r["seed"], r["index"]
        self.assertEqual(r["sample"], mixed(seed, index))
        self.assertEqual(r["draw"], draw(seed, index, 5))
        self.assertEqual(r["number"], 10 + mixed(seed, index) % 90)
        profile = self.ref.profile(seed, index)
        self.assertEqual(r["profile"], profile)
        self.assertEqual((r["first"], r["last"], r["username"], r["namedEmail"]),
                         (profile["first_name"], profile["last_name"], profile["username"], profile["email"]))
        self.assertEqual(r["name"], f"{r['first']} {r['last']}")
        self.assertEqual(r["person"], {"name": r["name"], "email": f"user-{seed}-{index}@example.test"})
        self.assertEqual(r["email"], r["person"]["email"])
        self.assertEqual(r["chance"], draw(seed, index, 1) % 100 < 30)
        self.assertEqual(r["weighted"], weighted(seed, index, WEIGHTS))
        order = draw(seed, index, 3)
        self.assertEqual(r["choose"], [PALETTE[unique(order, j, 0, 4)] for j in range(3)])

    def check_text(self, r):
        seed, index = r["seed"], r["index"]
        self.assertEqual(r["word"], self.ref.vocabulary[mixed(draw(seed, index, 10), 0) % 64])
        self.assertEqual(r["words"], self.ref.words(seed, index, 5))
        self.assertEqual(r["sentence"], self.ref.sentence(seed, index, 7))
        self.assertRegex(r["sentence"], r"^[A-Z][a-z]+( [a-z]+){6}\.$")
        self.assertEqual(r["paragraph"], self.ref.paragraph(seed, index, 3))
        self.assertEqual(r["paragraph"].count("."), 3)
        self.assertEqual(r["title"], self.ref.title(seed, index, 4))
        self.assertEqual(r["slug"], self.ref.slug(seed, index))

    def check_formats(self, r):
        seed, index = r["seed"], r["index"]
        self.assertEqual(r["uuid"], self.ref.uuid(seed, index))
        identity = UUID(r["uuid"])
        self.assertEqual((identity.version, identity.variant, str(identity)), (4, RFC_4122, r["uuid"]))
        row = draw(seed, index, 21)
        self.assertEqual(r["hex"], "".join(f"{mixed(row, b):016x}" for b in range(3))[:37])
        self.assertEqual(r["color"], f"#{draw(seed, index, 22) % 2 ** 24:06x}")
        address = ipaddress.ip_address(r["ipv4"])
        self.assertTrue(any(address in ipaddress.ip_network(n) for n in
                            ("192.0.2.0/24", "198.51.100.0/24", "203.0.113.0/24")), r["ipv4"])
        self.assertNotIn(r["ipv4"].rsplit(".", 1)[1], ("0", "255"))
        value = draw(seed, index, 23)
        self.assertEqual(r["ipv4"], ["192.0.2.", "198.51.100.", "203.0.113."][value % 3] + str(1 + value // 3 % 254))
        self.assertIn(ipaddress.ip_address(r["ipv6"]), ipaddress.ip_network("2001:db8::/32"))
        row = draw(seed, index, 24)
        self.assertEqual(r["ipv6"], "2001:db8:" + ":".join(f"{mixed(row, j) % 65536:04x}" for j in range(6)))
        self.assertEqual(r["domain"], self.ref.slug(draw(seed, index, 25), index) + ".example")
        self.assertEqual(r["url"], f"https://{r['domain']}/{self.ref.slug(draw(seed, index, 26), index)}")
        row = draw(seed, index, 27)
        self.assertEqual(r["phone"], f"+1-{AREAS[mixed(row, 0) % 8]}-555-01{mixed(row, 1) % 100:02d}")
        cents = ranged(seed, index, 28, 100, 99999)
        self.assertEqual(r["amount"], f"{cents // 100}.{cents % 100:02d}")
        self.assertEqual(r["serial"], f"INV-{index:06d}")
        self.assertEqual(r["code"], f"ORD-{unique(seed, index, 0, 99999):05d}")
        self.assertEqual(r["pattern"], self.ref.pattern(seed, index, PATTERN))
        self.assertRegex(r["pattern"], r"^Olá [a-z]{2}-\d{4}-[a-z0-9]{2}$")

    def check_time(self, r):
        seed, index = r["seed"], r["index"]
        self.assertEqual(r["instant"], ranged(seed, index, 30, 0, LATEST))
        self.assertEqual(r["dateTime"], iso(r["instant"]))
        low, high = 1700000000 // 86400, 1710000000 // 86400
        self.assertEqual(r["date"], iso(ranged(seed, index, 31, low, high) * 86400)[:10])
        first = calendar.timegm((2024, 2, 28, 0, 0, 0))
        last = calendar.timegm((2024, 3, 1, 12, 0, 0))
        self.assertEqual(r["between"], iso(ranged(seed, index, 30, first, last)))
        seconds = ranged(seed, index, 32, 32400, 61200)
        self.assertEqual(r["timeOfDay"], f"{seconds // 3600:02d}:{seconds // 60 % 60:02d}:{seconds % 60:02d}")
        self.assertEqual(r["after"], ranged(seed, index, 33, 1700000000, 1700086400))

    def check_places(self, r):
        seed, index = r["seed"], r["index"]
        self.assertEqual(r["address"], {k: r[k] for k in ("street", "city", "region", "postcode", "country")})
        self.assertEqual(r["street"].split(" ")[0], str(1 + mixed(draw(seed, index, 40), 0) % 1999))
        self.assertRegex(r["street"], r"^\d{1,4} [A-Z][a-z]+ [A-Z][a-z]+$")
        self.assertRegex(r["city"], r"^[A-Z][a-z]+$")
        self.assertRegex(r["region"], r"^[A-Z][a-z]+ County$")
        self.assertEqual(r["postcode"], str(10000 + draw(seed, index, 43) % 90000))
        self.assertRegex(r["country"], r"^[A-Z][a-z]+( [A-Z][a-z]+)?$")
        self.assertRegex(r["company"], r"^[A-Z][a-z]+ [A-Z][a-z]+ (Co\.|Group|Inc\.|Ltd\.|LLC|Partners)$")
        self.assertRegex(r["department"], r"^[A-Z][a-z]+$")
        self.assertRegex(r["jobTitle"], r"^[A-Z][a-z]+ [A-Z][a-z]+ [A-Z][a-z]+$")

    def test_repeatable_and_split(self):
        whole = self.run_program("values", 7, 0, 40)
        self.assertEqual(self.run_program("values", 7, 0, 40), whole)
        self.assertEqual(self.run_program("values", 7, 25, 40), whole[25:])
        other = self.run_program("values", 8, 0, 40)
        self.assertNotEqual([r["uuid"] for r in other], [r["uuid"] for r in whole])

    def test_unique_sequences(self):
        small, thousand, sparse, full, upper, single, codes = self.run_program("unique")
        self.assertEqual(sorted(small), list(range(100, 110)))
        self.assertNotEqual(small, sorted(small))
        self.assertEqual(sorted(thousand), list(range(1000)))
        self.assertEqual(len(set(sparse)), 1000)
        self.assertTrue(all(5 <= v <= 1000000 for v in sparse))
        self.assertEqual(full, [mixed(3, i) for i in range(5)])
        self.assertEqual(len(set(upper)), 5)
        self.assertTrue(all(9223372036854775800 <= v <= 18446744073709551614 for v in upper))
        self.assertEqual(single, [7])
        self.assertEqual(sorted(codes), [f"{i:03d}" for i in range(1000)])
        cases = [(small, 9, 100, 109), (thousand, 9, 0, 999), (sparse, 9, 5, 1000000),
                 (upper, 5, 9223372036854775800, 18446744073709551614)]
        for values, seed, low, high in cases:
            self.assertEqual(values, [unique(seed, i, low, high) for i in range(len(values))])

    def test_constrained_choices(self):
        hits, picks, orders = self.run_program("choices")
        self.assertEqual(hits, sum(draw(1, i, 1) % 100 < 30 for i in range(1000)))
        self.assertTrue(240 <= hits <= 360, hits)
        self.assertEqual(picks, [weighted(4, i, WEIGHTS) for i in range(1000)])
        counts = {key: picks.count(key) for key in WEIGHTS}
        self.assertEqual(counts["never"], 0)
        self.assertTrue(counts["active"] > counts["invited"] > counts["banned"] > 0, counts)
        for order in orders:
            self.assertEqual(sorted(order), sorted(PALETTE))
        self.assertGreater(len({tuple(o) for o in orders}), 10)

    def test_calendar(self):
        parsed, stamps = self.run_program("time")
        expected = [calendar.timegm(t) for t in ((1970, 1, 1, 0, 0, 0), (1972, 2, 29, 0, 0, 0),
                                                 (2000, 2, 29, 0, 0, 0), (2024, 2, 29, 15, 40, 9),
                                                 (2100, 3, 1, 0, 0, 0), (9999, 12, 31, 23, 59, 59),
                                                 (2038, 1, 19, 3, 14, 8))]
        self.assertEqual(parsed, expected)
        self.assertEqual(stamps, [iso(i * SWEEP) for i in range(400)] + [iso(e) for e in EDGES])

    def test_rejections(self):
        self.assertEqual(self.run_program("errors"), [])

    def test_foreign_keys(self):
        database = self.root / "fixtures.sqlite3"
        env = dict(self.env, VELA_DATABASE_URL=str(database))
        writers, tags, posts, full, split, comments, cycle = self.run_program("database", env=env)
        self.assertEqual((writers, tags, posts, comments), (4, 3, 12, 96))
        self.assertEqual(split, full[48:])
        self.assertEqual([c["id"] for c in full], list(range(1, 97)))
        for c in full:
            self.assertEqual(c["post_id"], mixed(SEED, c["id"]) % 12 + 1)
            self.assertEqual(c["tag_code"], f"tag-{mixed(SEED + 1, c['id']) % 3 + 1}")
            self.assertEqual(c["body"], self.ref.sentence(SEED, c["id"], 8))
        self.assertEqual(len({c["post_id"] for c in full}), 12, "seeded choices should reach every post")
        parents = [3, "x", 5]
        self.assertEqual(cycle, [{"id": i + 1, "status": "ab"[i % 7 % 2], "writer_id": parents[i % 7 % 3]}
                                 for i in range(8)])
        with closing(sqlite3.connect(database)) as db:
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
            stored = db.execute("SELECT id, first_name, last_name, username, email FROM faker_writers ORDER BY id")
            for id, *fields in stored.fetchall():
                self.assertEqual(dict(zip(("first_name", "last_name", "username", "email"), fields)),
                                 self.ref.profile(SEED, id))
            rows = db.execute("SELECT id, writer_id, uuid, slug, title, status, published FROM faker_posts ORDER BY id")
            rows = rows.fetchall()
            self.assertEqual([r[0] for r in rows], list(range(1, 13)))
            low, high = calendar.timegm((2024, 1, 1, 0, 0, 0)), calendar.timegm((2024, 12, 31, 23, 59, 59))
            for id, writer, identity, slug, title, status, published in rows:
                self.assertEqual(writer, (id - 1) % 4 + 1)
                self.assertEqual((identity, slug), (self.ref.uuid(SEED, id), self.ref.slug(SEED, id)))
                self.assertEqual(title, self.ref.title(SEED, id, 3))
                self.assertEqual(status, weighted(SEED, id, {"published": 3, "draft": 1}))
                self.assertEqual(published, iso(ranged(SEED, id, 30, low, high)))
            stored = db.execute("SELECT id, post_id, tag_code, body, created FROM faker_comments ORDER BY id")
            self.assertEqual([dict(zip(("id", "post_id", "tag_code", "body", "created"), r)) for r in stored.fetchall()],
                             full)
            for c in full:
                self.assertTrue("2025-01-01T00:00:00Z" <= c["created"] <= "2025-06-30T23:59:59Z")


if __name__ == "__main__":
    unittest.main()
