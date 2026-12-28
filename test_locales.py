"""Locale fallback, negotiation, CLDR plurals, ranges and named substitution.

Each case runs the compiled starter module against synthetic catalogs.
"""

import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from build import HERE, SCRATCH, compile_app


MAIN = '''import fields
import i18n

fn number(index: u64) -> Result<u64> {
    return fields.unsigned(arg(index))
}

// Comma-separated counts in, comma-separated categories out.
fn categories(locale: string, counts: string) -> Result {
    found = ""
    start = 0
    i = 0
    while i <= counts.len {
        if i == counts.len || counts[i] == ',' {
            if found != "" { found = found + "," }
            found = found + i18n.category(locale, fields.unsigned(slice(counts, start, i)?)?)
            start = i + 1
        }
        i = i + 1
    }
    return success(found)
}

fn run() -> Result {
    command = arg(1)
    if command == "translate" { return i18n.translateWithFallback(arg(2), arg(3), arg(4)) }
    if command == "select" { return i18n.select(arg(2), arg(3), arg(4)) }
    if command == "negotiate" { return i18n.negotiate(arg(2), arg(3), arg(4)) }
    if command == "categories" { return categories(arg(2), arg(3)) }
    if command == "range-category" { return success(i18n.rangeCategory(arg(2), number(3)?, number(4)?)) }
    if command == "plural" { return i18n.pluralWithFallback(arg(2), arg(3), number(4)?, arg(5), arg(6)) }
    if command == "plural-text" { return i18n.pluralText(arg(2), arg(3), number(4)?, arg(5)) }
    if command == "range" {
        return i18n.pluralRangeWithFallback(arg(2), arg(3), number(4)?, number(5)?, arg(6), arg(7), arg(8) == "html")
    }
    if command == "range-short" { return i18n.pluralRange(arg(2), arg(3), number(4)?, number(5)?) }
    if command == "range-text" { return i18n.pluralRangeText(arg(2), arg(3), number(4)?, number(5)?, arg(6)) }
    if command == "format" { return i18n.format(arg(2), arg(3), arg(4)) }
    if command == "format-html" { return i18n.formatHtml(arg(2), arg(3), arg(4)) }
    if command == "format-fallback" { return i18n.formatWithFallback(arg(2), arg(3), arg(4), arg(5), arg(6) == "html") }
    if command == "message" { return i18n.message(arg(2), arg(3), arg(4)) }
    return failure("Unknown command " + command)
}

fn main() {
    result = run()
    if result.ok { print("ok " + result.value) }
    else { print("error " + result.error) }
}
'''

CATALOGS = {
    "en": {
        "title": "Title",
        "only.en": "English only",
        "empty": "",
        "greeting": "Hello {{name}}",
        "profile": "<b>{{user.name}}</b> has {{user.points}} points, admin {{user.admin}}",
        "hint": "Type \\{{name}} for {{name}}, \\\\{{name}}, {name}, \\} and C:\\temp",
        "legacy": "{{?vip}}VIP {{/vip}}{{name}}",
        "notes.0": "No notes",
        "notes.one": "{{count}} note",
        "notes.other": "{{count}} notes",
        "notes.range.one": "{{from}}–{{to}} note",
        "notes.range.other": "{{from}}–{{to}} notes",
        "files.range.other": "{{from}}–{{to}} files for {{name}}",
        "people.one": "{{count}} person likes {{name}}",
        "people.other": "{{count}} people like {{name}}",
        "mail.other": "{{count}} messages{{?urgent}} (urgent){{/urgent}}",
        "bad.space": "{{ name }}",
        "bad.section": "{{#items}}x{{/items}}",
        "bad.raw": "{{{name}}}",
        "bad.empty": "{{}}",
        "bad.dots": "{{user..name}}",
        "bad.root": "{{@root.name}}",
        "bad.current": "{{.}}",
        "bad.unclosed": "Hello {{name",
    },
    "pt": {
        "title": "Título",
        "only.pt": "Só pt",
        "greeting": "Olá {{name}}",
        "notes.0": "Sem notas",
        "notes.one": "{{count}} nota",
        "notes.many": "{{count}} de notas",
        "notes.other": "{{count}} notas",
        "notes.range.many": "{{from}} a {{to}} de notas",
        "notes.range.other": "{{from}} a {{to}} notas",
    },
    "pt-BR": {"title": "Título (BR)", "notes.one": "{{count}} nota (BR)"},
    "fr": {
        "notes.one": "{{count}} note", "notes.many": "{{count}} de notes", "notes.other": "{{count}} notes",
        "notes.range.one": "{{from}}–{{to}} note", "notes.range.other": "{{from}}–{{to}} notes",
    },
    "ru": {
        "files.one": "{{count}} файл", "files.few": "{{count}} файла", "files.many": "{{count}} файлов",
        "files.range.one": "{{from}}–{{to}} файл", "files.range.few": "{{from}}–{{to}} файла",
        "files.range.many": "{{from}}–{{to}} файлов",
    },
    "ar": {
        "days.range.zero": "zero {{from}}-{{to}}", "days.range.few": "few {{from}}-{{to}}",
        "days.range.other": "other {{from}}-{{to}}",
    },
}
BROKEN = {"de-CH": '{"title": "Titel",', "nl": '["not", "an", "object"]'}

# Integer samples published with the CLDR plural rules, kept separate from
# the implementation. "a~b" is an inclusive run.
ENGLISH = {"one": "1", "other": "0, 2~16, 100, 1000, 10000, 100000, 1000000"}
MILLIONS = {"one": "1", "many": "1000000, 3000000", "other": "0, 2~16, 100, 1000, 10000, 100000, 1000010"}
EAST_SLAVIC = {"one": "1, 21, 31, 41, 51, 61, 71, 81, 101, 1001",
               "few": "2~4, 22~24, 32~34, 42~44, 52~54, 62, 102, 1002",
               "many": "0, 5~19, 100, 111, 112, 1000, 10000, 100000, 1000000"}
SOUTH_SLAVIC = dict(EAST_SLAVIC, many="", other=EAST_SLAVIC["many"])
WESTERN = {"one": "1, 21, 31, 41, 51, 61, 71, 81, 101, 1001", "other": "0, 2~16, 100, 111, 1000, 10000, 100000, 1000000"}
OTHER = {"other": "0~15, 100, 1000, 10000, 100000, 1000000"}
SAMPLES = {
    "en": ENGLISH, "de": ENGLISH, "sv": ENGLISH, "tr": ENGLISH,
    "es": MILLIONS, "it": MILLIONS, "ca": MILLIONS, "pt": MILLIONS, "pt-PT": MILLIONS,
    "fr": {"one": "0, 1", "many": "1000000, 2000000", "other": "2~17, 100, 1000, 10000, 100000, 1000001"},
    "pt-BR": {"one": "0, 1", "many": "1000000", "other": "2~17, 100, 1000, 10000, 100000"},
    "pt_BR-x-test": {"one": "0, 1", "other": "2"},
    "hi": {"one": "0, 1", "other": "2~17, 100, 1000, 10000, 100000, 1000000"},
    "ar": {"zero": "0", "one": "1", "two": "2", "few": "3~10, 103~110, 1003", "many": "11~26, 111, 1011",
           "other": "100~102, 200~202, 300~302, 400~402, 500~502, 600, 1000, 10000, 100000, 1000000"},
    "ar-SA": {"zero": "0", "two": "2", "few": "3"},
    "ru": EAST_SLAVIC, "uk": EAST_SLAVIC, "be": EAST_SLAVIC,
    "pl": {"one": "1", "few": "2~4, 22~24, 32~34, 42~44, 52~54, 62, 102, 1002",
           "many": "0, 5~19, 21, 100, 112, 1000, 10000, 100000, 1000000"},
    "cs": {"one": "1", "few": "2~4", "other": "0, 5~19, 21, 100, 1000, 10000, 100000, 1000000"},
    "sk": {"one": "1", "few": "2~4", "other": "0, 5~19, 21, 100, 1000, 10000, 100000, 1000000"},
    "hr": SOUTH_SLAVIC, "sr": SOUTH_SLAVIC, "bs": SOUTH_SLAVIC,
    "lt": {"one": "1, 21, 31, 41, 51, 61, 71, 81, 101, 1001", "few": "2~9, 22~29, 102, 1002",
           "other": "0, 10~20, 30, 40, 50, 60, 100, 111, 1000, 10000, 100000, 1000000"},
    "lv": {"zero": "0, 10~20, 30, 40, 50, 60, 100, 111, 1000, 10000, 100000, 1000000",
           "one": "1, 21, 31, 41, 51, 61, 71, 81, 101, 1001", "other": "2~9, 22~29, 102, 1002"},
    "ro": {"one": "1", "few": "0, 2~16, 101, 119, 1001", "other": "20~35, 100, 120, 1000, 10000, 100000, 1000000"},
    "sl": {"one": "1, 101, 201, 301, 401, 501, 601, 701, 1001", "two": "2, 102, 202, 302, 402, 502, 602, 702, 1002",
           "few": "3, 4, 103, 104, 203, 204, 303, 304, 403, 404, 503, 504, 603, 604, 703, 704, 1003",
           "other": "0, 5~19, 100, 1000, 10000, 100000, 1000000"},
    "he": {"one": "1", "two": "2", "other": "0, 3~17, 20, 100, 1000, 10000, 100000, 1000000"},
    "ga": {"one": "1", "two": "2", "few": "3~6", "many": "7~10", "other": "0, 11~25, 100, 1000, 10000, 100000, 1000000"},
    "cy": {"zero": "0", "one": "1", "two": "2", "few": "3", "many": "6",
           "other": "4, 5, 7~20, 100, 1000, 10000, 100000, 1000000"},
    "is": WESTERN, "mk": WESTERN,
    "ja": OTHER, "ko": OTHER, "vi": OTHER, "zh-Hant-TW": OTHER,
}
LARGEST = 18446744073709551615
SUPPORTED = json.dumps(["en", "pt", "pt-BR", "zh-Hant"])


def expand(samples):
    for part in filter(None, (piece.strip() for piece in samples.split(","))):
        low, _, high = part.partition("~")
        yield from range(int(low), int(high or low) + 1)


class Locales(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        SCRATCH.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(prefix="locales-", dir=SCRATCH)
        cls.addClassCleanup(tmp.cleanup)
        cls.app = app = Path(tmp.name)
        for module in ("template.vel", "fields.vel", "i18n.vel"):
            shutil.copyfile(HERE / "starter" / module, app / module)
        (app / "lang").mkdir()
        for name, catalog in CATALOGS.items():
            (app / "lang" / (name + ".json")).write_text(json.dumps(catalog), encoding="utf-8")
        for name, source in BROKEN.items():
            (app / "lang" / (name + ".json")).write_text(source)
        (app / "main.vel").write_text(MAIN)
        compile_app(app, app / "server")

    def call(self, *args, error=False):
        result = subprocess.check_output([self.app / "server", *map(str, args)], cwd=self.app,
                                         text=True, encoding="utf-8", timeout=10)
        self.assertTrue(result.startswith("error " if error else "ok "), (args, result))
        return result.rstrip("\n").partition(" ")[2]

    def test_region_parents_then_default_language(self):
        for locale, key, fallback, expected in (
                ("pt-BR", "title", "en", "Título (BR)"),
                ("pt-BR", "only.pt", "en", "Só pt"),
                ("pt-BR", "only.en", "en", "English only"),
                ("pt-BR-x-variant", "title", "en", "Título (BR)"),
                ("pt_BR", "title", "en", "Título"),
                ("de-AT", "only.pt", "pt-BR", "Só pt"),
                ("en-GB", "empty", "en", ""),
                ("x" * 64, "title", "en", "Title")):
            with self.subTest(locale=locale, key=key):
                self.assertEqual(self.call("translate", locale, key, fallback), expected)
        for locale in ("", "pt-", "-pt", "pt--BR", "pt_-BR", "../pt", "pt/BR", "pt BR", "x" * 65):
            with self.subTest(invalid=locale):
                self.call("translate", locale, "title", "en", error=True)
                self.call("translate", "en", "title", locale, error=True)
        self.assertIn("absent", self.call("translate", "pt-BR", "absent", "en", error=True))

    def test_malformed_catalog_never_falls_back_silently(self):
        self.assertIn("lang/de-CH.json", self.call("translate", "de-CH", "title", "en", error=True))
        self.assertIn("lang/nl.json", self.call("translate", "nl-BE", "title", "en", error=True))
        self.call("translate", "fr", "title", "de-CH", error=True)
        self.call("plural", "de-CH", "notes", 1, "{}", "en", error=True)
        self.assertEqual(self.call("translate", "de", "title", "en"), "Title")

    def test_select_walks_parents_and_keeps_the_supported_spelling(self):
        for locale, fallback, expected in (
                ("pt-BR", "en", "pt-BR"), ("pt-br", "en", "pt-BR"), ("PT_br", "en", "pt-BR"),
                ("pt-PT", "en", "pt"), ("pt-BR-x-tech", "en", "pt-BR"), ("ZH-hant-HK", "en", "zh-Hant"),
                ("zh-Hans", "en", "en"), ("fr-CA", "pt", "pt"), ("../pt", "en", "en"), ("", "en", "en"),
                ("pt--BR", "en", "en"), ("x" * 65, "en", "en")):
            with self.subTest(locale=locale):
                self.assertEqual(self.call("select", locale, SUPPORTED, fallback), expected)
        self.assertEqual(self.call("select", "pt", '["pt-BR"]', "en"), "en")
        self.assertEqual(self.call("select", "pt", ' [ "en" ,\n "pt" ] ', "en"), "pt")
        self.assertEqual(self.call("select", "pt", "[]", "en"), "en")
        for supported in ('["en", 5]', '{"en": true}', '["../x"]', '["en", ""]', "[", "", json.dumps(["en"] * 1000)):
            with self.subTest(supported=supported):
                self.call("select", "en", supported, "en", error=True)
        for fallback in ("", "../en", "en-"):
            self.call("select", "pt", SUPPORTED, fallback, error=True)

    def test_accept_language_weights_and_limits(self):
        for header, fallback, expected in (
                ("fr-CA;q=0.9, pt-PT, en;q=0.8", "en", "pt"),
                ("en;q=0.5, pt;q=0.5", "pt", "en"),
                ("pt;q=0.5,en;q=0.500", "zh-Hant", "pt"),
                ("pt;q=0, en;q=0.1", "zh-Hant", "en"),
                ("pt;q=0", "zh-Hant", "zh-Hant"),
                ("pt;q=2, en;q=0.4", "zh-Hant", "en"),
                ("pt;q=0.1234, en;q=0.2", "zh-Hant", "en"),
                ("pt;q=1.001, en;q=0.2", "zh-Hant", "en"),
                ("pt;level=1, en;q=0.2", "zh-Hant", "en"),
                ("pt;q=1.000,en", "zh-Hant", "pt"),
                ("pt;q=1.", "en", "pt"),
                ("pt-BR;Q=0.9 ,\ten;q=0.95", "pt", "en"),
                ("zh-Hant-HK, en;q=0.9", "en", "zh-Hant"),
                (",,, ;q=1, pt-br", "en", "pt-BR"),
                ("*", "pt", "pt"),
                ("", "pt", "pt"),
                ("de, " * 31 + "pt", "en", "pt"),
                ("de, " * 32 + "pt", "en", "en"),
                ("pt," + "x" * 4093, "en", "pt"),
                ("pt," + "x" * 4094, "en", "en")):
            with self.subTest(header=header[:40], length=len(header)):
                self.assertEqual(self.call("negotiate", header, SUPPORTED, fallback), expected)
        self.call("negotiate", "pt", '["en", 1]', "en", error=True)
        self.call("negotiate", "pt", SUPPORTED, "../en", error=True)

    def test_cldr_integer_categories(self):
        for locale, forms in SAMPLES.items():
            expected = [(n, form) for form, samples in forms.items() for n in expand(samples)]
            reply = self.call("categories", locale, ",".join(str(n) for n, _ in expected)).split(",")
            with self.subTest(locale=locale):
                self.assertEqual(list(zip((n for n, _ in expected), reply)), expected)
        largest = {"en": "other", "fr": "other", "ru": "many", "ar": "many", "lv": "zero", "ja": "other"}
        for locale, form in largest.items():
            with self.subTest(locale=locale, count=LARGEST):
                self.assertEqual(self.call("categories", locale, LARGEST), form)

    def test_plural_lookup_keeps_each_language_rule(self):
        for locale, key, count, fallback, expected in (
                ("pt", "notes", 0, "en", "Sem notas"),
                ("pt-PT", "notes", 1, "en", "1 nota"),
                ("pt-BR", "notes", 0, "en", "0 nota (BR)"),
                ("pt-BR", "notes", 5, "en", "5 notas"),
                ("pt", "notes", 2000000, "en", "2000000 de notas"),
                ("pt", "notes", 2000001, "en", "2000001 notas"),
                ("en", "notes", 1000000, "en", "1000000 notes"),
                ("fr", "notes", 0, "en", "0 note"),
                ("fr", "notes", 1000000, "en", "1000000 de notes"),
                ("de", "notes", 1, "en", "1 note"),
                ("de", "notes", 0, "pt-BR", "0 nota (BR)"),
                ("de", "notes", 0, "pt", "Sem notas"),
                ("ru", "files", 21, "en", "21 файл"),
                ("ru-RU", "files", 22, "en", "22 файла"),
                ("ru", "files", 111, "en", "111 файлов"),
                ("en", "notes", LARGEST, "en", f"{LARGEST} notes")):
            with self.subTest(locale=locale, count=count, fallback=fallback):
                self.assertEqual(self.call("plural", locale, key, count, "{}", fallback), expected)
        self.assertEqual(self.call("plural", "en", "mail", 3, '{"urgent": true}', "en"), "3 messages (urgent)")
        self.assertEqual(self.call("plural", "en", "mail", 3, '{"urgent": false}', "en"), "3 messages")
        self.assertIn("plural", self.call("plural", "en", "absent", 1, "{}", "en", error=True))
        for data in ('{"count": 1}', "[]", "{", ""):
            self.call("plural", "en", "notes", 1, data, "en", error=True)

    def test_plain_text_plurals(self):
        data = json.dumps({"name": "<Ana & Bo>"})
        self.assertEqual(self.call("plural-text", "en", "people", 2, data), "2 people like <Ana & Bo>")
        self.assertEqual(self.call("plural-text", "en", "people", 1, data), "1 person likes <Ana & Bo>")
        self.assertEqual(self.call("plural", "en", "people", 2, data, "en"), "2 people like &lt;Ana &amp; Bo&gt;")
        self.call("plural-text", "en", "people", 2, '{"count": 3, "name": "x"}', error=True)
        self.call("plural-text", "en", "people", 2, "{}", error=True)
        self.call("plural-text", "en", "mail", 2, '{"urgent": true}', error=True)

    def test_range_categories(self):
        for locale, low, high, expected in (
                ("en", 0, 1, "other"), ("en", 1, 1, "one"), ("en", 1, 2, "other"), ("en", 0, LARGEST, "other"),
                ("es", 0, 1, "other"), ("es", 1, 1000000, "many"),
                ("fr", 0, 1, "one"), ("fr", 1, 2, "other"), ("fr", 2, 1000000, "many"), ("pt-BR", 0, 1, "one"),
                ("ar", 0, 1, "zero"), ("ar", 0, 2, "zero"), ("ar", 1, 2, "other"), ("ar", 0, 3, "few"),
                ("ar", 2, 11, "many"), ("ar", 3, 102, "other"), ("ar", 2, 2, "two"),
                ("he", 1, 2, "other"), ("he", 0, 1, "other"), ("he", 2, 2, "two"),
                ("ru", 1, 2, "few"), ("ru", 5, 21, "one"), ("ru", 2, 5, "many"), ("pl", 1, 4, "few"),
                ("ja", 1, 2, "other")):
            with self.subTest(locale=locale, low=low, high=high):
                self.assertEqual(self.call("range-category", locale, low, high), expected)

    def test_range_messages(self):
        for locale, key, low, high, expected in (
                ("en", "notes", 1, 3, "1–3 notes"), ("en", "notes", 1, 1, "1–1 note"),
                ("en", "notes", 0, 1, "0–1 notes"), ("en-GB", "notes", 0, LARGEST, f"0–{LARGEST} notes"),
                ("pt-BR", "notes", 2, 5, "2 a 5 notas"), ("pt", "notes", 1, 2000000, "1 a 2000000 de notas"),
                ("de", "notes", 1, 3, "1–3 notes"), ("fr", "notes", 0, 1, "0–1 note"),
                ("fr", "notes", 2, 1000000, "2–1000000 notes"),
                ("ru", "files", 5, 21, "5–21 файл"), ("ru", "files", 1, 4, "1–4 файла"),
                ("ru", "files", 2, 11, "2–11 файлов"),
                ("ar", "days", 0, 2, "zero 0-2"), ("ar", "days", 1, 2, "other 1-2"),
                ("ar-EG", "days", 2, 11, "other 2-11"), ("ar", "days", 0, 3, "few 0-3")):
            with self.subTest(locale=locale, low=low, high=high):
                self.assertEqual(self.call("range-short", locale, key, low, high), expected)
        # A separate fallback language applies its own range rule.
        self.assertEqual(self.call("range", "ja", "notes", 0, 1, "{}", "fr", "text"), "0–1 note")
        self.assertEqual(self.call("range", "ja", "notes", 0, 1, "{}", "en", "text"), "0–1 notes")
        data = json.dumps({"name": "<Ana>", "count": 7})
        self.assertEqual(self.call("range-text", "en", "files", 1, 2, data), "1–2 files for <Ana>")
        self.assertEqual(self.call("range", "en", "files", 1, 2, data, "en", "html"), "1–2 files for &lt;Ana&gt;")
        self.assertIn("starts after", self.call("range-short", "en", "notes", 3, 2, error=True))
        self.assertIn("absent", self.call("range-short", "en", "absent", 1, 2, error=True))
        for data in ('{"from": 9}', '{"to": 9}', "[]", "{"):
            self.call("range-text", "en", "notes", 1, 2, data, error=True)
        self.call("range-short", "../en", "notes", 1, 2, error=True)
        self.call("range", "en", "notes", 1, 2, "{}", "en-", "text", error=True)

    def test_named_substitution_escapes_deliberately(self):
        name = json.dumps({"name": "<Ana>"})
        self.assertEqual(self.call("format", "en", "greeting", name), "Hello <Ana>")
        self.assertEqual(self.call("format-html", "en", "greeting", name), "Hello &lt;Ana&gt;")
        quoted = json.dumps({"name": "Jo's \"A&B\""})
        self.assertEqual(self.call("format-html", "en", "greeting", quoted), "Hello Jo&#39;s &quot;A&amp;B&quot;")
        self.assertEqual(self.call("format", "en", "greeting", json.dumps({"name": "{{name}}"})), "Hello {{name}}")
        self.assertEqual(self.call("format", "en", "hint", name),
                         "Type {{name}} for <Ana>, \\<Ana>, {name}, } and C:\\temp")
        self.assertEqual(self.call("format-html", "en", "hint", name),
                         "Type {{name}} for &lt;Ana&gt;, \\&lt;Ana&gt;, {name}, } and C:\\temp")
        profile = json.dumps({"user": {"name": "<b>", "points": 12, "admin": False}})
        self.assertEqual(self.call("format", "en", "profile", profile), "<b><b></b> has 12 points, admin false")
        self.assertEqual(self.call("format-html", "en", "profile", profile),
                         "<b>&lt;b&gt;</b> has 12 points, admin false")
        self.assertEqual(self.call("message", "en", "profile", profile), "<b>&lt;b&gt;</b> has 12 points, admin false")
        self.assertEqual(self.call("format", "pt-BR", "greeting", json.dumps({"name": "Zoë 🪸"})), "Olá Zoë 🪸")
        self.assertEqual(self.call("format-fallback", "de", "greeting", name, "pt", "html"), "Olá &lt;Ana&gt;")
        self.assertEqual(self.call("format", "en", "empty", "{}"), "")
        self.assertEqual(self.call("message", "en", "legacy", '{"vip": true, "name": "<A>"}'), "VIP &lt;A&gt;")
        self.call("format", "en", "legacy", '{"vip": true, "name": "<A>"}', error=True)

    def test_named_substitution_rejects_ambiguous_input(self):
        for key in ("bad.space", "bad.section", "bad.raw", "bad.empty", "bad.dots", "bad.root", "bad.current",
                    "bad.unclosed"):
            with self.subTest(key=key):
                self.call("format", "en", key, '{"name": "x", "items": [1], "user": {"name": "x"}}', error=True)
        for data in ("{}", '{"name": null}', '{"name": {}}', '{"name": []}', "[]", '"text"', "{", ""):
            with self.subTest(data=data):
                self.call("format", "en", "greeting", data, error=True)
        self.call("format", "en", "profile", '{"user": "x"}', error=True)
        self.assertIn("Missing translation field name", self.call("format", "en", "greeting", "{}", error=True))


if __name__ == "__main__":
    unittest.main()
