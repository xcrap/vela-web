"""Checked route callbacks over explicitly scoped parent and child models."""

from contextlib import closing
from http.client import HTTPConnection
import json
from pathlib import Path
import shutil
import sqlite3
import tempfile
import unittest

from build import HERE, SCRATCH, compile_app
from transport import local_server


APP = r'''import json
import orm
import routeModels
import router
import routes
import web

fn writers(database: string) -> orm.Query {
    return orm.where(orm.table(database, "writers"), "tenant", "red")
}

fn single(action: routes.Action) -> web.Response {
    scope = writers(action.database)
    label = "writer"
    return routeModels.bind(action, scope, routeModels.Key("author", "id"), fn[label](a, row) {
        web.setHeader("X-Handler", label)
        name = json.raw(row, "name")
        if !name.ok { return web.error(500, "Bad writer") }
        return web.data(200, name.value)
    })
}

fn show(a: routes.Action, parent: string, child: string) -> web.Response {
    web.setHeader("X-Handler", "book")
    writer = json.raw(parent, "id")
    book = json.raw(child, "id")
    if !writer.ok || !book.ok { return web.error(500, "Bad model") }
    return web.data(200, "[" + writer.value + "," + book.value + "]")
}

fn pair(a: routes.Action) -> web.Response {
    parents = writers(a.database)
    children = orm.where(orm.table(a.database, "books"), "visible", "1")
    key = routeModels.Key("entry", "slug")
    if contains(a.path, "/by-id/") { key = routeModels.Key("entry", "id") }
    if contains(a.path, "/broken/") { children = orm.table(a.database, "private_missing") }
    if contains(a.path, "/mixed/") { children = orm.table("other.sqlite", "books") }
    if contains(a.path, "/paged/") { children = orm.page(children, 1, 1) }
    return routeModels.nested(a, parents, routeModels.Key("author", "handle"),
        children, key, "writer_id", show)
}

fn main() {
    r = web.request()
    g = routes.start(r, router.start(r))
    g = routes.get(g, "/writers/{author}", single)
    g = routes.get(g, "/tail/{*author}", single)
    g = routes.get(g, "/{mode}/{author}/books/{entry}", pair)
    if r.method != "--routes" {
        web.setHeader("X-Queries", text(orm.queryCount()))
        web.send(routes.finish(g))
    }
}
'''


class RouteModels(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        SCRATCH.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(prefix="route-models-", dir=SCRATCH)
        cls.addClassCleanup(tmp.cleanup)
        cls.base = Path(tmp.name)
        for file in (HERE / "starter").glob("*.vel"):
            shutil.copyfile(file, cls.base / file.name)
        (cls.base / "main.vel").write_text(APP)
        program = cls.base / "server"
        compile_app(cls.base, program)
        db = cls.base / "models.sqlite"
        with closing(sqlite3.connect(db)) as conn:
            conn.executescript("""
                CREATE TABLE writers(id INTEGER PRIMARY KEY, tenant TEXT, name TEXT, handle TEXT);
                INSERT INTO writers VALUES (1,'red','Ada','ada'),(2,'blue','Ben','ben'),(3,'red','Cia','cia');
                CREATE TABLE books(id INTEGER PRIMARY KEY, writer_id INTEGER, slug TEXT, visible INTEGER);
                INSERT INTO books VALUES (10,1,'same',1),(11,1,'hidden',0),(12,2,'other',1),
                    (13,3,'same',1),(14,3,'different',1),(15,1,'dup',1),(16,1,'dup',1);
            """)
        host = local_server(cls.base, program, db, isolated=True)
        cls.host = host.__enter__()
        cls.addClassCleanup(host.__exit__, None, None, None)

    def visit(self, path, status, queries, handler=None):
        with closing(HTTPConnection(*self.host, timeout=10)) as client:
            client.request("GET", path)
            with client.getresponse() as reply:
                body = reply.read()
                self.assertEqual(reply.status, status, body)
                self.assertEqual(reply.getheader("X-Queries"), str(queries))
                self.assertEqual(reply.getheader("X-Handler"), handler)
                self.assertNotIn(b"private_missing", body)
                return json.loads(body)

    def test_single_lookup_rejects_bad_segments_before_sql(self):
        self.assertEqual(self.visit("/writers/1", 200, 1, "writer"), "Ada")
        self.visit("/tail/one/two", 400, 0)
        for value in ("01", "abc", "0"):
            self.visit("/writers/" + value, 404, 0)
        missing = self.visit("/writers/9", 404, 1)
        self.assertEqual(self.visit("/writers/2", 404, 1), missing)

    def test_child_uses_resolved_parent_id_and_both_scopes(self):
        self.assertEqual(self.visit("/public/ada/books/same", 200, 2, "book"), [1, 10])
        self.assertEqual(self.visit("/public/cia/books/same", 200, 2, "book"), [3, 13])
        self.assertEqual(self.visit("/by-id/ada/books/10", 200, 2, "book"), [1, 10])
        for path in ("/public/ada/books/hidden", "/public/ada/books/different", "/by-id/ada/books/13"):
            self.visit(path, 404, 2)
        self.visit("/by-id/ada/books/01", 404, 1)

    def test_parent_rejection_skips_child_lookup_and_handler(self):
        self.visit("/broken/missing/books/same", 404, 1)
        self.visit("/broken/ben/books/other", 404, 1)
        self.visit("/broken/ada/books/same", 500, 2)

    def test_ambiguous_or_misconfigured_scope_never_runs_handler(self):
        self.visit("/public/ada/books/dup", 500, 2)
        self.visit("/mixed/ada/books/same", 500, 0)
        self.visit("/paged/ada/books/same", 500, 0)
        self.assertFalse((self.base / "other.sqlite").exists())
        self.assertEqual(self.visit("/public/ada/books/same", 200, 2, "book"), [1, 10])


if __name__ == "__main__":
    unittest.main()
