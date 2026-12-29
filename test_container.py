"""Generate and execute a lazy, typed provider graph on a single native worker."""
from http.cookies import SimpleCookie
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from build import compiler_environment, ROOT, SCRATCH, compile_app
from checks import request
from cli import scaffold
import providers
from transport import local_server
import updates


class Container(unittest.TestCase):
    def setUp(self):
        SCRATCH.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(prefix="container-", dir=SCRATCH)
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.app = self.base / "book"
        self.catalog = self.base / "catalog"
        scaffold(self.app, quiet=True, typed=True)
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("VELA_")}
        self.env.update(VELA_WORKERS="1", VELA_ENV="testing")

    def cli(self, *args, ok=True):
        result = subprocess.run([ROOT / "vela", "web", *args], env=self.env,
                                text=True, capture_output=True, timeout=60)
        self.assertEqual(result.returncode == 0, ok, result.stderr)
        return result.stdout if ok else result.stderr

    def package(self, name, lifetime, requires=(), **extra):
        folder = self.catalog / name
        self.cli("package:new", folder, "--service", name.title(), "--lifetime", lifetime)
        manifest = folder / "vela-web.json"
        data = json.loads(manifest.read_text())
        data.update(requires=dict.fromkeys(requires, "*"), **extra)
        manifest.write_text(json.dumps(data))
        return folder / f"{name}.vel"

    def test_scopes_and_replacements(self):
        # Resolve this file only when the application first needs this service.
        source = self.app / "config/label"
        rates = self.package("rates", "singleton", boot=True)
        rates.write_text(rates.read_text().replace('context.configValue("RATES", "ready")',
            'readFile("config/label")?') + '''
fn boot() -> Result {
    return context.resolve("registered")
}
''')
        tax = self.package("tax", "singleton", ["rates"])
        tax.write_text("import rates\n" + tax.read_text().replace("resolve()", "resolve(rate: rates.Rates)")
                       .replace('context.configValue("TAX", "ready")', 'rate.label + "!"'))
        quote = self.package("quote", "scoped", ["tax"])
        quote.write_text("import tax\n" + quote.read_text().replace('return success("")',
            'return context.bind("registered", "yes")').replace("request: web.Request)",
            "request: web.Request, cost: tax.Tax)").replace(
            '    return success(Quote(context.configValue("QUOTE", "ready")))', '''
    if web.query("fail") == "1" { return failure("private details") }
    once = context.resolve("once")
    if once.ok { return failure("scoped service was built twice") }
    context.bind("once", "yes")?
    return success(Quote(cost.label + web.query("currency")))'''))
        receipt = self.package("receipt", "transient", ["quote"])
        receipt.write_text("import quote\n" + receipt.read_text().replace("request: web.Request)",
            "request: web.Request, price: quote.Quote)").replace(
            '    return success(Receipt(context.configValue("RECEIPT", "ready")))', '''
    count = context.resolve("count")
    next = count.value + "x"
    context.bind("count", next)?
    return success(Receipt(price.label + next))'''))
        self.cli("package:discover", self.app, self.catalog)
        self.assertEqual(list(providers.read(self.app)), ["rates", "tax", "quote", "receipt"])
        (self.app / "receipt.vel").unlink()
        self.cli("package:restore", self.app, self.catalog)
        updates.verify(self.app)
        main = self.app / "main.vel"
        main.write_text("import rates\n" + main.read_text().replace("    r = router.start(request)", '''
    if request.path == "/skip" { return web.html(200, "Skipped") }
    if request.path == "/receipt" {
        if web.query("fake") == "1" {
            result = providers.replace_rates(rates.Rates("fake"))
            if !result.ok { return web.error(500, "replace") }
        }
        first = providers.resolve_receipt(request)
        return providers.inject_receipt(request, fn[](item) { return web.html(200, item.label) })
    }
    r = router.start(request)'''))
        binary = self.base / "server"
        compile_app(self.app, binary)
        with patch.dict(os.environ, self.env, clear=True), local_server(
                self.app, binary, self.app / "storage/app.sqlite3") as host:
            def check(path, expected, status=200):
                result, body = request(host, SimpleCookie(), "GET", path)
                self.assertEqual((result.status, body), (status, expected))

            check("/skip", "Skipped")
            result, body = request(host, SimpleCookie(), "GET", "/receipt")
            self.assertEqual(result.status, 503)
            self.assertNotIn("config/label", body)
            source.write_text("a" * 16385)
            self.assertEqual(request(host, SimpleCookie(), "GET", "/receipt")[0].status, 503)
            source.write_text("Pico")
            check("/receipt?currency=EUR", "Pico!EURxx")
            source.write_text("Changed")
            check("/receipt?currency=USD", "Pico!USDxx")
            check("/receipt?fake=1", "fake!xx")
            check("/receipt", "Pico!xx")
            result, body = request(host, SimpleCookie(), "GET", "/receipt?fail=1")
            self.assertEqual(result.status, 503)
            self.assertNotIn("private", body)

    def test_documented_example_and_checked_signature(self):
        docs = (Path(__file__).parent / "docs/providers.md").read_text().split("## Typed services", 1)[1]
        factory, route = [part.split("\n```", 1)[0] for part in docs.split("```vela\n")[1:3]]
        self.package("rates", "singleton")
        self.cli("package:new", self.catalog / "quote", "--service", "Quote")
        quote = self.catalog / "quote/quote.vel"
        quote.with_name("vela-web.json").write_text(docs.split("```json\n", 1)[1].split("\n```", 1)[0])
        start, rest = quote.read_text().split("fn resolve(", 1)
        quote.write_text("import rates\n" + start + factory + rest.split("\n}", 1)[1])
        self.cli("package:discover", self.app, self.catalog)
        main = self.app / "main.vel"
        marker = "    r = router.start(request)\n"
        main.write_text(main.read_text().replace(marker, marker + route + "\n"))
        binary = self.base / "server"
        compile_app(self.app, binary)
        self.env["VELA_CONFIG_RATES"] = "EUR"
        with patch.dict(os.environ, self.env, clear=True), local_server(
                self.app, binary, self.app / "storage/app.sqlite3") as host:
            response, body = request(host, SimpleCookie(), "GET", "/quote")
            self.assertEqual((response.status, body), (200, "EUR /quote"))
        # A handler that wants a different type must fail before serving.
        invalid = "if r.matched { return providers.inject_quote(request, wrongHandler) }"
        main.write_text("import rates\n" + main.read_text().replace(route, invalid) + """
fn wrongHandler(value: rates.Rates) -> web.Response {
    return web.html(200, value.label)
}
""")
        compiler = os.environ.get("VELA_WEB_COMPILER") or ROOT / "vela"
        result = subprocess.run([compiler, "check", main], env=compiler_environment(),
                                capture_output=True, text=True, timeout=60)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("wrongHandler", result.stderr)

    def test_invalid_declarations(self):
        for service in ({"type": "Use()"}, {"type": "Tax", "lifetime": "session"},
                        {"type": "Tax", "inject": ["missing"]}, {"type": "Tax", "extra": 1}):
            with self.subTest(service=service), self.assertRaises(ValueError):
                providers.manifest({"provider": "tax", "service": service})
        self.assertIn("service record", self.cli("package:new", self.base / "x",
                                               "--service", "not a type", ok=False))
        self.assertFalse((self.base / "x").exists())
        self.package("rates", "scoped")
        self.package("quote", "singleton", ["rates"])
        before = updates.snapshot(self.app, True)
        with self.assertRaisesRegex(ValueError, "service lifetimes"):
            providers.install(self.app, self.catalog, True)
        self.assertEqual(updates.snapshot(self.app, True), before)


if __name__ == "__main__":
    unittest.main()
