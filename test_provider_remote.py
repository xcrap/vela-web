"""Publish and consume HTTPS providers in a disposable app and private test CA."""

from contextlib import contextmanager, redirect_stdout
import io
import json
import os
from pathlib import Path
import ssl
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from build import ROOT, SCRATCH
from cli import scaffold
from test_services import fixture, Relay
from test_services_production import certificates
import provider_remote
import provider_update
import updates


class Files(Relay):
    def handle(self):
        path = self.rfile.readline().decode().split()[1]
        token = None
        for line in self.rfile:
            if line == b"\r\n":
                break
            name, _, value = line.partition(b":")
            if name.lower() == b"authorization":
                token = value.strip()
        self.server.commands.append(path)
        if hasattr(self.server, "before_response"):
            self.server.before_response(path)
        status, body = self.server.values.get(path, (404, b""))
        if token != getattr(self.server, "required_token", None):
            status, body = 401, b"wrong credentials"
        self.wfile.write(f"HTTP/1.1 {status} Fixture\r\nContent-Length: {len(body)}\r\n"
                         f"Location: /redirect\r\nConnection: close\r\n\r\n".encode() + body)


class RemoteProviders(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        SCRATCH.mkdir(exist_ok=True)
        ca = tempfile.TemporaryDirectory(dir=SCRATCH)
        cls.addClassCleanup(ca.cleanup)
        cls.context = certificates(Path(ca.name))
        cls.ca = Path(ca.name) / "ca.pem"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=SCRATCH)
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.app = self.root / "app"
        self.catalog = self.root / "catalog"
        scaffold(self.app, quiet=True)
        self.create("money", "1.0.0")

    def create(self, name, version, requires=None):
        folder = self.catalog / f"{name}-{version}"
        folder.mkdir(parents=True)
        (folder / "vela-web.json").write_text(json.dumps({
            "provider": name, "version": version, "requires": requires or {}}))
        (folder / f"{name}.vel").write_text("import context\nfn register() -> Result {\n"
            f'    return context.bind("{name}", "{version}")\n' + "}\n")
        return folder

    def cli(self, *args, error=None):
        result = subprocess.run([ROOT / "vela", "web", *args], text=True, capture_output=True,
                                env={k: v for k, v in os.environ.items() if not k.startswith("VELA_")}, timeout=60)
        self.assertEqual(result.returncode == 0, error is None, (result.stderr, result.stdout))
        if error:
            self.assertNotIn("Traceback", result.stderr)
            self.assertIn(error, result.stderr)
        return result.stdout

    def publish(self, server, name="release"):
        out = self.root / name
        output = self.cli("package:index", self.catalog, "-o", out)
        for file in out.iterdir():
            server.values["/v1/" + file.name] = (200, file.read_bytes())
        pin = updates.digest(server.values["/v1/index.json"][1])
        self.assertIn(pin, output)
        return pin

    @contextmanager
    def registry(self):
        with fixture(Files) as server:
            server.context = self.context
            self.url = f"https://127.0.0.1:{server.server_address[1]}/v1/index.json"
            self.trust = ["--ca-file", self.ca]
            yield server

    def test_select_dependencies_restore_and_update(self):
        self.create("money", "2.0.0")
        self.create("ledger", "1.0.0", {"money": "^1.0.0"})
        self.create("ledger", "2.0.0", {"money": "3.0.0"})
        self.create("extra", "1.0.0")
        with self.registry() as server:
            pin = self.publish(server)
            self.assertEqual(pin, self.publish(server, "second"))
            options = [self.url, *self.trust, "--sha256", pin]
            self.assertIn("ledger 2.0.0", self.cli("package:search", *options))
            self.assertEqual(server.commands, ["/v1/index.json"])
            self.cli("package:add", self.app, *options, "--provider", "ledger")
            self.assertEqual(self.cli("package:list", self.app), "money 1.0.0\nledger 1.0.0\n")
            self.assertEqual(len(server.commands), 4)
            self.assertFalse((self.app / "extra.vel").exists())
            self.cli("package:verify", self.app)
            self.cli("build", self.app, "-o", self.root / "server")
            self.create("ledger", "2.1.0", {"money": "^2.0.0"})
            pin = self.publish(server, "next")
            options = [self.url, *self.trust, "--sha256", pin]
            before = updates.snapshot(self.app, False)
            self.assertIn("Update ledger 1.0.0 -> 2.1.0", self.cli("package:update", self.app, *options))
            self.assertEqual(before, updates.snapshot(self.app, False))
            self.cli("package:update", self.app, *options, "--apply")
            self.assertEqual(self.cli("package:list", self.app), "money 2.0.0\nledger 2.1.0\n")
            wanted = updates.snapshot(self.app, False)
            (self.app / "ledger.vel").unlink()
            (self.app / "providers.vel").unlink()
            del server.values["/v1/index.json"]
            server.commands.clear()
            self.cli("package:restore", self.app, self.url, *self.trust)
            self.assertEqual(wanted, updates.snapshot(self.app, False))
            self.assertEqual(len(server.commands), 1)
            self.cli("package:verify", self.app)

    def test_private_catalog_and_offline_repair(self):
        cache = self.root / "cache"
        with self.registry() as server, patch.dict(os.environ, {"TEST_REGISTRY_READ": "synthetic-token"}):
            server.required_token = b"Bearer synthetic-token"
            pin = self.publish(server)
            opts = [self.url, "--sha256", pin, "--cache", cache]
            self.cli("package:search", *opts, *self.trust, error="HTTP 401")
            self.cli("package:add", self.app, *opts, *self.trust, "--token-env", "TEST_REGISTRY_READ",
                     "--provider", "money")
            self.assertEqual(len(server.commands), 3)
            for file in [self.app / "providers.lock", *cache.glob("*.json")]:
                self.assertNotIn(b"synthetic-token", file.read_bytes())
            self.assertEqual(len(list(cache.glob("*.json"))), 2)
            original = updates.snapshot(self.app, False)
            (self.app / "money.vel").unlink()
            self.cli("package:restore", self.app, self.url, "--cache", cache, "--offline")
            self.assertEqual(original, updates.snapshot(self.app, False))
            self.cli("package:verify", self.app)
            self.assertEqual(len(server.commands), 3)
        # A fresh app can consume both the index and its objects after the server exits.
        other = self.root / "other"
        scaffold(other, quiet=True)
        self.cli("package:discover", other, *opts, "--offline")
        self.assertEqual(self.cli("package:list", other), "money 1.0.0\n")
        self.assertIn("money 1.0.0", self.cli("package:search", *opts, "--offline"))

    def test_cache_integrity_and_offline_misses(self):
        cache = self.root / "cache"
        before = updates.snapshot(self.app, False)
        with self.registry() as server:
            pin = self.publish(server)
            opts = [self.url, "--sha256", pin, "--cache", cache]
            self.cli("package:search", self.url, "--sha256", pin, "--offline", error="--cache")
            self.cli("package:search", *opts, "--offline", error="not cached")
            self.assertFalse(cache.exists())
            self.cli("package:search", *opts, *self.trust)
            self.cli("package:update", self.app, *opts, "--offline", "--token-env", "NEVER", error="--offline")
            self.cli("package:discover", self.app, *opts, "--offline", error="not cached")
            index = cache / (pin + ".json")
            index.write_bytes(b"{}")
            self.cli("package:search", *opts, *self.trust, error="SHA-256")
            index.unlink()
            index.symlink_to(self.root / "release" / "index.json")
            self.cli("package:search", *opts, "--offline", error="regular file")
            self.cli("package:discover", self.app, self.catalog, "--cache", cache, error="HTTPS URL")
            self.cli("package:discover", self.app, self.url, "--sha256", pin, "--cache", self.app / "objects",
                     error="outside the application")
            self.assertEqual(server.commands, ["/v1/index.json"])
        self.assertEqual(before, updates.snapshot(self.app, False))

    def test_private_catalog_requires_explicit_token(self):
        with self.registry() as server, patch.dict(os.environ, {"TEST_REGISTRY_READ": "bad\nvalue"}):
            opts = [self.url, "--sha256", self.publish(server), *self.trust]
            for name in ("", "NO_TEST_REGISTRY_TOKEN", "TEST_REGISTRY_READ", "Invalid-Name"):
                self.cli("package:search", *opts, "--token-env", name, error="token")
            self.assertFalse(server.commands)

    def test_explicit_trust_precedes_install(self):
        before = updates.snapshot(self.app, False)
        with self.registry() as server:
            pin = self.publish(server)
            self.cli("package:search", self.url, error="--sha256")
            for invalid in [self.url.replace("https:", "http:"), self.url + "?token=123",
                            self.url.replace("://", "://user@"), self.url + "#notes"]:
                self.cli("package:search", invalid, "--sha256", pin, error="HTTPS")
            self.assertFalse(server.commands)
            failures = []
            def on_failure(request, address):
                import sys
                if not isinstance(sys.exc_info()[1], (ssl.SSLError, ConnectionError)):
                    failures.append(sys.exc_info()[1])
            server.handle_error = on_failure
            self.cli("package:search", self.url, "--sha256", pin, error="CERTIFICATE_VERIFY_FAILED")
            self.assertFalse(server.commands)
            self.cli("package:discover", self.app, self.url, *self.trust, "--sha256", "0" * 64, error="SHA-256")
            server.values["/v1/index.json"] = (302, b"")
            self.cli("package:discover", self.app, self.url, *self.trust, "--sha256", pin, error="HTTP 302")
            server.values["/v1/index.json"] = (200, b"a" * 1048577)
            self.cli("package:discover", self.app, self.url, *self.trust, "--sha256", pin, error="size limit")
            self.assertEqual(server.commands, ["/v1/index.json"] * 3)
            self.assertFalse(failures)
        self.assertEqual(before, updates.snapshot(self.app, False))

    def test_content_mismatch_and_restore_protection(self):
        second = self.create("receipts", "1.0.0", {"money": "*"})
        (second / "views").mkdir()
        (second / "views/total.html").write_text("São Jorge")
        with self.registry() as server:
            pin = self.publish(server)
            index = json.loads(server.values["/v1/index.json"][1])
            key = "/v1/" + index["packages"][1]["sha256"] + ".json"
            original = server.values[key]
            server.values[key] = (200, original[1] + b" ")
            install = ["package:discover", self.app, self.url, *self.trust, "--sha256", pin]
            before = updates.snapshot(self.app, False)
            self.cli(*install, error="SHA-256")
            self.assertEqual(before, updates.snapshot(self.app, False))
            server.values[key] = original
            self.cli(*install)
            self.assertEqual((self.app / "views/total.html").read_text(), "São Jorge")
            (self.app / "money.vel").unlink()
            (self.app / "receipts.vel").unlink()
            before = updates.snapshot(self.app, False)
            server.values[key] = (404, b"")
            self.cli("package:restore", self.app, self.url, *self.trust, error="HTTP 404")
            self.assertEqual(before, updates.snapshot(self.app, False))
            server.values[key] = original
            self.cli("package:restore", self.app, self.url, *self.trust)
            (self.app / "views/total.html").write_text("custom")
            server.commands.clear()
            self.cli("package:restore", self.app, self.url, *self.trust, error="local changes")
            self.assertFalse(server.commands)

    def test_pinned_input_still_validates_file_paths(self):
        with self.registry() as server:
            self.publish(server)
            index = json.loads(server.values["/v1/index.json"][1])
            entry = index["packages"][0]
            contents = json.loads(server.values["/v1/" + entry["sha256"] + ".json"][1])
            for bad in ("../escape.vel", "/root.vel", "views/../index.html", "providers.vel",
                        "Money.vel", "views/a\\b.html", "storage/app.sqlite3"):
                with self.subTest(path=bad):
                    body = updates.encode({**contents, "files": {**contents["files"], bad: "bad"}})
                    entry["sha256"] = updates.digest(body)
                    raw = updates.encode(index)
                    server.values["/v1/" + entry["sha256"] + ".json"] = (200, body)
                    server.values["/v1/index.json"] = (200, raw)
                    before = updates.snapshot(self.app, False)
                    self.cli("package:discover", self.app, self.url, *self.trust,
                             "--sha256", updates.digest(raw), error="Invalid provider file")
                    self.assertEqual(before, updates.snapshot(self.app, False))
            self.assertFalse((self.root / "escape.vel").exists())

    def test_concurrent_lock_replacement_stops_install_and_restore(self):
        with self.registry() as server:
            self.create("receipts", "1.0.0")
            pin = self.publish(server)
            options = [self.url, *self.trust, "--sha256", pin]
            self.cli("package:add", self.app, *options, "--provider", "money")

            def replace_lock(path):
                if not path.endswith("/index.json"):
                    lock = self.app / "providers.lock"
                    lock.write_bytes(lock.read_bytes() + b" ")

            server.before_response = replace_lock
            self.cli("package:add", self.app, *options, "--provider", "receipts", error="lock changed")
            self.assertFalse((self.app / "receipts.vel").exists())
            (self.app / "money.vel").unlink()
            self.cli("package:restore", self.app, self.url, *self.trust, error="lock changed")
            self.assertFalse((self.app / "money.vel").exists())

    def test_read_only_original_survives_failed_update(self):
        with self.registry() as server:
            pin = self.publish(server)
            self.cli("package:discover", self.app, self.url, *self.trust, "--sha256", pin)
            module = self.app / "money.vel"
            module.chmod(0o444)
            original = module.stat()
            before = updates.snapshot(self.app, False)
            package = self.create("money", "2.0.0")
            (package / "migrations").mkdir()
            (package / "migrations/090_prices.sql").write_text("CREATE TABLE prices(id INTEGER);")
            registry = provider_remote.Registry(self.url, self.ca, self.publish(server, "upgrade"))
            replace = Path.replace

            def fail(source, target):
                if target == self.app / "providers.json":
                    raise OSError("simulated publication failure")
                return replace(source, target)

            with patch.object(Path, "replace", fail), redirect_stdout(io.StringIO()):
                with self.assertRaisesRegex(OSError, "simulated publication failure"):
                    provider_update.run(self.app, registry, True)
            self.assertEqual(updates.snapshot(self.app, False), before)
            self.assertEqual(module.stat().st_mode, original.st_mode)
            self.assertEqual(module.stat().st_ino, original.st_ino)
            updates.verify(self.app)

    def test_migrations_changed_during_download(self):
        first = self.catalog / "money-1.0.0/migrations"
        first.mkdir()
        (first / "090_prices.sql").write_text("CREATE TABLE prices(id INTEGER);")
        later = self.app / "migrations/100_local.sql"

        def add_later(path):
            if not path.endswith("/index.json"):
                later.write_text("CREATE TABLE local(id INTEGER);")

        with self.registry() as server:
            def reject(*args):
                before = updates.snapshot(self.app, False)
                server.before_response = add_later
                self.cli(*args, error="Migration inventory changed")
                del server.before_response
                later.unlink()
                self.assertEqual(updates.snapshot(self.app, False), before)

            pin = self.publish(server)
            install = ["package:discover", self.app, self.url, *self.trust, "--sha256", pin]
            reject(*install)
            self.cli(*install)
            second = self.create("money", "2.0.0") / "migrations"
            second.mkdir()
            (second / "090_prices.sql").write_bytes((first / "090_prices.sql").read_bytes())
            (second / "091_codes.sql").write_text("CREATE INDEX codes ON prices(id);")
            pin = self.publish(server, "upgrade")
            reject("package:update", self.app, self.url, *self.trust, "--sha256", pin, "--apply")
            (self.app / "migrations/090_prices.sql").unlink()
            reject("package:restore", self.app, self.url, *self.trust)
            # Exact restoration of an older locked migration remains possible.
            add_later("local")
            self.cli("package:restore", self.app, self.url, *self.trust)
            self.cli("package:verify", self.app)

    def test_restore_one_provider_at_a_time(self):
        self.create("receipts", "1.0.0", {"money": "*"})
        with self.registry() as server:
            pin = self.publish(server)
            self.cli("package:discover", self.app, self.url, *self.trust, "--sha256", pin)
            (self.app / "money.vel").unlink()
            (self.app / "receipts.vel").unlink()
            server.commands.clear()
            restore = ["package:restore", self.app, self.url, *self.trust, "--provider"]
            self.cli(*restore, "missing", error="No locked providers")
            self.assertFalse(server.commands)
            self.cli(*restore, "money")
            self.assertEqual(len(server.commands), 1)
            self.assertTrue((self.app / "money.vel").is_file())
            self.assertFalse((self.app / "receipts.vel").exists())
            self.cli(*restore, "receipts")
            self.assertEqual(len(server.commands), 2)
            self.cli("package:verify", self.app)

    def test_source_pinning_and_mixed_restore(self):
        package = self.root / "local"
        package.mkdir()
        (package / "vela-web.json").write_text('{"provider":"tax"}')
        (package / "tax.vel").write_text("fn register() -> Result { return success(\"\") }")
        self.cli("package:add", self.app, package)
        self.create("tax", "2.0.0")
        self.create("money", "2.0.0")
        with self.registry() as server:
            pin = self.publish(server)
            options = [self.url, *self.trust, "--sha256", pin]
            self.cli("package:add", self.app, *options, "--provider", "money", "--version", "^1.0.0")
            self.assertEqual(self.cli("package:list", self.app), "money 1.0.0\ntax 1.0.0\n")
            self.cli("package:update", self.app, *options, "--apply")
            self.assertEqual(self.cli("package:list", self.app), "money 2.0.0\ntax 1.0.0\n")
            # Exercise mixed recovery with a local lock predating file ownership.
            metadata = self.app / "providers.json"
            entries = json.loads(metadata.read_text())
            del entries[1]["files"]
            metadata.write_text(json.dumps(entries))
            hashes = updates.read_lock(self.app)
            hashes["providers.json"] = updates.digest(metadata.read_bytes())
            (self.app / "providers.lock").write_bytes(updates.encode(hashes))
            (self.app / "money.vel").unlink()
            (self.app / "tax.vel").unlink()
            wrong = self.url.replace("/v1/", "/v2/")
            server.commands.clear()
            self.cli("package:restore", self.app, wrong, *self.trust, error="No locked providers")
            self.assertFalse(server.commands)
            self.cli("package:restore", self.app, self.url, *self.trust)
            self.assertFalse((self.app / "tax.vel").exists())
            self.cli("package:restore", self.app, package)
            self.cli("package:verify", self.app)


if __name__ == "__main__":
    unittest.main()
