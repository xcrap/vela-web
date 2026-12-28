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
            self.assertEqual(post("cycle")[0].status, 422)
            self.assertEqual(post("..")[0].status, 422)
            _, text = request(host, SimpleCookie(), "GET", "/plural")
            _, tags = request(host, SimpleCookie(), "GET", "/metadata")
            self.assertNotIn("Default", tags)
            self.assertIn("property='og:title'", tags)
            self.assertIn("a=1&amp;b=2", tags)
            self.assertIn(r"\u003c/script>", tags)
            self.assertNotIn("<img>", tags)
            self.assertEqual(text, "Sem notas, Uma nota, 23 notas, 2 notes")
