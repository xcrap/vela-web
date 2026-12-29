"""Plural forms per locale, message contexts and locale number formatting.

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

fn run() -> Result {
    command = arg(1)
    if command == "category" { return success(i18n.category(arg(2), number(3)?)) }
    if command == "forms" { return success(i18n.pluralForms(arg(2))) }
    if command == "missing" { return i18n.missingForms(arg(2), arg(3)) }
    if command == "translate" { return i18n.translateWithFallback(arg(2), arg(3), arg(4)) }
    if command == "translate-in" { return i18n.translateInWithFallback(arg(2), arg(3), arg(4), arg(5)) }
    if command == "format-in" { return i18n.formatIn(arg(2), arg(3), arg(4), arg(5)) }
    if command == "format-html-in" { return i18n.formatHtmlIn(arg(2), arg(3), arg(4), arg(5)) }
    if command == "plural" { return i18n.pluralWithFallback(arg(2), arg(3), number(4)?, "{}", "en") }
    if command == "plural-in" { return i18n.pluralIn(arg(2), arg(3), arg(4), number(5)?, arg(6)) }
    if command == "plural-text-in" { return i18n.pluralTextIn(arg(2), arg(3), arg(4), number(5)?, arg(6)) }
    if command == "range" { return i18n.pluralRange(arg(2), arg(3), number(4)?, number(5)?) }
    if command == "range-in" {
        return i18n.pluralRangeIn(arg(2), arg(3), arg(4), number(5)?, number(6)?, arg(7), arg(8) == "html")
    }
    if command == "number" { return success(i18n.formatNumber(arg(2), number(3)?)) }
    if command == "decimal" { return i18n.formatDecimal(arg(2), number(3)?, number(4)?) }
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
        "save": "Save",
        "save@menu": "Save…",
        "greet": "Hi {{name}}",
        "greet@formal": "Good day {{name}}",
        "files.one": "{{count}} file",
        "files.other": "{{count}} files",
        "files@inbox.0": "No messages",
        "files@inbox.other": "{{count}} messages",
        "files.range.other": "{{from}}–{{to}} files",
        "files@inbox.range.other": "{{from}}–{{to}} messages",
        "notes.one": "{{count}} note",
        "notes.other": "{{count}} notes",
    },
    "pt": {"save": "Salvar", "notes.one": "{{count}} nota", "notes.other": "{{count}} notas"},
    "pt-BR": {"title": "Título"},
    "ru": {"files.one": "{{count}} файл", "files.few": "{{count}} файла"},
    "fr": {"save@menu": "Enregistrer…"},
}
LARGEST = 18446744073709551615
NBSP = chr(0xA0)  # U+00A0 and U+202F, written as:" "
#" "
NARROW = chr(0x202F)  # U+00A0 and U+202F, written as:" "
#" "


class LocaleRules(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        SCRATCH.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(prefix="locale-rules-", dir=SCRATCH)
        cls.addClassCleanup(tmp.cleanup)
        cls.app = app = Path(tmp.name)
        for module in ("template.vel", "fields.vel", "i18n.vel"):
            shutil.copyfile(HERE / "starter" / module, app / module)
        (app / "lang").mkdir()
        for name, catalog in CATALOGS.items():
            (app / "lang" / (name + ".json")).write_text(json.dumps(catalog), encoding="utf-8")
        (app / "main.vel").write_text(MAIN)
        compile_app(app, app / "server")

    def call(self, *args, error=False):
        result = subprocess.check_output([self.app / "server", *map(str, args)], cwd=self.app,
                                         text=True, encoding="utf-8", timeout=10)
        self.assertTrue(result.startswith("error " if error else "ok "), (args, result))
        return result.rstrip("\n").partition(" ")[2]

    def test_categories_ignore_case_and_scripts(self):
        for locale, count, expected in (
                ("EN", 1, "one"), ("En-gb", 0, "other"), ("pt-br", 0, "one"), ("PT_BR", 0, "one"),
                ("pt-Latn-BR", 0, "one"), ("pt-PT", 0, "other"), ("pt-x-br", 0, "other"), ("pt-BRA", 0, "other"),
                ("RU", 21, "one"), ("Ar-EG", 3, "few"), ("ZH-Hant", 1, "other")):
            with self.subTest(locale=locale, count=count):
                self.assertEqual(self.call("category", locale, count), expected)

    def test_plural_forms_per_locale(self):
        for locale, expected in (
                ("en", ["one", "other"]), ("ja", ["other"]), ("ru", ["one", "few", "many"]),
                ("pl", ["one", "few", "many"]), ("fr", ["one", "many", "other"]),
                ("pt-BR", ["one", "many", "other"]), ("lv", ["zero", "one", "other"]),
                ("sl", ["one", "two", "few", "other"]), ("ga", ["one", "two", "few", "many", "other"]),
                ("ar", ["zero", "one", "two", "few", "many", "other"]),
                ("cy", ["zero", "one", "two", "few", "many", "other"])):
            with self.subTest(locale=locale):
                self.assertEqual(json.loads(self.call("forms", locale)), expected)

    def test_missing_forms_walk_parents_only(self):
        for locale, key, expected in (
                ("en", "files", []), ("en-GB", "files", []), ("ru", "files", ["many"]),
                ("ru-RU", "notes", ["one", "few", "many"]), ("pt-BR", "notes", ["many"]),
                ("pt", "notes", ["many"]), ("de", "files", ["one", "other"]),
                ("ar", "files", ["zero", "one", "two", "few", "many", "other"])):
            with self.subTest(locale=locale, key=key):
                self.assertEqual(json.loads(self.call("missing", locale, key)), expected)
        self.call("missing", "../en", "files", error=True)

    def test_context_prefers_nearest_catalog(self):
        for locale, context, key, fallback, expected in (
                ("en", "menu", "save", "en", "Save…"),
                ("en", "", "save", "en", "Save"),
                ("en", "toolbar", "save", "en", "Save"),
                ("en-GB", "menu", "save", "en", "Save…"),
                ("pt-BR", "menu", "save", "en", "Salvar"),
                ("fr-CA", "menu", "save", "en", "Enregistrer…"),
                ("fr", "toolbar", "save", "en", "Save"),
                ("de", "menu", "save", "en", "Save…"),
                ("de", "menu", "save", "pt", "Salvar")):
            with self.subTest(locale=locale, context=context, fallback=fallback):
                self.assertEqual(self.call("translate-in", locale, context, key, fallback), expected)
        for context in ("a.b", "a@b", "a b", "../x", "x" * 65):
            with self.subTest(context=context):
                self.call("translate-in", "en", context, "save", "en", error=True)
        self.assertIn("absent", self.call("translate-in", "en", "menu", "absent", "en", error=True))
        # Plain lookups never read contextual entries.
        self.assertEqual(self.call("translate", "en", "save", "en"), "Save")
        self.call("translate", "en", "save@", "en", error=True)
        data = json.dumps({"name": "<Ana>"})
        self.assertEqual(self.call("format-in", "en", "formal", "greet", data), "Good day <Ana>")
        self.assertEqual(self.call("format-html-in", "en", "formal", "greet", data), "Good day &lt;Ana&gt;")
        self.assertEqual(self.call("format-in", "en", "casual", "greet", data), "Hi <Ana>")

    def test_contextual_plurals_and_ranges(self):
        for count, expected in ((0, "No messages"), (1, "1 file"), (3, "3 messages"), (LARGEST, f"{LARGEST} messages")):
            with self.subTest(count=count):
                self.assertEqual(self.call("plural-in", "en", "inbox", "files", count, "{}"), expected)
        self.assertEqual(self.call("plural-in", "en", "", "files", 0, "{}"), "0 files")
        self.assertEqual(self.call("plural", "en", "files", 0), "0 files")
        self.assertEqual(self.call("plural-in", "pt", "inbox", "notes", 1, "{}"), "1 nota")
        self.assertEqual(self.call("plural-text-in", "en", "inbox", "files", 2, "{}"), "2 messages")
        self.call("plural-in", "en", "inbox", "files", 2, '{"count": 1}', error=True)
        self.call("plural-in", "en", "in box", "files", 2, "{}", error=True)
        self.assertEqual(self.call("range-in", "en", "inbox", "files", 1, 3, "{}", "text"), "1–3 messages")
        self.assertEqual(self.call("range-in", "en", "other", "files", 1, 3, "{}", "html"), "1–3 files")
        self.assertEqual(self.call("range", "en", "files", 1, 3), "1–3 files")
        self.call("range-in", "en", "inbox", "files", 3, 1, "{}", "text", error=True)

    def test_number_grouping(self):
        for locale, value, expected in (
                ("en", 0, "0"), ("en", 999, "999"), ("en", 1000, "1,000"), ("en", 1234567, "1,234,567"),
                ("en", LARGEST, "18,446,744,073,709,551,615"), ("ja", 1234567, "1,234,567"),
                ("xx", 1234567, "1,234,567"),
                ("de", 1234567, "1.234.567"), ("DE-de", 1234, "1.234"), ("de-CH", 1234567, "1’234’567"),
                ("de-AT", 1234567, f"1{NBSP}234{NBSP}567"), ("it", 1234, "1.234"),
                ("fr", 1234567, f"1{NARROW}234{NARROW}567"), ("fr-CA", 1234, f"1{NBSP}234"),
                ("ru", 1234, f"1{NBSP}234"), ("sv", 1234567, f"1{NBSP}234{NBSP}567"),
                ("es", 1234, "1234"), ("es", 12345, "12.345"), ("es-MX", 1234, "1,234"),
                ("pl", 1234, "1234"), ("pl", 12345, f"12{NBSP}345"),
                ("pt", 1234, "1.234"), ("pt-BR", 1234567, "1.234.567"),
                ("pt-PT", 1234, "1234"), ("pt-PT", 12345, f"12{NBSP}345"),
                ("hi", 1000, "1,000"), ("hi", 1234567, "12,34,567"), ("en-IN", 123456789, "12,34,56,789")):
            with self.subTest(locale=locale, value=value):
                self.assertEqual(self.call("number", locale, value), expected)

    def test_fixed_point_decimals(self):
        for locale, value, places, expected in (
                ("en", 123456, 2, "1,234.56"), ("de", 123456, 2, "1.234,56"), ("de-CH", 123456, 2, "1’234.56"),
                ("en", 5, 2, "0.05"), ("en", 0, 2, "0.00"), ("en", 0, 0, "0"), ("fr", 100, 3, "0,100"),
                ("hi", 123456789, 2, "12,34,567.89"), ("es", 123456, 2, "1234,56"),
                ("en", LARGEST, 19, "1.8446744073709551615"), ("en", 7, 19, "0.0000000000000000007")):
            with self.subTest(locale=locale, value=value, places=places):
                self.assertEqual(self.call("decimal", locale, value, places), expected)
        self.call("decimal", "en", 1, 20, error=True)


if __name__ == "__main__":
    unittest.main()
