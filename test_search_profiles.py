"""Automatic writes use SQLite and a private Meilisearch fixture. AI is faked."""

from http.server import ThreadingHTTPServer
import os
from pathlib import Path
import shutil
import sqlite3
import tempfile
from threading import Thread
import unittest

from build import HERE, SCRATCH, compile_app
import test_orm_search as search


SOURCE = r'''import json
import orm
import ormsearch
import ormSearchProfile
import ormSemantic
import ormVector
import testing

fn run(op: string, index: string, path: string) -> Result {
    books = orm.table(path, "books")
    visible = orm.where(books, "visible", "1")
    public = ormSearchProfile.Profile(index, "id, title, size", "title", "size", "size, id")
    semantic = ormSemantic.Index("books_v1", "title, body", "embedding", 2)
    if op == "install" {
        ormsearch.install(path)?
        return success("true")
    }
    if op == "private" { public.searchable = "private" }
    if op == "bad-sort" { public.sortable = "size, size" }
    if op == "wildcard" { public.filterable = "*" }
    if op == "configure" || op == "private" || op == "bad-sort" || op == "wildcard" {
        return ormSearchProfile.configure(public)
    }
    if op == "unsafe" {
        return ormsearch.ormSearch("settings", index,
            "{\"searchableAttributes\":[\"*\"],\"filterableAttributes\":[\"id\"],\"sortableAttributes\":[]}", 0, 0)
    }
    if op == "deliver" {
        report = ormsearch.drain(visible, public.index, public.columns, 10)?
        return success(text(report.pending))
    }
    if op == "expose" { public.columns = "id,title,size,EMBEDDING" }
    if op == "late" { orm.begin(path)? }
    if op == "semantic" || op == "refresh" {
        ormSearchProfile.watchEmbeddings(visible, semantic)?
    } else if op == "counter" || op == "body" || op == "unmarked" {
        ormSearchProfile.watchBoth(books, public, semantic)?
    } else if op == "keywords" || op == "conflict" || op == "forget" {
        ormSearchProfile.watch(visible, public)?
        ormSearchProfile.watch(visible, public)?
        if op == "conflict" { ormSearchProfile.watch(books, public)? }
        if op == "forget" { ormSearchProfile.forget(path, "books")? }
    } else {
        ormSearchProfile.watchBoth(visible, public, semantic)?
    }
    one = orm.where(books, "id", "1")
    if op == "outer" || op == "rollback" {
        orm.observe(path, "books")?
        orm.begin(path)?
        orm.insert(path, "books", "{\"title\":\"Draft\"}")?
        orm.begin(path)?
        orm.insert(path, "books", "{\"title\":\"Discard\"}")?
        orm.rollback(path)?
        orm.update(one, "{\"title\":\"Published\"}")?
        if op == "outer" { orm.commit(path)? } else { orm.rollback(path)? }
        return orm.events(path)
    }
    if op == "unmarked" { return orm.update(one, "{\"private\":\"local\"}") }
    if op == "counter" { return orm.increment(one, "size", i64(1)) }
    if op == "body" { return orm.update(one, "{\"body\":\"A chapter\"}") }
    if op == "visible" { return orm.update(one, "{\"visible\":0}") }
    if op == "delete" { return orm.delete(one) }
    if op == "bulk" { return orm.update(visible, "{\"title\":\"Bulk\"}") }
    if op == "rename" { return orm.update(one, "{\"id\":2}") }
    if op == "alias" { return orm.update(orm.where(books, "id", "01"), "{\"size\":5}") }
    if op == "delete-alias" { return orm.delete(orm.where(books, "id", "01")) }
    if op == "related" {
        return orm.createRelated(path, "books", "size", "{\"id\":17}", "{\"title\":\"Chapter\"}")
    }
    if op == "bad-encoder" || op == "refresh" {
        testing.preventStrayRequests()?
        testing.embedding("[0,1]")?
        provider = "openai"
        if op == "bad-encoder" { provider = "unexpected" }
        report = ormSearchProfile.refresh(visible, semantic, 5, provider, "demo")?
        testing.assertCount("ai", "POST", 1)?
        if report.succeeded != 1 { return failure("Expected one refresh") }
        testing.embedding("[0,1]")?
        return ormSearchProfile.nearest(visible, semantic, "Read", "id, title",
            ormVector.Options(5, 10, 0.4), provider, "demo")
    }
    return orm.insert(path, "books", "{\"title\":\"Novel\"}")
}

fn main() {
    print(run(arg(1), arg(2), arg(3))?)
}
'''


class Settings(search.Fixture):
    do_PATCH = search.Fixture.handle_api


class SearchProfiles(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        SCRATCH.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(prefix="search-profiles-", dir=SCRATCH)
        cls.addClassCleanup(tmp.cleanup)
        cls.base = Path(tmp.name)
        cls.exe = cls.base / "client"
        for module in ("db", "orm", "ormVector", "ormsearch", "searchOutbox", "ormSearchProfile", "ormSearchQuery",
                       "ormSemantic", "strings", "support", "testing", "embeddings", "ai", "aiProviders",
                       "services", "httpClient"):
            shutil.copyfile(HERE / f"starter/{module}.vel", cls.base / f"{module}.vel")
        (cls.base / "main.vel").write_text(SOURCE)
        compile_app(cls.base, cls.exe)
        server = cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Settings)
        cls.addClassCleanup(server.server_close)
        Thread(target=server.serve_forever, daemon=True).start()
        cls.addClassCleanup(server.shutdown)
        cls.env = {"HOME": tmp.name, "TMPDIR": tmp.name, "PATH": os.environ["PATH"],
                   "VELA_ENV": "testing", "VELA_MEILI_ENDPOINT": f"http://127.0.0.1:{server.server_port}",
                   "VELA_MEILI_SEARCH_KEY": search.READ, "VELA_MEILI_API_KEY": search.ADMIN}

    def setUp(self):
        self.server.calls = []
        self.path = self.base / (self._testMethodName + ".sqlite")
        self.db = sqlite3.connect(self.path, isolation_level=None)
        self.addCleanup(self.db.close)
        self.db.execute("""CREATE TABLE books (id INTEGER PRIMARY KEY, title TEXT, visible INTEGER DEFAULT 1,
                         size INTEGER DEFAULT 0, body TEXT, private TEXT DEFAULT 'never-index', embedding TEXT)""")
        self.client("install")

    def client(self, op, **options):
        return search.Search.invoke(self, op, str(self.path), **options)

    def queued(self):
        return self.db.execute("SELECT doc_id, failures FROM _vx_search_outbox ORDER BY doc_id").fetchall()

    def test_auto_capture_in_nested_transactions_preserves_observers(self):
        self.assertEqual(self.client("rollback"), [])
        self.assertEqual(self.queued(), [])
        events = self.client("outer")
        self.assertEqual([item["event"] for item in events], ["created", "updated"])
        self.assertEqual(self.db.execute("SELECT title FROM books").fetchall(), [("Published",)])
        self.assertEqual(self.queued(), [("1", 0), ("1", 0)])
        self.assertEqual(self.server.calls, [])
        self.assertEqual(self.client("deliver"), 1)
        self.assertEqual(self.server.calls, [("POST", "/indexes/books/documents?primaryKey=id",
                                              [{"id": 1, "title": "Published", "size": 0}])])

    def test_skipped_outbox_write_aborts_the_whole_model_save(self):
        self.db.execute("""CREATE TRIGGER skip BEFORE INSERT ON _vx_search_outbox
                         WHEN (SELECT count(*) FROM _vx_search_outbox) = 1 BEGIN SELECT RAISE(IGNORE); END""")
        self.client("insert", ok=False)
        self.assertEqual(self.queued(), [])
        self.assertEqual(self.db.execute("SELECT * FROM books").fetchall(), [])

    def test_embedded_refresh_is_explicit_and_never_queues_itself(self):
        self.assertEqual(self.client("semantic"), 1)
        self.assertEqual(self.queued(), [("1", 0)])
        self.client("bad-encoder", ok=False)
        self.assertEqual(self.queued(), [("1", 0)])
        self.assertEqual(self.client("refresh"), [{"score": 1, "row": {"id": 1, "title": "Novel"}}])
        self.assertEqual(self.queued(), [])
        self.assertEqual(self.db.execute("SELECT embedding FROM books").fetchall(), [("[0,1]",)])

    def test_hidden_and_deleted_rows_produce_removals(self):
        self.assertEqual(self.client("keywords"), 1)
        self.assertEqual(self.client("visible"), 1)
        self.assertEqual(self.client("deliver"), 1)
        self.assertEqual(self.client("delete"), 1)
        self.assertEqual(self.client("deliver"), 1)
        self.assertEqual(self.client("delete"), 0)
        self.assertEqual(self.server.calls, [("DELETE", "/indexes/books/documents/1", None)] * 2)

    def test_unfiltered_profiles_only_reindex_changed_fields(self):
        self.db.execute("INSERT INTO books(title) VALUES ('One')")
        self.assertEqual(self.client("unmarked"), 1)
        self.assertEqual(self.queued(), [])
        self.assertEqual(self.client("counter"), 1)
        self.assertEqual(self.queued(), [("1", 0)])
        self.assertEqual(self.client("body"), 1)
        self.assertEqual(self.queued(), [("1", 0), ("1", 0)])

    def test_bulk_writes_are_explicit_and_registrations_can_be_removed(self):
        self.assertEqual(self.client("forget"), 1)
        self.assertEqual(self.client("bulk"), 1)
        self.assertEqual(self.queued(), [])
        self.assertEqual(self.client("related"), 1)
        self.assertEqual(self.queued(), [("2", 0), ("2", 0)])

    def test_ambiguous_registrations_and_noncanonical_writes_are_rejected(self):
        self.db.execute("INSERT INTO books(title) VALUES ('One')")
        for op in ("alias", "delete-alias", "rename", "conflict", "late", "expose"):
            with self.subTest(op=op):
                self.client(op, ok=False)
        self.assertEqual(self.queued(), [])
        self.assertEqual(self.db.execute("SELECT id, size FROM books").fetchall(), [(1, 0)])

    def test_settings_validate_public_columns_and_return_a_redacted_task(self):
        for op in ("private", "wildcard", "bad-sort", "unsafe"):
            self.client(op, ok=False)
        self.client("configure", ok=False, VELA_SEARCH_PROVIDER="typesense")
        self.assertEqual(self.server.calls, [])
        self.assertEqual(self.client("configure"), {"taskUid": 16, "status": "enqueued", "indexUid": "books"})
        self.assertEqual(self.server.calls, [("PATCH", "/indexes/books/settings", {
            "searchableAttributes": ["title"], "filterableAttributes": ["size", "id"],
            "sortableAttributes": ["size", "id"]})])
