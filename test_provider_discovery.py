"""Automatic local factories are expanded into ordinary, reproducible bindings."""

import json
from pathlib import Path
import tempfile
import unittest

import providers
import provider_catalog
import provider_services


class AutoServices(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.catalog = self.root / "catalog"

    def package(self, name, source, requires=()):
        folder = self.catalog / name
        folder.mkdir(parents=True)
        (folder / "vela-web.json").write_text(json.dumps({
            "provider": name, "service": "auto", "requires": dict.fromkeys(requires, "*")}))
        module = folder / (name + ".vel")
        module.write_text(source)
        return module

    def read(self):
        return {entry["provider"]: entry for entry, _ in providers.sources(self.catalog, True)}

    def test_scoped_singleton_transient_and_catalog(self):
        for lifetime in ("scoped", "singleton", "transient"):
            self.package(lifetime, provider_services.scaffold(lifetime, {"type": "Rate", "lifetime": lifetime}))
        items = self.read()
        for name, item in items.items():
            self.assertEqual(item["service"], {"type": "Rate", "lifetime": name, "inject": []})
        target = self.root / "publish"
        provider_catalog.build(self.catalog, target)
        entries = json.loads((target / "index.json").read_text())
        self.assertEqual(list(items.values()), [item for item, _ in provider_catalog.entries(entries)])

    def test_parameter_order_and_non_service_requirements(self):
        source = '''// fn resolve() -> Result<Fake> {
fn example() -> string { return "fn resolve() -> Result<Other> {" }
fn resolve(r: web.Request,
           z: zone.Zone, // time zone
           a: account.Account) -> Result<Invoice> {
    return success(Invoice(a.id, z.name))
}
'''
        self.package("invoice", source, ("account", "zone", "helpers"))
        spec = self.read()["invoice"]["service"]
        self.assertEqual(spec, {"type": "Invoice", "inject": ["zone", "account"], "lifetime": "transient",
                                "types": {"zone": "Zone", "account": "Account"}})

    def test_solver_backtracks_when_latest_version_exports_another_record(self):
        self.package("cart", "fn resolve(r: web.Request, price: rates.Rate) -> Result<Cart> {}", ("rates",))
        self.package("rates", provider_services.scaffold("rates", {"type": "Rate", "lifetime": "scoped"}))
        newer = self.catalog / "rates-v2"
        newer.mkdir()
        (newer / "vela-web.json").write_text(json.dumps({
            "provider": "rates", "service": "auto", "version": "2.0.0"}))
        (newer / "rates.vel").write_text(provider_services.scaffold("rates", {"type": "Fee", "lifetime": "scoped"}))
        target = self.root / "publish"
        provider_catalog.build(self.catalog, target)
        entries = json.loads((target / "index.json").read_text())
        pool = {}
        for item, digest in provider_catalog.entries(entries):
            pool.setdefault(item["provider"], {})[item["version"]] = item, digest
        chosen = providers.solve(pool, {}, [32])
        self.assertEqual(chosen["rates"]["version"], "1.0.0")
        self.assertIn("Result<rates.Rate>", providers.registry(chosen))
        del pool["rates"]["1.0.0"]
        self.assertIsNone(providers.solve(pool, {}, [32]))

    def test_injected_record_types_are_checked_and_legacy_bindings_are_preserved(self):
        spec = {"type": "Cart", "inject": ["rates"], "lifetime": "transient"}
        rules = {"rates": "*"}
        self.assertEqual(provider_services.service(spec, rules), spec)
        for types in (None, {}, ["Rate"], {"other": "Rate"}, {"rates": "invalid"}, {"rates": "Result"}):
            with self.subTest(types=types), self.assertRaises(ValueError):
                provider_services.service({**spec, "types": types}, rules)

    def test_unqualified_incomplete_duplicate_and_undeclared_dependencies(self):
        factory = self.package("orders", "")
        for args in ("x: Rate", "x: rates.Rate", "x: web.Request, y: web.Request", ""):
            with self.subTest(args=args), self.assertRaises(ValueError):
                factory.write_text(f"fn resolve({args}) -> Result<Order> {{}}")
                self.read()
        for suffix in ("fn resolve(y: web.Request) -> Result<Order> {}", "fn encodeService(x: Order) -> Result {}"):
            factory.write_text("fn resolve(r: web.Request) -> Result<Order> {}\n" + suffix)
            with self.assertRaises(ValueError):
                self.read()

    def test_no_module_execution_or_symlink_following(self):
        source = self.package("rates", "")
        source.unlink()
        source.symlink_to(self.root / "not-a-module")
        with self.assertRaisesRegex(ValueError, "regular provider module"):
            self.read()
        with self.assertRaises(ValueError):
            providers.manifest({"service": "auto", "provider": "rates"})
