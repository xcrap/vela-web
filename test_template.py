"""Use the compiled Vela renderer on trusted fixtures, with no public render route."""

import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from build import HERE, SCRATCH, compile_app


MAIN = '''import template
import i18n

fn run() -> Result {
    if arg(1) == "translate" { return i18n.translateWithFallback(arg(2), arg(3), arg(4)) }
    if arg(1) == "plural" { return i18n.pluralWithFallback(arg(2), "mail", 0, arg(3), arg(4)) }
    if arg(1) == "exact" { return i18n.pluralMessage(arg(2), "mail", 2, arg(3)) }
    return template.render(arg(2), arg(3))
}

fn main() {
    result = run()
    if result.ok { print("ok " + result.value) }
    else { print("error " + result.error) }
}
'''


class Template(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        SCRATCH.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(prefix="template-", dir=SCRATCH)
        cls.addClassCleanup(tmp.cleanup)
        cls.app = app = Path(tmp.name)
        for module in ("template.vel", "fields.vel", "i18n.vel"):
            shutil.copyfile(HERE / "starter" / module, app / module)
        (app / "views").mkdir()
        (app / "views/tag.html").write_text("{{+chip}}{{.}}{{/chip}}")
        (app / "views/chip.html").write_text("<b>{{@root.title}}/{{@parent.name}}/{{@iteration}}={{@content}}</b>")
        (app / "lang").mkdir()
        catalogs = {
            "en": {"title": "Title", "mail.other": "{{count}} messages"},
            "pt": {"title": "Título", "mail.one": "{{user.name}} tem {{count}} mensagens",
                   "mail.other": "Plural {{count}}"},
            "pt-BR": {"heading": "Caixa", "mail.2": "<b>{{user.name}}</b> tem duas mensagens"},
            "pt-BR-special": {"heading": "Entrada"},
            "ar": {"mail.other": "Generic {{count}}"},
        }
        for name, catalog in catalogs.items():
            (app / "lang" / (name + ".json")).write_text(json.dumps(catalog))
        (app / "main.vel").write_text(MAIN)
        compile_app(app, app / "server")

    def call(self, *args, error=False):
        result = subprocess.check_output([self.app / "server", *args], cwd=self.app, text=True, timeout=10)
        self.assertTrue(result.startswith("error " if error else "ok "), result)
        return result.rstrip("\n").partition(" ")[2]

    def render(self, source, data, error=False):
        return self.call("render", source, json.dumps(data), error=error)

    def test_scoped_nested_arrays_and_empty_branch(self):
        source = ("{{#groups}}{{?@first}}[{{/@first}}{{@index}}:"
                  "{{#tags}}{{>tag}}{{^@last}},{{/@last}}{{:else}}no {{name}}{{/tags}}"
                  "{{?@last}}]{{:else}};{{/@last}}{{:else}}{{title}} is empty{{/groups}}")
        data = {"title": "A&B", "groups": [{"name": "a", "tags": ["<x>", "{{title}}"]},
                                           {"name": "b", "tags": []}]}
        self.assertEqual(self.render(source, data),
                         "[0:<b>A&amp;B/a/1=&lt;x&gt;</b>,<b>A&amp;B/a/2={{title}}</b>;1:no b]")
        self.assertEqual(self.render(source, dict(data, groups=[])), "A&amp;B is empty")

    def test_scalar_values_keep_their_types(self):
        source = "{{#items}}{{?.}}T{{:else}}F{{/.}}={{.}};{{/items}}"
        values = [0, "0", False, "false", None, "", "🪸", "A\nB"]
        self.assertEqual(self.render(source, {"items": values}), "F=0;T=0;F=false;T=false;F=null;F=;T=🪸;T=A\nB;")
        self.render("{{#items}}{{name}}{{/items}}", {"items": ['{"name":"not an object"}']}, error=True)

    def test_comparisons_and_lazy_branches(self):
        data = {"user": {"role": "reader"}, "count": 12}
        source = "{{?user.role!=owner}}{{?count>=12}}ok{{:else}}{{missing}}{{/count}}{{:else}}{{>absent}}{{/user.role}}"
        self.assertEqual(self.render(source, data), "ok")
        for expression, expected in (("=12", "yes"), ("!=12", "no"), (">2", "yes"), (">12", "no"),
                                     ("<12", "no"), ("<=12", "yes"), ("<18446744073709551615", "yes")):
            with self.subTest(expression=expression):
                self.assertEqual(self.render("{{?count" + expression + "}}yes{{:else}}no{{/count}}", data), expected)
        self.assertEqual(self.render("{{^count<2}}many{{:else}}few{{/count}}", data), "many")

    def test_malformed_expressions_and_mismatched_sections(self):
        for source in ("{{:else}}", "{{@index}}", "{{@parent.name}}", "{{?n}}a{{:else}}b{{:else}}c{{/n}}",
                       "{{?n<bad}}{{/n}}", "{{?n>18446744073709551616}}{{/n}}", "{{?n!bad}}{{/n}}",
                       "{{?n}}{{:else}}{{?n}}{{/wrong}}{{/n}}", "{{#n}}{{.}}{{/n}}", "{{?n}}" * 17 + "{{/n}}" * 17):
            with self.subTest(source=source):
                self.render(source, {"n": 2}, error=True)
        self.assertEqual(self.render("{{?n}}" * 16 + "ok" + "{{/n}}" * 16, {"n": 1}), "ok")

    def test_catalog_parents_and_explicit_fallback(self):
        self.assertEqual(self.call("translate", "pt-BR-special", "heading", "en"), "Entrada")
        self.assertEqual(self.call("translate", "pt-BR-east", "heading", "en"), "Caixa")
        self.assertEqual(self.call("translate", "pt-BR-east", "title", "en"), "Título")
        self.assertEqual(self.call("translate", "de", "title", "pt_AO"), "Título")
        for locale in ("", "en-", "pt__BR", "../pt", "pt/BR"):
            self.call("translate", locale, "title", "en", error=True)
            self.call("translate", "en", "title", locale, error=True)
        self.call("translate", "de", "missing", "pt", error=True)

    def test_plural_fields_and_language_specific_fallback(self):
        fields = json.dumps({"user": {"name": "<Ana>{{count}}"}})
        self.assertEqual(self.call("plural", "pt-BR", fields, "en"), "&lt;Ana&gt;{{count}} tem 0 mensagens")
        self.assertEqual(self.call("plural", "pt-BR-special", fields, "en"), "&lt;Ana&gt;{{count}} tem 0 mensagens")
        self.assertEqual(self.call("plural", "de", fields, "pt_BR"), "&lt;Ana&gt;{{count}} tem 0 mensagens")
        self.assertEqual(self.call("plural", "ar", fields, "en"), "Generic 0")
        self.assertEqual(self.call("plural", "fr", " {  } ", "en"), "0 messages")
        self.assertEqual(self.call("exact", "pt-BR", fields), "<b>&lt;Ana&gt;{{count}}</b> tem duas mensagens")
        for invalid in ("[]", "false", "{", '{"count":99}'):
            self.call("plural", "en", invalid, "en", error=True)
