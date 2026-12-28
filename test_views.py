"""Layouts separate trusted template syntax from text returned by controllers."""

from http.cookies import SimpleCookie
from pathlib import Path
import shutil
import tempfile
import unittest

from build import HERE, SCRATCH, compile_app
from checks import request
from transport import local_server


class Views(unittest.TestCase):
    def test_layout_include_and_plural(self):
        SCRATCH.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(prefix="views-", dir=SCRATCH)
        self.addCleanup(tmp.cleanup)
        app = Path(tmp.name) / "app"
        shutil.copytree(HERE / "starter", app, ignore=shutil.ignore_patterns("storage"))
        (app / "views/frame.html").write_text("<article>{{title}}{{@content}}</article>")
        (app / "views/body.html").write_text("<p>{{>text}}</p>")
        (app / "views/text.html").write_text("{{label}}")
        (app / "views/card.html").write_text("<aside>{{user.name}}{{@content}}</aside>")
        (app / "views/profile.html").write_text("{{+card}}{{?user.role=owner}}{{label}}{{/user.role}}{{/card}}")
        (app / "views/bad.html").write_text("{{+card}}{{user..name}}{{/card}}")
        (app / "lang/pt-PT.json").write_text('{"greeting":"Olá {{user.name}}"}')
        (app / "lang/ar.json").write_text('{"rows.few":"few","rows.many":"many","rows.two":"two","rows.zero":"zero","rows.other":"other"}')
        (app / "views/cycle.html").write_text("{{>cycle}}")
        (app / "main.vel").write_text(r'''import head
import i18n
import web
import template
fn main() {
    r = web.request()
    if r.path == "/metadata" {
        head.meta("og:title", "Default")?
        head.social("Joe's <title>", "Archive")?
        head.link("canonical", "/notes?a=1&b=2")?
        head.structured("post", "{\"name\":\"</script><img>\"}")?
        invalid = head.link("icon", "javascript:alert(1)")
        if invalid.ok { fail("Unexpected link") }
        web.send(web.html(200, head.render("Title", "Text")))
        return
    }
    if r.path == "/regions" {
        value = i18n.message("pt-PT", "greeting", r.body)? + ", " + i18n.translate("pt-PT", "board.title")?
        value = value + ", " + i18n.plural("pt_BR", "notes", 4)? + ", " + i18n.plural("ar-SA", "notes", 5)?
        value = value + ", " + i18n.plural("ar", "rows", 0)? + ", " + i18n.plural("ar", "rows", 2)?
        value = value + ", " + i18n.plural("ar", "rows", 103)? + ", " + i18n.plural("ar", "rows", 11)?
        value = value + ", " + i18n.plural("ar", "rows", 102)?
        if i18n.category("pt-BR", 0) != "one" || i18n.category("pl", 12) != "many" { fail("unexpected plural") }
        invalid = i18n.translate("../pt", "board.title")
        if invalid.ok { fail("locale traversal") }
        web.send(web.html(200, value))
        return
    }
    if r.path == "/plural" {
        value = i18n.plural("pt", "notes", 0)? + ", " + i18n.plural("pt", "notes", 1)?
        value = value + ", " + i18n.plural("pt", "notes", 23)? + ", " + i18n.plural("de", "notes", 2)?
        web.send(web.html(200, value))
        return
    }
    page = template.layout("frame", web.query("name"), r.body)
    if !page.ok { web.send(web.error(422, "Invalid template")) }
    else { web.send(web.html(200, page.value)) }
}
''')
        compile_app(app, app / "server")
        with local_server(app, app / "server", app / "db", isolated=True) as host:
            payload = {"title": "Notes", "label": "<b>{{title}}</b>"}
            def post(name):
                return request(host, SimpleCookie(), "POST", "/?name=" + name, body=payload)
            reply, text = post("body")
            self.assertEqual(reply.status, 200)
            self.assertEqual(text, "<article>Notes<p>&lt;b&gt;{{title}}&lt;/b&gt;</p></article>")
            payload["user"] = {"name": "<Test>", "role": "owner"}
            self.assertIn("<aside>&lt;Test&gt;&lt;b&gt;{{title}}&lt;/b&gt;</aside>", post("profile")[1])
            payload["user"]["role"] = "reader"
            self.assertIn("<aside>&lt;Test&gt;</aside>", post("profile")[1])
            self.assertEqual(post("bad")[0].status, 422)
            self.assertEqual(post("cycle")[0].status, 422)
            self.assertEqual(post("..")[0].status, 422)
            _, regions = request(host, SimpleCookie(), "POST", "/regions", body=payload)
            self.assertEqual(regions, "Olá &lt;Test&gt;, Notas de campo, 4 notas, 5 notes, zero, two, few, many, other")
            _, text = request(host, SimpleCookie(), "GET", "/plural")
            _, tags = request(host, SimpleCookie(), "GET", "/metadata")
            self.assertNotIn("Default", tags)
            self.assertIn("property='og:title'", tags)
            self.assertIn("a=1&amp;b=2", tags)
            self.assertIn(r"\u003c/script>", tags)
            self.assertNotIn("<img>", tags)
            self.assertEqual(text, "Sem notas, Uma nota, 23 notas, 2 notes")
