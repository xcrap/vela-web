"""Inertia prop options and layered head metadata through a compiled starter."""

from http.cookies import SimpleCookie
import json
from pathlib import Path
import re
import shutil
import tempfile
import unittest

from build import HERE, SCRATCH, compile_app
from checks import request
from migrations import migrate
from transport import local_server

ROUTE = '''    if request.path == "/props" { return propsPage() }
    r = router.get(r, "/ready")'''

PAGE = '''
fn propsSetup() -> Result {
    inertia.optional("audit")?
    inertia.always("user")?
    inertia.merge("feed")?
    inertia.matchOn("feed", "id")?
    inertia.deepMerge("settings")?
    inertia.prepend("alerts")?
    head.titleTemplate("%s · Notes & co")?
    head.defaults("Notes", "Field <notes>")?
    head.link("preconnect", "https://cdn.example.test")?
    head.link("preconnect", "https://fonts.example.test")?
    head.preload("font", "/fonts/a.woff2?v=1&x=2")?
    head.alternate("pt", "/props?lang=pt")?
    head.alternate("x-default", "/props")?
    head.meta("robots", "noindex")?
    if web.query("index") == "1" { head.forget("meta", "robots")? }
    return head.link("icon", "/favicon.ico")
}

fn propsPage() -> web.Response {
    setup = propsSetup()
    if !setup.ok { return web.error(500, setup.error) }
    bad = head.titleTemplate("no placeholder")
    if bad.ok { return web.error(500, "Template accepted") }
    script = head.preload("script", "//evil.example.test/a.js")
    if script.ok { return web.error(500, "Preload accepted") }
    audit = ""
    if inertia.requested("Props", "audit") { audit = ",\\"audit\\":\\"expensive\\"" }
    props = "{\\"user\\":\\"ada\\",\\"feed\\":[{\\"id\\":1}],\\"settings\\":{\\"a\\":1},\\"alerts\\":[]" + audit + "}"
    return inertia.page("Props", props, "en", web.query("title"), "")
}
'''


def fetch(address, path, **headers):
    reply, text = request(address, SimpleCookie(), "GET", path, headers=headers)
    if reply.status != 200:
        raise AssertionError(f"{path}: {reply.status} {text[:200]}")
    return reply.headers, text


class InertiaProps(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        SCRATCH.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(prefix="inertia-props-", dir=SCRATCH)
        cls.addClassCleanup(tmp.cleanup)
        base = Path(tmp.name)
        app = base / "notes"
        shutil.copytree(HERE / "starter", app, ignore=shutil.ignore_patterns("storage"))
        assets = app / "public" / "assets"
        assets.mkdir(parents=True, exist_ok=True)
        (assets / "app.js").write_text("console.log('props')")
        main = app / "main.vel"
        source = main.read_text()
        assert source.count('    r = router.get(r, "/ready")') == 1
        main.write_text("import head\n" + source.replace('    r = router.get(r, "/ready")', ROUTE) + PAGE,
                        encoding="utf-8")
        exe = base / "server"
        compile_app(app, exe)
        db = base / "app.sqlite3"
        migrate(app, db)
        host = local_server(app, exe, db, isolated=True)
        cls.address = host.__enter__()
        cls.addClassCleanup(host.__exit__, None, None, None)
        _, cls.page = fetch(cls.address, "/props")
        cls.data = json.loads(re.search("type='application/json'>(.*?)</script>", cls.page)[1])

    def partial(self, component="Props", **headers):
        sent = {"X-Inertia": "true", "X-Inertia-Version": self.data["version"],
                "X-Inertia-Partial-Component": component, **headers}
        reply, raw = fetch(self.address, "/props", **sent)
        self.assertEqual(reply["X-Inertia"], "true")
        return json.loads(raw)

    def test_full_visit_omits_optional_and_lists_merge_hints(self):
        self.assertEqual(set(self.data["props"]), {"user", "feed", "settings", "alerts", "errors"})
        self.assertEqual(self.data["mergeProps"], ["feed"])
        self.assertEqual(self.data["deepMergeProps"], ["settings"])
        self.assertEqual(self.data["prependProps"], ["alerts"])
        self.assertEqual(self.data["matchPropsOn"], ["feed.id"])

    def test_partial_reload_selects_optional_and_keeps_always(self):
        page = self.partial(**{"X-Inertia-Partial-Data": "audit"})
        self.assertEqual(page["props"], {"audit": "expensive", "user": "ada", "errors": {}})
        for key in ("mergeProps", "matchPropsOn", "deepMergeProps", "prependProps"):
            self.assertNotIn(key, page)

    def test_only_then_except_and_always_survives_except(self):
        page = self.partial(**{"X-Inertia-Partial-Data": "feed, settings",
                               "X-Inertia-Partial-Except": "settings"})
        self.assertEqual(set(page["props"]), {"feed", "user", "errors"})
        self.assertEqual(page["mergeProps"], ["feed"])
        self.assertNotIn("deepMergeProps", page)
        page = self.partial(**{"X-Inertia-Partial-Except": "user,alerts"})
        self.assertEqual(set(page["props"]), {"audit", "user", "feed", "settings", "errors"})

    def test_reset_drops_merge_and_match_hints(self):
        page = self.partial(**{"X-Inertia-Partial-Data": "feed,settings", "X-Inertia-Reset": "feed"})
        self.assertEqual(set(page["props"]), {"feed", "settings", "user", "errors"})
        self.assertNotIn("mergeProps", page)
        self.assertNotIn("matchPropsOn", page)
        self.assertEqual(page["deepMergeProps"], ["settings"])

    def test_other_component_is_a_full_visit(self):
        page = self.partial("Other", **{"X-Inertia-Partial-Data": "audit"})
        self.assertNotIn("audit", page["props"])
        self.assertEqual(set(page["props"]), {"user", "feed", "settings", "alerts", "errors"})

    def test_head_defaults_template_and_hints(self):
        head = self.page.split("</head>")[0]
        self.assertIn("<title>Notes · Notes &amp; co</title>", head)
        self.assertIn("<meta name='description' content='Field &lt;notes&gt;'>", head)
        self.assertNotIn("<notes>", head)
        self.assertIn("<link rel='preconnect' href='https://cdn.example.test'>", head)
        self.assertIn("<link rel='preconnect' href='https://fonts.example.test'>", head)
        self.assertIn("<link rel='preload' href='/fonts/a.woff2?v=1&amp;x=2' as='font' crossorigin>", head)
        self.assertIn("<link rel='alternate' hreflang='pt' href='/props?lang=pt'>", head)
        self.assertIn("<link rel='alternate' hreflang='x-default' href='/props'>", head)
        self.assertIn("<link rel='icon' href='/favicon.ico'>", head)
        self.assertIn("<meta name='robots' content='noindex'>", head)
        self.assertNotIn("evil.example.test", head)

    def test_page_title_and_removed_default(self):
        _, page = fetch(self.address, "/props?title=Board&index=1")
        head = page.split("</head>")[0]
        self.assertIn("<title>Board · Notes &amp; co</title>", head)
        self.assertNotIn("robots", head)
        self.assertIn("hreflang='pt'", head)


if __name__ == "__main__":
    unittest.main()
