"""Form selection, nested rules, early preflight, deferred props and SSR fallback."""

from http.cookies import SimpleCookie
import json
from pathlib import Path
import shutil
import tempfile
import unittest

from build import HERE, SCRATCH, compile_app
from checks import request
from migrations import migrate
from transport import local_server


EXTRA = r'''
    if request.path == "/form" {
        f = forms.start(request.body)
        f = forms.field(f, "mode", "required|in:ship,pickup")
        f = forms.field(f, "address", "required_if:mode,ship|string")
        f = forms.field(f, "users", "required|array|between:1,8")
        f = forms.field(f, "users.*.email", "trim|lower|bail|required|email")
        f = forms.field(f, "members", "sometimes|array|distinct")
        f = forms.field(f, "start", "required|date")
        f = forms.field(f, "end", "required|date|after:start")
        f = forms.field(f, "age", "required|integer|between:18,80")
        f = forms.field(f, "website", "nullable|url")
        f = forms.field(f, "terms", "required|accepted")
        f = forms.field(f, "password", "sometimes|password|confirmed")
        f = forms.field(f, "location", "sometimes|ip")
        f = forms.field(f, "account", "prohibited")
        report = forms.report(f)
        if !report.ok { return web.error(500, report.error) }
        return web.data(200, report.value)
    }
    if request.path == "/meta" {
        options = meta()
        if !options.ok { return web.error(500, options.error) }
        entries = "{\"feed\":{\"data\":[1,2]}}"
        if inertia.requested("Dashboard", "total") { entries = "{\"total\":2}" }
        return inertia.page("Dashboard", entries, "en", "Today", "Recent posts")
    }
    if request.path == "/record" {
        q = orm.where(orm.table(request.database, "notes"), "id", web.query("id"))
        exists = forms.record(q, true)
        unique = forms.record(q, false)
        if !exists.ok && unique.ok { return web.error(404, "Missing") }
        if exists.ok && !unique.ok { return web.noContent() }
        return web.error(500, "Unexpected record check")
    }
'''
META = r'''
fn meta() -> Result {
    inertia.share("locale", "\"pt\"")?
    inertia.flash("notice", "\"Ready\"")?
    inertia.deferred("total", "reports")?
    inertia.encryptHistory()?
    inertia.clearHistory()?
    return inertia.scroll("feed", "{\"pageName\":\"page\",\"previousPage\":null,\"nextPage\":2,\"currentPage\":1}")
}
'''


class Forms(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        SCRATCH.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(prefix="validate-", dir=SCRATCH)
        cls.addClassCleanup(tmp.cleanup)
        cls.app = Path(tmp.name) / "notes"
        shutil.copytree(HERE / "starter", cls.app, ignore=shutil.ignore_patterns("storage"))
        main = cls.app / "main.vel"
        main.write_text("import forms\nimport orm\n" + main.read_text().replace(
            "    r = router.start(request)", EXTRA + "\n    r = router.start(request)") + META)
        assets = cls.app / "public/assets"
        assets.mkdir(parents=True)
        (assets / "app.js").write_text("console.log('example')")
        db = cls.app / "app.sqlite3"
        migrate(cls.app, db)
        program = cls.app / "server"
        compile_app(cls.app, program)
        host = local_server(cls.app, program, db, isolated=True)
        cls.address = host.__enter__()
        cls.addClassCleanup(host.__exit__, None, None, None)

    def visit(self, path, status, body=None, headers=None):
        reply, text = request(self.address, SimpleCookie(), "GET" if body is None else "POST",
                              path, body=body, headers=headers)
        self.assertEqual(reply.status, status, text[:200])
        return reply.headers, json.loads(text or "{}")

    def test_preflight_has_no_side_effects(self):
        headers = {"Precognition": "true", "Precognition-Validate-Only": "title"}
        _, errors = self.visit("/api/notes", 422, {"title": ""}, headers)
        self.assertIn("title", errors["errors"])
        reply, _ = self.visit("/api/notes", 204, {"title": "Valid but not saved"}, headers)
        self.assertEqual(reply["Precognition-Success"], "true")
        self.assertEqual(len(self.visit("/api/notes", 200)[1]), 2)
        self.visit("/auth/login", 400, {}, headers)

    def test_nested_conditional_types_and_transforms(self):
        data = {"mode": "pickup", "users": [{"email": "  A@Example.Test   ", "secret": "hidden"}],
                "terms": True, "start": "2024-02-29", "end": "2024-03-01", "age": 20, "website": None}
        _, reply = self.visit("/form", 200, data)
        self.assertEqual(reply["errors"], {})
        self.assertEqual(reply["values"]["users.0.email"], "a@example.test")
        self.assertNotIn("hidden", json.dumps(reply))
        data.update(mode="ship", users=[{"email": "not-email"}, {}], terms=False, age=True, account="admin",
                    start="2025-02-29", website="ftp://internal", location="unknown", members=["a","a"],
                    password="unconfirmed password")
        _, reply = self.visit("/form", 200, data)
        self.assertEqual(reply["values"], {})
        self.assertEqual(set(reply["errors"]), {"address", "users.0.email", "users.1.email", "terms", "age",
                         "website", "start", "end", "password", "account", "members", "location"})
        self.visit("/record?id=1", 204)
        self.visit("/record?id=312", 404)

    def test_deferred_props_flash_scroll_reset_and_history(self):
        headers = {"X-Inertia": "true"}
        _, page = self.visit("/meta", 200, headers=headers)
        self.assertEqual(page["deferredProps"], {"reports": ["total"]})
        self.assertTrue(page["encryptHistory"] and page["clearHistory"])
        self.assertEqual(page["props"]["locale"], "pt")
        self.assertEqual(page["flash"]["notice"], "Ready")
        self.assertEqual(page["mergeProps"], ["feed.data"])
        headers.update({"X-Inertia-Partial-Component": "Dashboard", "X-Inertia-Partial-Data": "total"})
        _, page = self.visit("/meta", 200, headers=headers)
        self.assertEqual(page["props"], {"total": 2, "errors": {}})
        self.assertNotIn("deferredProps", page)
        headers.update({"X-Inertia-Partial-Data": "feed", "X-Inertia-Reset": "feed"})
        _, page = self.visit("/meta", 200, headers=headers)
        self.assertNotIn("mergeProps", page)
        self.assertTrue(page["scrollProps"]["feed"]["reset"])
