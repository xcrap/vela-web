"""Deploy hosted search profiles through synthetic loopback TLS endpoints."""

from http.server import ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import tempfile
from threading import Thread
import unittest

from build import HERE, SCRATCH, compile_app
import test_orm_search_hosted as hosted
from test_auth import AuthHarness
from test_services_production import certificates


SETUP = "synthetic-setup-token"

SOURCE = r'''import ormSearchSetup
import ormSearchProfile
import ormsearch

fn run(op: string, index: string, value: string) -> Result {
    profile = ormSearchProfile.Profile(index, "id, title, summary, price, printed, note",
        "summary, title", "printed, price, id", "price,title")
    if op == "direct" { return ormsearch.ormSearchHosted(ormsearch.provider()?, "setup", index, value, 0, 0) }
    if op == "read" { return ormsearch.search(index, "title", 1) }
    if op == "write" { return ormsearch.delete(index, "1") }
    if op == "sort" { profile.sortable = value }
    if op == "search" { profile.searchable = value }
    if op == "filter" { profile.filterable = value }
    if op == "object" { profile.columns = profile.columns + ",objectID" }
    if op == "algolia" || (op != "typesense" && ormsearch.provider()? == "algolia") {
        return ormSearchSetup.algolia(profile)
    }
    integers = "price"
    if op == "integer" { integers = value }
    return ormSearchSetup.createTypesense(profile, integers, "printed")
}

fn main() {
    print(run(arg(1), arg(2), arg(3))?)
}
'''


class SetupFixture(hosted.Fixture):
    def algolia(self, body):
        if (self.headers.get("X-Algolia-Application-Id") != hosted.APP or
                self.headers.get("X-Algolia-API-Key") != SETUP or "X-TYPESENSE-API-KEY" in self.headers):
            return self.send(401, {"message": SETUP})
        self.send(self.server.status, self.server.reply)

    def typesense(self, body, lines):
        if self.headers.get("X-TYPESENSE-API-KEY") != SETUP or "X-Algolia-API-Key" in self.headers:
            return self.send(401, {"message": SETUP})
        self.send(self.server.status, self.server.reply)


def field(name, kind="string", *, index=True, facet=False, sort=False):
    return {"name": name, "type": kind, "optional": True, "index": index, "facet": facet, "sort": sort}


FIELDS = [field("title", sort=True), field("summary"), field("price", "int64", facet=True, sort=True),
          field("printed", "bool", facet=True), field("note", index=False)]


class SearchSetup(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        SCRATCH.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(prefix="search-setup-", dir=SCRATCH)
        cls.addClassCleanup(tmp.cleanup)
        cls.base = Path(tmp.name)
        cls.exe = cls.base / "client"
        for name in ("db", "orm", "ormVector", "ormsearch", "searchOutbox", "ormSearchProfile", "ormSearchQuery",
                     "ormSemantic", "ormSearchSetup", "strings", "support", "embeddings", "ai", "aiProviders",
                     "services", "httpClient"):
            shutil.copyfile(HERE / f"starter/{name}.vel", cls.base / f"{name}.vel")
        (cls.base / "main.vel").write_text(SOURCE)
        compile_app(cls.base, cls.exe)
        context = certificates(cls.base)
        server = cls.server = ThreadingHTTPServer(("127.0.0.1", 0), SetupFixture)
        cls.addClassCleanup(server.server_close)
        server.socket = context.wrap_socket(server.socket, server_side=True)
        Thread(target=server.serve_forever, daemon=True).start()
        cls.addClassCleanup(server.shutdown)
        cls.origin = f"https://127.0.0.1:{server.server_port}"
        cls.env = {"HOME": tmp.name, "TMPDIR": tmp.name, "PATH": os.environ["PATH"],
                   "VELA_ENV": "testing", "VELA_MEILI_API_KEY": hosted.MEILI}
        cls.providers = {}
        for provider in ("algolia", "typesense"):
            prefix = "VELA_" + provider.upper() + "_"
            cls.providers[provider] = {
                "VELA_SEARCH_PROVIDER": provider, prefix + "SETUP_KEY": SETUP,
                prefix + "CA": str(cls.base / "ca.pem"), prefix + "ENDPOINT": cls.origin,
                prefix + "INDEX_PREFIX": "staging_",
            }
        cls.providers["algolia"]["VELA_ALGOLIA_APP_ID"] = hosted.APP

    def setUp(self):
        self.server.calls = []
        self.server.status = 200
        self.server.reply = {"taskID": 42, "message": SETUP}

    def call(self, provider, op="", value="", **options):
        result = hosted.HostedSearch.invoke(self, provider, op or provider, value, **options)
        self.assertNotIn(SETUP, str(result))
        return result

    def test_algolia_settings_use_public_attributes_and_only_the_setup_key(self):
        self.assertEqual(self.call("algolia", VELA_ALGOLIA_WRITE_KEY=hosted.WRITE, VELA_ALGOLIA_SEARCH_KEY=hosted.READ),
                         {"indexUid": "books", "taskUid": 42, "status": "enqueued"})
        self.assertEqual(self.server.calls, [("PUT", "/1/indexes/staging_books/settings", {
            "searchableAttributes": ["summary", "title"],
            "attributesForFaceting": ["filterOnly(printed)", "filterOnly(price)"]})])

    def test_typesense_creates_a_prefixed_collection_and_checks_its_fields(self):
        self.server.status = 201
        self.server.reply = {"name": "staging_books", "fields": list(reversed(FIELDS)), "message": SETUP}
        self.assertEqual(self.call("typesense"), {"indexUid": "books", "status": "succeeded"})
        self.assertEqual(self.server.calls, [("POST", "/collections", {"name": "staging_books", "fields": FIELDS})])

    def test_typesense_never_replaces_or_retries_an_existing_collection(self):
        self.server.status = 409
        self.server.reply = {"message": SETUP}
        self.assertIn("409", self.call("typesense", ok=False))
        self.assertEqual(len(self.server.calls), 1)
        self.assertEqual(self.server.calls[0][:2], ("POST", "/collections"))

    def test_runtime_operations_and_setup_use_distinct_keys(self):
        for provider in self.providers:
            prefix = "VELA_" + provider.upper() + "_"
            for op in ("read", "write"):
                self.call(provider, op, ok=False)
            for key in (None, hosted.WRITE, hosted.READ):
                self.call(provider, ok=False, **{prefix + "SETUP_KEY": key, prefix + "WRITE_KEY": hosted.WRITE,
                                                 prefix + "SEARCH_KEY": hosted.READ})
        self.assertEqual(self.server.calls, [])

    def test_provider_tls_and_prefix_checks_precede_any_request(self):
        self.call("typesense", "algolia", ok=False)
        self.call("algolia", "typesense", ok=False)
        self.call("typesense", ok=False, VELA_TYPESENSE_ENDPOINT=self.origin.replace("https:", "http:"))
        self.call("algolia", ok=False, VELA_ALGOLIA_CA=None)
        self.call("algolia", ok=False, VELA_ALGOLIA_INDEX_PREFIX="../")
        self.call("typesense", ok=False, index="x" * 121)
        self.assertEqual(self.server.calls, [])

    def test_inconsistent_profile_and_untrusted_native_options_never_reach_provider(self):
        self.call("algolia", "object", ok=False)
        self.call("algolia", "filter", "private", ok=False)
        for key in ("id", "printed", "title", "unknown", "price,price"):
            self.call("typesense", "integer", key, ok=False)
        self.call("typesense", "sort", "id", ok=False)
        self.call("typesense", "search", "id", ok=False)
        for payload in ({"searchableAttributes": ["*"], "attributesForFaceting": []},
                        {"searchableAttributes": ["title"], "attributesForFaceting": [], "replicas": []}):
            self.call("algolia", "direct", json.dumps(payload), ok=False)
        for payload in ({"name": "unscoped", "fields": FIELDS}, {"fields": [field("id")]},
                        {"fields": [field(".*")]}, {"fields": [field("title"), field("title")]},
                        {"fields": [dict(field("title"), index=1)]}):
            self.call("typesense", "direct", json.dumps(payload), ok=False)
        self.assertEqual(self.server.calls, [])

    def test_rejects_bad_tasks_redirects_and_mismatched_collections(self):
        for code, reply in ((200, {"taskID": True}), (200, {"taskID": -1}),
                            (200, b'{"taskID":1,"taskID":2}'), (307, {"message": SETUP})):
            self.server.status, self.server.reply = code, reply
            self.call("algolia", ok=False)
        self.server.status = 201
        for name, fields in (("elsewhere", FIELDS), ("staging_books", FIELDS[:-1]),
                             ("staging_books", [field("title", "bool"), *FIELDS[1:]])):
            self.server.reply = {"name": name, "fields": fields}
            self.call("typesense", ok=False)
        self.assertEqual(len(self.server.calls), 7)


class SetupRequest(AuthHarness):
    source = r'''import ormSearchSetup
import ormSearchProfile
import web

fn main() {
    profile = ormSearchProfile.Profile("books", "id,title", "title", "", "")
    reply = ormSearchSetup.algolia(profile)
    if reply.ok { fail("Unexpected setup during a request") }
    web.send(web.error(403, reply.error))
}
'''

    def environment(self):
        return {**super().environment(), "VELA_SEARCH_PROVIDER": "algolia", "VELA_ALGOLIA_APP_ID": hosted.APP,
                "VELA_ALGOLIA_ENDPOINT": "https://127.0.0.1:1", "VELA_ALGOLIA_SETUP_KEY": SETUP}

    def test_setup_fails_in_an_active_handler(self):
        _, error = self.request(403, "/setup")
        self.assertEqual(error, {"error": "Invalid search setup operation"})
