"""Model tests with a private SQLite file and optional Unix-socket-only database servers."""

from contextlib import contextmanager
import json
import os
from pathlib import Path
import pwd
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
from urllib.parse import quote

from build import compile_app
from checks import request
from dbschema import Blueprint
from dbtools import session
from transport import local_server
from test_orm_schema import verify_tools
from test_orm_relations import verify_relations
from test_orm_graph import verify_graph
from test_orm_callbacks import verify_callbacks
from test_orm_factory import verify_factories
from test_orm_query import verify_queries
from test_orm_scopes import verify_scopes
from test_orm_joins import verify_joins

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
SERVERS = os.environ.get("VELA_WEB_TEST_SERVERS") == "1"
LINUX = sys.platform == "linux"
MARIA = Path("/usr" if LINUX else "/opt/homebrew/opt/mariadb")
MARIADBD = MARIA / ("sbin" if LINUX else "bin") / "mariadbd"
TITLE = "Café '\"; DROP TABLE notes; -- 🐋 " * 18

FIXTURE = r'''import db
import orm
import ormAsync
import ormLocalSearch
import ormsearch
import ormSearchProfile
import web
import json
import schema

fn reject(outcome: Result) {
    if outcome.ok { fail("Unexpected query success") }
}

fn transactions(db: string) -> Result {
    q = orm.where(orm.table(db, "authors"), "id", "3")
    reject(orm.commit(db))
    reject(orm.rollback(db))
    orm.begin(db)?
    orm.insert(db, "authors", "{\"id\":3,\"name\":\"Initial\"}")?
    orm.begin(db)?
    orm.update(q, "{\"name\":\"Nested\"}")?
    orm.rollback(db)?
    if json.getString(orm.first(q)?, "name")? != "Initial" { return failure("Nested rollback failed") }
    orm.begin(db)?
    orm.update(q, "{\"name\":\"Saved\"}")?
    orm.commit(db)?
    orm.commit(db)?
    if json.getString(orm.first(q)?, "name")? != "Saved" { return failure("Nested commit failed") }
    orm.begin(db)?
    orm.delete(q)?
    orm.rollback(db)?
    if orm.count(q)? != "1" { return failure("Outer rollback failed") }
    orm.begin(db)?
    orm.begin(db)?
    reject(orm.insert(db, "authors", "{\"id\":3,\"name\":\"Duplicate\"}"))
    reject(orm.commit(db))
    orm.rollback(db)?
    reject(orm.find("other.db", "authors", "1"))
    orm.rollback(db)?
    orm.begin(db)?
    orm.delete(q)?
    reject(orm.finish(db, failure("Cancel")))
    if orm.count(q)? != "1" { return failure("Failed transaction was committed") }
    orm.begin(db)?
    orm.finish(db, orm.delete(q))?
    if orm.count(q)? != "0" { return failure("Successful transaction was lost") }
    return success("")
}

fn queries(db: string) -> Result {
    q = orm.table(db, "articles")
    times = orm.whereIn(q, "id", "[4,5]")
    reject(orm.forUpdate(times))
    reject(orm.increment(q, "points", i64(1)))
    reject(orm.sum(q, "points) FROM articles --"))
    reject(orm.all(orm.whereIn(q, "id", "[1,null]")))
    reject(orm.all(orm.whereIn(q, "id", "[1],[]")))
    reject(orm.insert(db, "articles", "{\"id\":4},{}"))
    reject(orm.insertMany(db, "articles", "[{\"id\":4},{\"title\":\"missing\"}]"))
    if orm.exists(times)? != "false" { return failure("Unexpected existing articles") }
    orm.begin(db)?
    rows = "[{\"id\":4,\"points\":1.0},{\"points\":2.0,\"id\":5}]"
    if orm.insertMany(db, "articles", rows)? != "2" { return failure("Bulk insert failed") }
    if orm.exists(times)? != "true" { return failure("Missing new articles") }
    if orm.forUpdate(times)? == "[]" { return failure("Missing locked rows") }
    if orm.count(orm.whereNotNull(times, "points"))? != "2" { return failure("Missing points") }
    if orm.count(orm.whereIn(q, "id", "[]"))? != "0" { return failure("Empty list matched") }
    if orm.increment(times, "points", i64(1))? != "2" { return failure("Increment failed") }
    if orm.min(times, "id")? != "4" || orm.max(times, "id")? != "5" { return failure("Min/max failed") }
    if orm.avg(times, "points")? != "2.5" { return failure("Average failed") }
    if orm.sum(times, "points")? != "5" { return failure("Sum failed") }
    orm.rollback(db)?
    return success("")
}

fn searchWrites(database: string) -> Result {
    ormsearch.install(database)?
    orm.schema(database, "CREATE TABLE search_books (id INTEGER PRIMARY KEY, tenant INTEGER, title VARCHAR(40))")?
    orm.insertMany(database, "search_books", "[{\"id\":1,\"tenant\":7,\"title\":\"Published\"}," +
        "{\"id\":2,\"tenant\":7,\"title\":\"Draft\"},{\"id\":3,\"tenant\":8,\"title\":\"Private\"}]")?
    books = orm.table(database, "search_books")
    selected = orm.where(books, "tenant", "7")
    profile = ormSearchProfile.Profile("search_books", "id, title", "title", "", "")
    ormSearchProfile.watch(selected, profile)?
    ormSearchProfile.watchBulk(database, "search_books")?
    key = ormsearch.outboxKey(selected, profile.index, profile.columns)?
    queue = orm.where(orm.table(database, "_vx_search_outbox"), "scope_key", key)
    pending = orm.orderBy(queue, "doc_id", false)

    orm.begin(database)?
    print(orm.delete(selected)?)
    print(orm.pluck(pending, "doc_id")?)
    orm.rollback(database)?
    print(orm.count(queue)?)

    // One title already matches. MySQL must count both locked rows.
    ticket = ormAsync.update(selected, "{\"title\":\"Published\"}", 10000)?
    print(db.await(ticket)?)
    print(orm.pluck(books, "title")?)
    print(orm.pluck(pending, "doc_id")?)
    return success("")
}

fn catalog(database: string) -> Result {
    ormsearch.install(database)?
    books = orm.table(database, "search_catalog")
    selected = orm.where(books, "tenant", "7")
    profile = ormSearchProfile.Profile("catalog", "id, title", "title", "", "")
    ormSearchProfile.watch(selected, profile)?
    ormSearchProfile.watchBulk(database, "search_catalog")?
    key = ormsearch.outboxKey(selected, profile.index, profile.columns)?
    queue = orm.where(orm.table(database, "_vx_search_outbox"), "scope_key", key)
    pending = orm.orderBy(queue, "doc_id", false)

    print(orm.insertMany(database, "search_catalog", arg(2))?)
    print(orm.pluck(pending, "doc_id")?)
    orm.delete(queue)?
    print(orm.upsert(database, "search_catalog", arg(3), "tenant,code", "title")?)
    print(orm.select(books, profile.columns)?)
    print(orm.pluck(pending, "doc_id")?)
    orm.delete(queue)?

    orm.insertMany(database, "search_edits", arg(4))?
    edits = orm.where(orm.table(database, "search_edits"), "enabled", "1")
    match = orm.andOn(orm.on("tenant", "=", "tenant"), orm.on("code", "=", "code"))
    print(orm.updateFromLatest(selected, edits, match, "headline AS title")?)
    print(orm.pluck(pending, "doc_id")?)
    print(orm.select(books, profile.columns)?)
    if arg(6) != "[]" {
        orm.begin(database)?
        orm.delete(queue)?
        print(orm.insertMany(database, "search_catalog", arg(6))?)
        print(orm.pluck(orm.where(books, "tenant", "9"), "id")?)
        print(orm.pluck(pending, "doc_id")?)
        orm.rollback(database)?
    }
    ormSearchProfile.forget(database, "search_catalog")?

    orm.insertMany(database, "search_catalog", arg(5))?
    print(ormLocalSearch.prefix(selected, profile, "IsLa", 1, 10)?)
    print(ormLocalSearch.fullText(selected, profile, "title", "island", 1, 10)?)
    for page in 1..4 {
        print(ormLocalSearch.fullText(selected, profile, "title", "island", page, 1)?)
    }
    print(ormLocalSearch.fullText(selected, profile, "title", "cedar", 1, 10)?)
    return success("")
}

fn handle(req: web.Request) -> Result {
    db = req.database
    if req.path == "/stats" { return orm.stats() }
    if req.path == "/saturated" {
        orm.schema(db, "CREATE TABLE IF NOT EXISTS lookups (id INTEGER PRIMARY KEY)")?
        q = orm.where(orm.table(db, "lookups"), "id", "private-value")
        for i in 1..66 { orm.all(orm.page(q, 1, i))? }
        for i in 0..2 { orm.all(orm.page(q, 1, 1))? }
        orm.schema(":memory:", "CREATE TABLE lookups (id INTEGER PRIMARY KEY)")?
        orm.all(orm.page(orm.where(orm.table(":memory:", "lookups"), "id", "1"), 1, 1))?
        return orm.stats()
    }
    if req.path == "/queries" {
        orm.begin(db)?
        orm.all(orm.table(db, "events"))?
        for i in 0..4 {
            orm.find(db, "events", text(i))?
            if i == 1 && orm.nPlusOne()? != "[]" { return failure("Premature warning") }
        }
        orm.rollback(db)?
        reject(orm.find(db, "missing", "private-value"))
        reject(orm.all(orm.table(db, "bad table")))
        if orm.queryCount() != 6 { return failure("Incorrect query count") }
        if orm.nPlusOne()? == "[]" { return failure("Missing warning") }
        return orm.stats()
    }
    orm.schema(db, "CREATE TABLE IF NOT EXISTS events (id INTEGER PRIMARY KEY)")?
    if req.path == "/watch" {
        orm.observe(db, "events")?
        orm.insert(db, "events", "{\"id\":2}")?
    }
    if req.path == "/next" {
        orm.insert(db, "events", "{\"id\":3}")?
        return orm.events(db)
    }
    if req.path == "/abandon" {
        orm.begin(db)?
        orm.insert(db, "events", "{\"id\":1}")?
    }
    return orm.count(orm.table(db, "events"))
}

fn main() {
    req = web.request()
    if req.method == "GET" {
        web.send(web.data(200, handle(req)?))
        return
    }
    if arg(1) == "--catalog" {
        catalog(orm.connection(""))?
        return
    }
    if arg(1) == "--setup-db" {
        schema.bootstrapNotes()?
        return
    }
    orm.schema(":memory:", "CREATE TABLE entries (id INTEGER PRIMARY KEY)")?
    orm.insert(":memory:", "entries", "{\"id\":1}")?
    reject(orm.insert(":memory:", "entries", "{\"id\":1}"))
    if orm.count(orm.table(":memory:", "entries"))? != "1" { fail("Session reuse failed") }
    db = orm.connection(arg(1))
    if arg(3) == "server" {
        schema.bootstrapNotes()?
        orm.insert(db, "notes", "{\"title\":\"Lagoa 🐋\"}")?
        schema.bootstrapNotes()?
        print(orm.find(db, "notes", "1")?)
        reject(orm.insert(db, "notes", "{\"title\":\"\"}"))
    }
    orm.schema(db, "CREATE TABLE authors (id INTEGER PRIMARY KEY, name TEXT NOT NULL)")?
    orm.schema(db, "CREATE TABLE articles (id INTEGER PRIMARY KEY, author_id INTEGER REFERENCES authors(id), title TEXT, points REAL)")?
    transactions(db)?
    queries(db)?
    print(orm.insert(db, "authors", "{\"id\":1,\"name\":\"Ana\"}")?)
    print(orm.insert(db, "articles", "{\"id\":1,\"author_id\":1,\"points\":1.5,\"title\":" + json.quote(arg(2)) + "}")?)
    orm.insert(db, "articles", "{\"id\":2,\"author_id\":1,\"title\":\"Pico\"}")?
    orm.insert(db, "articles", "{\"id\":3,\"author_id\":null,\"title\":\"\"}")?
    author = orm.find(db, "authors", "1")?
    children = orm.hasMany(db, "articles", "author_id", author)?
    print(children)
    print(orm.belongsTo(db, "authors", "author_id", json.at(children, 0)?)?)
    articles = orm.table(db, "articles")
    if arg(3) == "sqlite" {
        // SQLite's legacy quoting can treat a typo as a constant on every row.
        typo = orm.whereNotNull(articles, "titel")
        reject(orm.update(typo, "{\"title\":\"Changed\"}"))
        reject(orm.delete(typo))
        reject(orm.select(articles, "id,titel"))
        if orm.count(articles)? != "3" || orm.exists(orm.where(articles, "title", "Changed"))? != "false" {
            fail("Misspelled column changed articles")
        }
    }
    print(orm.belongsTo(db, "authors", "author_id", orm.first(orm.whereNull(articles, "author_id"))?)?)
    print(orm.find(db, "articles", "999")?)
    print(orm.all(orm.page(orm.orderBy(articles, "id", true), 2, 1))?)
    print(orm.count(orm.where(articles, "title", arg(2)))?)
    print(orm.count(orm.where(articles, "title", "' OR 1=1 --"))?)
    filtered = orm.where(orm.where(articles, "author_id", "1"), "id", "2")
    print(orm.update(filtered, "{\"title\":\"Revised\",\"points\":2.5}")?)
    print(orm.first(filtered)?)
    print(orm.delete(filtered)?)
    print(orm.count(articles)?)
    print(orm.hasOne(db, "articles", "author_id", author)?)
    print(orm.select(orm.filter(articles, orm.compare("points", ">", "1")), "id, points")?)
    print(orm.count(orm.filter(articles, orm.compare("title", "LIKE", "Caf%")))?)
    reject(orm.all(orm.filter(articles, orm.compare("title", "= 0 OR 1 = ", "1"))))
    reject(orm.select(articles, "id FROM articles;--"))
    reject(orm.select(articles, "id,id"))
    reject(orm.hasMany(db, "articles", "author_id", "{\"id\":null}"))
    unsafe = orm.delete(articles)
    if unsafe.ok || unsafe.error != "A write requires a filter" { fail("Unexpected database diagnostic") }
    reject(orm.update(articles, "{\"title\":\"unsafe\"}"))
    reject(orm.delete(orm.page(filtered, 1, 1)))
    reject(orm.all(orm.table(db, "articles; DROP TABLE authors")))
    reject(orm.all(orm.orderBy(articles, "id desc", false)))
    reject(orm.all(orm.where(articles, "id OR 1", "1")))
    reject(orm.insert(db, "articles", "{\"id\":1}"))
    reject(orm.insert(db, "articles", "{\"id\":[],\"title\":\"no\"}"))
    reject(orm.insert(db, "articles", "{\"id) --\":5}"))
    reject(orm.all(orm.page(articles, 0, 0)))
    reject(orm.all(orm.page(articles, 1, 1001)))
    reject(orm.all(orm.page(articles, 18446744073709551615, 2)))
    reject(orm.schema(db, "CREATE TABLE a (id INTEGER); DROP TABLE articles"))
    print(orm.count(articles)?)
    searchWrites(db)?
}
'''


def postgres_bin():
    if os.getenv("VELA_TEST_PGBIN"):
        return Path(os.environ["VELA_TEST_PGBIN"]).resolve()
    if LINUX:
        # Debian keeps server programs out of PATH and permits several versions.
        versions = [p for p in Path("/usr/lib/postgresql").glob("*/bin")
                    if p.parent.name.isdigit() and (p / "postgres").is_file()]
        if versions:
            return max(versions, key=lambda p: int(p.parent.name))
        raise ValueError("Set VELA_TEST_PGBIN to a PostgreSQL server bin directory")
    return Path("/opt/homebrew/opt/libpq/bin")


class Models(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        scratch = ROOT / ".build"
        scratch.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(prefix="orm-", dir=scratch)
        cls.addClassCleanup(tmp.cleanup)
        cls.base = Path(tmp.name)
        cls.env = {"PATH": os.environ["PATH"], "TMPDIR": tmp.name, "HOME": tmp.name,
                   "LC_ALL": "C.UTF-8" if LINUX else "C"}
        for module in ("orm.vel", "schema.vel", "web.vel", "validate.vel",
                       "accept.vel", "input.vel", "strings.vel", "support.vel",
                       "db.vel", "ormAsync.vel", "ormBatch.vel", "ormsearch.vel", "searchOutbox.vel", "ormLocalSearch.vel",
                       "ormSearchProfile.vel", "ormSearchQuery.vel", "ormSemantic.vel", "ormVector.vel",
                       "embeddings.vel", "ai.vel", "aiProviders.vel", "services.vel", "httpClient.vel"):
            shutil.copyfile(HERE / "starter" / module, cls.base / module)
        (cls.base / "main.vel").write_text(FIXTURE)
        cls.exe = cls.base / "server"
        compile_app(cls.base, cls.exe)

    def verify_database(self, database):
        env = dict(self.env, VELA_DATABASE_URL=str(database), VELA_ENV="production")
        server = isinstance(database, str)
        output = subprocess.run([self.exe, "invalid://fallback", TITLE, "server" if server else "sqlite"],
                                cwd=self.base, env=env,
                                capture_output=True, timeout=30)
        self.assertEqual(output.returncode, 0, output.stderr.decode())
        actual = [json.loads(line) for line in output.stdout.splitlines()]
        if server:
            self.assertEqual(actual.pop(0), {"id": 1, "title": "Lagoa 🐋"})
        one = {"id": 1, "author_id": 1, "title": TITLE, "points": 1.5}
        two = {"id": 2, "author_id": 1, "title": "Pico", "points": None}
        self.assertEqual(actual, [1, 1, [one, two], {"id": 1, "name": "Ana"}, None, None,
                                  [two], 1, 0, 1, dict(two, title="Revised", points=2.5), 1, 2,
                                  one, [{"id": 1, "points": 1.5}], 1, 2,
                                  2, ["1", "2"], 0, 2, ["Published", "Published", "Private"], ["1", "2"]])

        self.verify_catalog(env)
        verify_relations(self, env)
        verify_graph(self, env)
        verify_callbacks(self, env)
        verify_factories(self, env)
        verify_queries(self, env)
        verify_scopes(self, env)
        verify_joins(self, env)
        verify_tools(self, database)
        if server:
            self.verify_notebook(database)

    def verify_catalog(self, env):
        # Use the same identity columns and full-text indexes as an app migration.
        with patch.dict(os.environ, env, clear=True), session(self.base, "invalid://fallback", bundled=True) as db:
            plan = Blueprint(db.dialect).build([
                {"create": "search_catalog", "columns": {
                    "id": "id", "tenant": "integer", "code": "string", "title": "text"},
                 "indexes": [{"name": "catalog_key", "columns": ["tenant", "code"], "unique": True}],
                 "fulltext": ["title"]},
                {"create": "search_edits", "columns": {
                    "id": "id", "tenant": "integer", "code": "string", "enabled": "integer", "headline": "text"}},
            ])
            for statement in plan["up"]:
                db.sql(statement)

        initial = [{"tenant": 7, "code": "a", "title": "Draft"},
                   {"tenant": 7, "code": "b", "title": "Island island island"}]
        # The existing tuple keeps ID 1, even though the input uses ID 51.
        merged = [{"id": 51, "tenant": 7, "code": "a", "title": "First"},
                  {"id": 52, "tenant": 8, "code": "a", "title": "Island island island island"}]
        edits = [{"id": 1, "tenant": 7, "code": "a", "enabled": 1, "headline": "Old"},
                 {"id": 2, "tenant": 7, "code": "a", "enabled": 1, "headline": "North island"},
                 {"id": 3, "tenant": 7, "code": "b", "enabled": 0, "headline": "Disabled"},
                 {"id": 4, "tenant": 8, "code": "a", "enabled": 1, "headline": "Other tenant"}]
        # Keep each query term rare for natural-language search.
        extra = [{"id": i, "tenant": 7, "code": str(i), "title": "Cedar grove" if i <= 62 else "Bay"}
                 for i in range(61, 69)]
        # MySQL permits NULL and explicit values in one AUTO_INCREMENT column.
        mixed = [{"id": None, "tenant": 9, "code": "x", "title": "New"},
                 {"id": 59, "tenant": 9, "code": "y", "title": "Known"}] if db.dialect == "mysql" else []
        args = [json.dumps(rows) for rows in (initial, merged, edits, extra, mixed)]
        output = subprocess.run([self.exe, "--catalog", *args], cwd=self.base, env=env,
                                text=True, capture_output=True, timeout=30)
        self.assertEqual(output.returncode, 0, output.stderr)
        results = [json.loads(line) for line in output.stdout.splitlines()]
        one = {"id": 1, "title": "North island"}
        two = {"id": 2, "title": initial[1]["title"]}
        other = {"id": 52, "title": merged[1]["title"]}
        self.assertEqual(results[:2], [2, ["1", "2"]])
        self.assertEqual(results[2:5], [2, [dict(one, title="First"), two, other], ["1", "52"]])
        self.assertEqual(results[5:8], [1, ["1"], [one, two, other]])
        if mixed:
            count, stored, pending = results[8:11]
            self.assertEqual(count, 2)
            self.assertEqual(len(stored), 2)
            self.assertIn(59, stored)
            self.assertCountEqual(pending, list(map(str, stored)))
        prefix, ranked, first, second, past, tied = results[11 if mixed else 8:]
        self.assertEqual(prefix, [two])
        self.assertCountEqual(ranked, [one, two])
        self.assertEqual((first, second, past), (ranked[:1], ranked[1:], []))
        self.assertEqual(tied, [{"id": 61, "title": "Cedar grove"}, {"id": 62, "title": "Cedar grove"}])

    def verify_notebook(self, database):
        env = {k: v for k, v in os.environ.items() if not k.startswith(("VELA_", "PG", "MYSQL"))}
        env["VELA_DATABASE_URL"] = database
        with tempfile.TemporaryDirectory(dir=self.base) as directory:
            app = Path(directory) / "notebook"
            for command in ("new", "migrate", "db:setup"):
                subprocess.run([ROOT / "vela", "web", command, app], cwd=HERE, env=env,
                               check=True, stdout=subprocess.DEVNULL, timeout=90)
            exe = Path(directory) / "native"
            compile_app(app, exe)
            local = app / "storage/app.sqlite3"
            with patch.dict(os.environ, env, clear=True), local_server(app, exe, local) as address:
                response, text = request(address, {}, "GET", "/api/notes")
                self.assertEqual(response.status, 200)
                self.assertEqual(json.loads(text), [{"id": 1, "title": "Lagoa 🐋"}])
                title = "Olá à terra"
                response, _ = request(address, {}, "POST", "/api/notes", {"title": title})
                self.assertEqual(response.status, 201)
                _, text = request(address, {}, "GET", "/api/notes")
                # A rejected insert can consume an auto-generated ID.
                latest = json.loads(text)[0]
                self.assertEqual(latest["title"], title)
                response, text = request(address, {}, "GET", f"/notes/{latest['id']}")
                self.assertEqual(response.status, 200)
                self.assertIn(title, text)

    def test_setup_requires_server(self):
        local = self.base / "absent.sqlite3"
        for env in (self.env, dict(self.env, VELA_DATABASE_URL=str(local))):
            result = subprocess.run([self.exe, "--setup-db"], cwd=self.base, env=env,
                                    capture_output=True, timeout=5)
            self.assertEqual(result.returncode, 1)
            self.assertIn(b"VELA_DATABASE_URL", result.stderr)
            self.assertFalse(local.exists())

    def test_worker_discards_uncommitted_writes(self):
        env = dict(self.env, VELA_WORKERS="1")
        with patch.dict(os.environ, env, clear=True), local_server(self.base, self.exe, self.base / "worker.db") as address:
            for path, expected in (("/abandon", "1"), ("/count", "0"), ("/watch", "1"), ("/next", "[]")):
                response, text = request(address, {}, "GET", path)
                self.assertEqual(response.status, 200)
                self.assertEqual(text, expected)

    def test_request_query_stats(self):
        env = dict(self.env, VELA_WORKERS="1")
        with patch.dict(os.environ, env, clear=True), local_server(self.base, self.exe, self.base / "stats.db") as address:
            def get(path):
                reply, body = request(address, {}, "GET", path)
                self.assertEqual(reply.status, 200, body)
                self.assertNotIn("private-value", body)
                self.assertNotIn("stats.db", body)
                return json.loads(body)

            empty = {"count": 0, "reads": 0, "writes": 0, "failed": 0, "elapsed_us": 0,
                     "n_plus_one": 0, "warnings": [], "truncated": False}
            self.assertEqual(get("/stats"), empty)
            self.assertEqual(get("/abandon"), 1)
            self.assertEqual(get("/stats"), empty)
            stats = get("/queries")
            self.assertEqual([stats[k] for k in ("count", "reads", "writes", "failed", "n_plus_one")],
                             [6, 6, 0, 1, 1])
            warning, = stats["warnings"]
            self.assertEqual([warning[k] for k in ("driver", "table", "count")], ["sqlite", "events", 4])
            self.assertIn('"id" = ?', warning["shape"])
            self.assertGreaterEqual(stats["elapsed_us"], warning["elapsed_us"])
            self.assertEqual(get("/stats"), empty)
            stats = get("/saturated")
            self.assertEqual((stats["reads"], stats["writes"], stats["count"]), (68, 2, 70))
            self.assertTrue(stats["truncated"])
            self.assertEqual(stats["warnings"][0]["count"], 3)
            self.assertEqual(get("/stats"), empty)

    def test_sqlite(self):
        self.verify_database(self.base / "isolated.sqlite3")

    @contextmanager
    def server(self, command, ping):
        # The daemon and client each receive the same explicit private Unix socket.
        log = self.base / "server.log"
        with log.open("wb") as stream:
            proc = subprocess.Popen(command, env=self.env, cwd=self.base, stdout=stream, stderr=stream)
            try:
                for _ in range(150):
                    if proc.poll() is not None:
                        self.fail(log.read_text())
                    if subprocess.run(ping, env=self.env, cwd=self.base, capture_output=True,
                                      timeout=5).returncode == 0:
                        yield
                        return
                    time.sleep(0.1)
                self.fail(log.read_text())
            finally:
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait()

    @unittest.skipUnless(SERVERS, "set VELA_WEB_TEST_SERVERS=1 for disposable servers")
    def test_postgres(self):
        data = self.base / "pgdata"
        pg = postgres_bin()
        subprocess.run([pg / "initdb", "-D", data, "-U", "orm", "--no-locale", "--encoding=UTF8",
                        "--auth-local=trust", "--auth-host=reject", "--no-sync"],
                       env=self.env, cwd=self.base, stdout=subprocess.DEVNULL, check=True, timeout=30)
        with self.server([pg / "postgres", "-D", data, "-k", self.base, "-c", "listen_addresses=", "-F"],
                         [pg / "pg_isready", "-h", self.base, "-U", "orm", "-d", "postgres"]):
            self.verify_database(f"postgresql://orm@/postgres?host={quote(str(self.base), safe='')}")

    @unittest.skipUnless(os.environ.get("VELA_TEST_MYSQL_HOME"), "point VELA_TEST_MYSQL_HOME at Oracle MySQL")
    def test_oracle_mysql(self):
        mysql = Path(os.environ["VELA_TEST_MYSQL_HOME"]).resolve()
        socket = self.base / "oracle.sock"
        daemon = [mysql / "bin/mysqld", "--no-defaults", f"--basedir={mysql}",
                  f"--datadir={self.base}/oracle", f"--tmpdir={self.base}", "--skip-networking",
                  "--mysqlx=OFF", "--skip-log-bin", "--secure-file-priv=NULL", "--innodb-buffer-pool-size=16M"]
        # The private directory is mode 0700, and both TCP interfaces stay disabled.
        subprocess.run([*daemon, "--initialize-insecure"], cwd=self.base, env=self.env,
                       check=True, timeout=45, stderr=subprocess.PIPE)
        client = [mysql / "bin/mysql", "--no-defaults", "--protocol=socket", f"--socket={socket}",
                  "--user=root", "-e"]
        with self.server([*daemon, f"--socket={socket}", f"--pid-file={self.base}/oracle.pid"],
                         [*client, "SELECT 1"]):
            subprocess.run([*client, "CREATE DATABASE ormtest CHARACTER SET utf8mb4"],
                           env=self.env, cwd=self.base, check=True, timeout=10)
            self.verify_database(f"mysql://root@localhost/ormtest?socket={quote(str(socket))}")

    @unittest.skipUnless(SERVERS, "set VELA_WEB_TEST_SERVERS=1 for disposable servers")
    def test_mariadb(self):
        data = self.base / "mydata"
        socket = self.base / "db.sock"
        user = pwd.getpwuid(os.geteuid()).pw_name
        options = ["--no-defaults", f"--basedir={MARIA}", f"--datadir={data}"]
        subprocess.run([MARIA / "bin/mariadb-install-db", *options, "--skip-test-db",
                        "--auth-root-authentication-method=socket", f"--auth-root-socket-user={user}"],
                       env=self.env, cwd=self.base, stdout=subprocess.DEVNULL, check=True, timeout=30)
        client = [MARIA / "bin/mariadb", "--no-defaults", "--protocol=socket", f"--socket={socket}",
                  f"--user={user}", "-e"]
        with self.server([MARIADBD, *options, "--skip-networking", f"--socket={socket}", f"--tmpdir={self.base}",
                          f"--pid-file={self.base}/db.pid", "--innodb-buffer-pool-size=16M"],
                         [*client, "SELECT 1"]):
            subprocess.run([*client, "CREATE DATABASE ormtest CHARACTER SET utf8mb4"],
                           env=self.env, cwd=self.base, check=True, timeout=10)
            self.verify_database(f"mysql://{quote(user)}@localhost/ormtest?socket={quote(str(socket))}")


if __name__ == "__main__":
    unittest.main()
