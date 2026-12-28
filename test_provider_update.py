"""Plan, publish and restore local packages in a disposable, real scaffold."""

from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from build import ROOT, SCRATCH
from cli import scaffold
import provider_update
import providers
import updates


class ProviderUpdates(unittest.TestCase):
    def setUp(self):
        SCRATCH.mkdir(exist_ok=True)
        temp = tempfile.TemporaryDirectory(dir=SCRATCH)
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.app = self.base / "app"
        self.catalog = self.base / "catalog"
        scaffold(self.app, quiet=True)
        self.original = self.package("money", "1.0.0", files={"views/price.html": "old",
            "migrations/080_currency.sql": "CREATE TABLE currency(code TEXT);"})
        self.add(self.original)

    def cli(self, *args):
        env = {k: v for k, v in os.environ.items() if not k.startswith("VELA_")}
        result = subprocess.run([ROOT / "vela", "web", args[0], self.app, *args[1:]], env=env,
                                text=True, capture_output=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def package(self, name, version, requires=None, files=None):
        directory = self.catalog / f"{name}-{version}"
        directory.mkdir(parents=True)
        (directory / "vela-web.json").write_text(json.dumps({
            "provider": name, "version": version, "requires": requires or {}}))
        (directory / f"{name}.vel").write_text("import context\nfn register() -> Result {\n"
            f'    return context.bind("{name}", "{version}")\n' + "}\n")
        for path, data in (files or {}).items():
            (directory / path).parent.mkdir(exist_ok=True)
            (directory / path).write_text(data)
        return directory

    def replacement(self, version="1.1.0", requires=None):
        return self.package("money", version, requires, {
            "views/price.html": "new", "lang/prices.json": "{}",
            "migrations/080_currency.sql": "CREATE TABLE currency(code TEXT);",
            "migrations/081_codes.sql": "CREATE INDEX by_code ON currency(code);"})

    def add(self, directory):
        with redirect_stdout(io.StringIO()):
            providers.install(self.app, directory, False)

    def reject(self, directory, problem):
        before = updates.snapshot(self.app, False)
        with self.assertRaisesRegex(ValueError, problem):
            provider_update.run(self.app, directory, True)
        self.assertEqual(updates.snapshot(self.app, False), before)

    def test_preview_apply_and_restore(self):
        self.cli("migrate")
        package = self.replacement()
        before = updates.snapshot(self.app, False)
        output = self.cli("package:update", package)
        self.assertIn("Preview only", output)
        self.assertIn("money 1.0.0 -> 1.1.0", output)
        self.assertIn("Add migrations/081_codes.sql", output)
        self.assertEqual(updates.snapshot(self.app, False), before)
        self.cli("package:update", package, "--apply")
        self.assertIn(updates.digest((self.app / "providers.lock").read_bytes()), output)
        self.assertEqual(self.cli("package:list"), "money 1.1.0\n")
        self.assertIn("Verified", self.cli("package:verify"))
        self.assertEqual((self.app / "views/price.html").read_text(), "new")
        self.assertEqual((self.app / "money.vel").read_bytes(), (package / "money.vel").read_bytes())
        self.cli("migrate")
        self.assertIn("current", self.cli("package:update", package))
        (self.app / "views/price.html").unlink()
        self.cli("package:restore", self.catalog)
        self.assertEqual((self.app / "views/price.html").read_text(), "new")
        self.cli("build", "-o", self.base / "server")

    def test_reverse_dependencies_and_catalog_resolution(self):
        self.add(self.package("ledger", "1.0.0", {"money": "^1.0.0"}))
        major = self.replacement("2.0.0")
        self.reject(major, "incompatible")
        self.replacement("1.2.0")
        self.package("unrelated", "1.0.0")
        self.cli("package:update", self.catalog, "--apply")
        self.assertEqual(self.cli("package:list"), "money 1.2.0\nledger 1.0.0\n")
        self.package("ledger", "2.0.0", {"money": "^2.0.0"})
        self.cli("package:update", self.catalog, "--apply")
        self.assertEqual(self.cli("package:list"), "money 2.0.0\nledger 2.0.0\n")
        self.assertFalse((self.app / "unrelated.vel").exists())
        self.cli("package:verify")

    def test_missing_dependency_cycle_and_downgrade(self):
        self.add(self.package("ledger", "1.0.0", {"money": "*"}))
        self.reject(self.replacement("1.1.0", {"missing": "*"}), "incompatible")
        self.reject(self.replacement("1.2.0", {"ledger": "*"}), "cycle")
        self.reject(self.replacement("0.9.0"), "downgrade")
        self.reject(self.package("new_provider", "1.0.0"), "not installed")

    def test_installed_changes_and_same_version_repack(self):
        package = self.replacement()
        module = self.app / "money.vel"
        content = module.read_bytes()
        module.write_text("// application edits")
        self.reject(package, "changed")
        module.unlink()
        self.reject(package, "missing")
        module.write_bytes(content)
        (self.original / "money.vel").write_text("// repacked")
        self.reject(self.original, "differs")
        (self.app / "providers.vel").write_text("// custom registration")
        self.reject(package, "changed")

    def test_migrations_and_file_removal(self):
        package = self.replacement()
        migration = package / "migrations/080_currency.sql"
        migration.write_text("DROP TABLE currency;")
        self.reject(package, "append-only")
        migration.write_bytes((self.original / "migrations/080_currency.sql").read_bytes())
        early = package / "migrations/010_early.sql"
        early.write_text("SELECT 1;")
        self.reject(package, "append-only")
        early.unlink()
        (package / "views/price.html").unlink()
        self.reject(package, "retain")

    def test_application_provider_and_link_collisions(self):
        self.add(self.package("ledger", "1.0.0", files={"views/total.html": "owned"}))
        package = self.replacement()
        for name in ("main.vel", "views/total.html"):
            (package / name).write_text("overwritten")
            self.reject(package, "already exists")
            (package / name).unlink()
        (package / "linked.vel").symlink_to(self.app / "main.vel")
        self.reject(package, "regular local")
        (package / "linked.vel").unlink()
        (self.app / "lang/prices.json").symlink_to(self.base / "absent")
        self.reject(package, "Linked managed path")

    def test_publication_rolls_back_on_failure(self):
        package = self.replacement()
        before = updates.snapshot(self.app, False)
        replace = Path.replace

        def fail(source, target):
            if target.name == "providers.json":
                raise OSError("test I/O failure")
            return replace(source, target)

        with patch.object(Path, "replace", fail), redirect_stdout(io.StringIO()):
            with self.assertRaisesRegex(OSError, "I/O failure"):
                provider_update.run(self.app, package, True)
        self.assertEqual(updates.snapshot(self.app, False), before)
        updates.verify(self.app)

    def test_old_lock_requires_unambiguous_ownership(self):
        self.add(self.package("ledger", "1.0.0", files={"views/total.html": "owned"}))
        registry = self.app / "providers.json"
        entries = json.loads(registry.read_bytes())
        for entry in entries:
            entry.pop("files")
        registry.write_text(json.dumps(entries, indent=2) + "\n")
        hashes = updates.read_lock(self.app)
        hashes["providers.json"] = updates.digest(registry.read_bytes())
        (self.app / updates.PROVIDERS).write_bytes(updates.encode(hashes))
        package = self.replacement()
        self.reject(package, "Ambiguous legacy")
        self.cli("package:update", self.catalog, "--apply")
        self.assertEqual((self.app / "views/total.html").read_text(), "owned")
        self.assertIn("views/price.html", providers.read(self.app)["money"]["files"])
        updates.verify(self.app)


if __name__ == "__main__":
    unittest.main()
