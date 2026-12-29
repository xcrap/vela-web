"""Compiled template filters, script-safe JSON, comments and raw blocks."""

import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from build import HERE, SCRATCH, compile_app


MAIN = '''import template

fn main() {
    result = template.render(arg(1), arg(2))
    if result.ok { print("ok " + result.value) }
    else { print("error " + result.error) }
}
'''

ESCAPE = "\\" + "u"
SEPARATORS = chr(0x2028) + chr(0x2029)


def escaped(code):
    return ESCAPE + code


class ViewFilters(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        SCRATCH.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(prefix="filters-", dir=SCRATCH)
        cls.addClassCleanup(tmp.cleanup)
        cls.app = app = Path(tmp.name)
        for module in ("template.vel", "fields.vel"):
            shutil.copyfile(HERE / "starter" / module, app / module)
        (app / "views").mkdir()
        (app / "main.vel").write_text(MAIN)
        compile_app(app, app / "server")

    def render(self, source, data, error=False):
        document = json.dumps(data, ensure_ascii=False)
        result = subprocess.check_output([self.app / "server", source, document], cwd=self.app,
                                         text=True, timeout=10)
        self.assertTrue(result.startswith("error " if error else "ok "), (source, result))
        return result[:-1].partition(" ")[2]

    def test_case_trim_and_escaping(self):
        data = {"name": "  ada lovelace-king  ", "shout": "ÉCOLE Big", "tag": "<b>&{{title}}"}
        for source, expected in (("{{name|trim|upper}}", "ADA LOVELACE-KING"),
                                 ("{{name|trim|title}}", "Ada Lovelace-King"),
                                 ("{{name|trim|capitalize}}", "Ada lovelace-king"),
                                 ("{{shout|lower}}", "École big"),
                                 ("{{shout|title}}", "École Big"),
                                 ("{{tag|upper}}", "&lt;B&gt;&amp;{{TITLE}}"),
                                 ("[{{name}}]", "[  ada lovelace-king  ]")):
            with self.subTest(source=source):
                self.assertEqual(self.render(source, data), expected)

    def test_length_and_loop_scope(self):
        data = {"items": [1, [2, 3], {"a": "]"}], "obj": {"a": 1, "b": [1, {"c": 2}]},
                "word": "🪸ab", "empty": [], "words": ["ab", "🪸"]}
        for source, expected in (("{{items|length}}", "3"), ("{{obj|length}}", "2"),
                                 ("{{word|length}}", "3"), ("{{empty|length}}", "0"),
                                 ("{{#items}}{{@iteration}}/{{@root.items|length}} {{/items}}", "1/3 2/3 3/3 "),
                                 ("{{#words}}{{.|length}}{{.|upper}}{{^@last}},{{/@last}}{{/words}}", "2AB,1🪸")):
            with self.subTest(source=source):
                self.assertEqual(self.render(source, data), expected)

    def test_default_only_replaces_missing_null_or_empty(self):
        data = {"nick": None, "blank": "", "zero": 0, "off": False, "user": {}}
        for source, expected in (("{{nick|default:Guest}}", "Guest"), ("{{blank|default:Guest}}", "Guest"),
                                 ("{{missing|default:Guest user}}", "Guest user"),
                                 ("{{user.name|default:<anon>}}", "&lt;anon&gt;"),
                                 ("{{zero|default:x}}", "0"), ("{{off|default:x}}", "false"),
                                 ("[{{missing|default:}}]", "[]"), ("{{missing|default:ada|upper}}", "ADA")):
            with self.subTest(source=source):
                self.assertEqual(self.render(source, data), expected)
        for source in ("{{missing}}", "{{missing|upper}}", "{{missing|upper|default:x}}",
                       "{{user..name|default:x}}", "{{@index|default:x}}", "{{missing|json}}"):
            with self.subTest(source=source):
                self.render(source, data, error=True)

    def test_json_is_safe_inside_scripts(self):
        payload = {"html": "</script><img src=x onerror=alert(1)>", "amp": "a&b'c", "line": "x" + SEPARATORS}
        data = {"payload": payload, "name": ' Ana "<b>"\\ ', "tab": "a\tb"}
        script = self.render("{{payload|json}}", data)
        self.assertEqual(json.loads(script), payload)
        for unsafe in ("<", ">", "&", "'", chr(0x2028), chr(0x2029)):
            self.assertNotIn(unsafe, script)
        quoted = self.render("{{name|trim|json}}", data)
        self.assertEqual(quoted, '"Ana \\"' + escaped("003cb") + escaped("003e") + '\\"\\\\"')
        self.assertEqual(json.loads(quoted), 'Ana "<b>"\\')
        self.assertEqual(self.render("{{tab|upper|json}}", data), '"A' + escaped("0009") + 'B"')
        self.assertEqual(self.render("{{missing|default:<x>|json}}", data),
                         '"' + escaped("003cx") + escaped("003e") + '"')
        self.assertEqual(self.render("{{payload.amp|json}}", data),
                         '"a' + escaped("0026b") + escaped("0027c") + '"')
        self.assertEqual(self.render("{{payload.line|json}}", data),
                         '"x' + escaped("2028") + escaped("2029") + '"')
        self.render("{{name|json|upper}}", data, error=True)

    def test_url_and_line_breaks(self):
        data = {"q": "a b&c/é~", "note": "<i>\nx"}
        self.assertEqual(self.render('<a href="/s?q={{q|url}}">', data), '<a href="/s?q=a%20b%26c%2F%C3%A9~">')
        self.assertEqual(self.render("{{note|nl2br}}", data), "&lt;i&gt;<br>\nx")
        self.render("{{note|nl2br|upper}}", data, error=True)

    def test_comments_and_raw_blocks(self):
        data = {"title": "<T>", "on": True}
        self.assertEqual(self.render("a{{! a private note }}b", data), "ab")
        self.assertEqual(self.render("{{%raw}}{{title}} {{#x}}{{/y}}{{%endraw}}|{{title}}", data),
                         "{{title}} {{#x}}{{/y}}|&lt;T&gt;")
        source = "{{?on}}{{%raw}}{{/on}}{{%endraw}}!{{:else}}{{%raw}}{{:else}}{{%endraw}}{{/on}}"
        self.assertEqual(self.render(source, data), "{{/on}}!")
        for source in ("{{%raw}}open", "{{%verbatim}}x{{%endraw}}", "{{%endraw}}", "{{?on}}{{%raw}}{{/on}}"):
            with self.subTest(source=source):
                self.render(source, data, error=True)

    def test_invalid_filters_are_rejected(self):
        data = {"title": "Notes", "items": [1]}
        for source in ("{{title|bogus}}", "{{title|}}", "{{title||upper}}", "{{title|upper:x}}",
                       "{{title|default}}", "{{title|raw}}", "{{title | upper}}", "{{items|upper}}",
                       "{{items|json|length}}", "{{?title|length>1}}x{{/title|length}}"):
            with self.subTest(source=source):
                self.render(source, data, error=True)


if __name__ == "__main__":
    unittest.main()
