"""Publish into an append-only local registry and pull it through the HTTPS client."""

from contextlib import redirect_stdout
import fcntl
import io
import json
import os
import unittest
from unittest.mock import patch

from cli import scaffold
import provider_catalog as catalog
import registry_publish
import test_provider_remote as remote
import updates


class RegistryPublish(unittest.TestCase):
    # Reuse the synthetic CA, HTTPS file server and provider fixtures without rerunning their tests.
    setUpClass, create, cli, registry = (remote.RemoteProviders.__dict__[k]
                                         for k in ("setUpClass", "create", "cli", "registry"))

    def run_publish(self, source=None, error=None):
        source = source or self.catalog
        with redirect_stdout(io.StringIO()) as out:
            if error:
                with self.assertRaisesRegex(ValueError, error):
                    registry_publish.publish(source, self.store)
                return None
            digest = registry_publish.publish(source, self.store)
        self.assertIn(digest, out.getvalue())
        return digest

    def setUp(self):
        remote.RemoteProviders.setUp(self)
        self.store = self.root / "store"

    def files(self):
        return {p.name: p.read_bytes() for p in self.store.iterdir() if not p.name.startswith(".")}

    def serve(self, server):
        server.values.clear()
        for name, data in self.files().items():
            server.values["/v1/" + name] = (200, data)

    def test_cli_publishes_to_an_explicit_directory(self):
        message = self.cli("package:publish", self.catalog, "--registry", self.store)
        self.assertIn(updates.digest((self.store / "index.json").read_bytes()), message)

    def test_publish_append_and_pull(self):
        first = self.run_publish()
        self.assertEqual(self.files()["index.sha256"], f"{first}  index.json\n".encode())
        self.assertEqual(self.run_publish(), first)
        self.create("money", "2.0.0")
        self.create("ledger", "1.0.0", {"money": "^2.0.0"})
        before = self.files()
        second = self.run_publish()
        after = self.files()
        for name, data in before.items():
            if name not in ("index.json", "index.sha256", "releases.json"):
                self.assertEqual(after[name], data, name)
        self.assertEqual(after[f"index-{first}.json"], before["index.json"])
        self.assertEqual(updates.digest(after["index.json"]), second)
        history = json.loads(after["releases.json"])["releases"]
        self.assertEqual([r["sha256"] for r in history], [first, second])
        self.assertEqual([(a["provider"], a["version"]) for a in history[1]["added"]],
                         [("ledger", "1.0.0"), ("money", "2.0.0")])
        with self.registry() as server:
            self.serve(server)
            base = self.url.rsplit("/", 1)[0]
            old = [base + f"/index-{first}.json", *self.trust, "--sha256", first]
            self.assertEqual(self.cli("package:search", *old).count("\n"), 1)
            self.cli("package:add", self.app, *old, "--provider", "money")
            self.assertEqual(self.cli("package:list", self.app), "money 1.0.0\n")
            self.cli("package:verify", self.app)
            other = self.root / "other"
            scaffold(other, quiet=True)
            options = [self.url, *self.trust, "--sha256", second]
            self.assertIn("ledger 1.0.0", self.cli("package:search", *options))
            self.cli("package:add", other, *options, "--provider", "ledger")
            self.assertEqual(self.cli("package:list", other), "money 2.0.0\nledger 1.0.0\n")
            self.cli("package:verify", other)

    def test_history_limit_preserves_the_previous_registry(self):
        self.run_publish()
        before = self.files()
        self.create("money", "2.0.0")
        with patch.object(registry_publish, "HISTORY_LIMIT", len(before["releases.json"])):
            self.run_publish(error="history exceeds")
        self.assertEqual(self.files(), before)
        self.run_publish()

    def test_limit_counts_published_objects_once(self):
        first = self.run_publish()
        before = self.files()
        package = json.loads(before["index.json"])["packages"][0]
        with patch.object(catalog, "TOTAL_LIMIT", len(before[package["sha256"] + ".json"])):
            self.assertEqual(self.run_publish(), first)
            self.create("money", "2.0.0")
            self.run_publish(error="catalog exceeds")
        self.assertEqual(self.files(), before)

    def test_recover_before_publishing_a_different_version(self):
        with redirect_stdout(io.StringIO()):
            catalog.build(self.catalog, self.store)
        first = updates.digest(self.files()["index.json"])
        self.create("money", "2.0.0")
        second = self.run_publish()
        self.assertEqual(updates.digest(self.files()[f"index-{first}.json"]), first)
        self.create("money", "3.0.0")
        replace = registry_publish.replace

        def interrupt(directory, name, data):
            if name == "releases.json":
                raise OSError("interrupted publish")
            replace(directory, name, data)

        with patch.object(registry_publish, "replace", interrupt), self.assertRaisesRegex(OSError, "interrupted"):
            self.run_publish()
        third = updates.digest(self.files()["index.json"])
        self.create("money", "4.0.0")
        fourth = self.run_publish()
        rows = json.loads(self.files()["releases.json"])["releases"]
        self.assertEqual([r["sha256"] for r in rows], [first, second, third, fourth])
        self.assertEqual([[p["version"] for p in r["added"]] for r in rows],
                         [[f"{v}.0.0"] for v in range(1, 5)])

    def test_rollback_and_missing_older_snapshots_are_refused(self):
        first = self.run_publish()
        self.create("money", "2.0.0")
        self.run_publish()
        self.create("money", "3.0.0")
        head = self.store / "index.json"
        previous = self.store / f"index-{first}.json"
        latest = head.read_bytes()
        head.write_bytes(previous.read_bytes())
        self.run_publish(error="removed or changed")
        head.write_bytes(latest)
        previous.unlink()
        self.run_publish(error="catalog is missing")

    def test_never_overwrites_a_version(self):
        self.run_publish()
        before = self.files()
        (self.catalog / "money-1.0.0" / "money.vel").write_text("fn register() -> Result {\n    return ok\n}\n")
        self.create("money", "1.1.0")
        self.run_publish(error="already published")
        self.assertEqual(before, self.files())

    def test_duplicate_source_versions_are_rejected(self):
        twin = self.root / "twin"
        twin.mkdir()
        (self.catalog / "money-1.0.0").rename(twin / "a")
        (twin / "b").mkdir()
        for name in ("vela-web.json", "money.vel"):
            (twin / "b" / name).write_bytes((twin / "a" / name).read_bytes())
        (twin / "b" / "money.vel").write_text("fn register() -> Result {\n    return ok\n}\n")
        self.run_publish(twin, error="Duplicate")
        self.assertFalse(self.store.exists() and self.files())

    def test_concurrent_publish_is_refused(self):
        self.run_publish()
        before = self.files()
        self.create("money", "2.0.0")
        fd = os.open(self.store / ".publish.lock", os.O_RDWR)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            self.run_publish(error="Another package:publish")
        finally:
            os.close(fd)
        self.assertEqual(before, self.files())
        self.run_publish()

    def test_registry_path_validation(self):
        target = self.root / "elsewhere"
        target.mkdir()
        self.store.symlink_to(target, target_is_directory=True)
        self.run_publish(error="not a link")
        self.store.unlink()
        self.store.write_text("")
        self.run_publish(error="directory")
        self.store.unlink()
        self.store = self.root / "missing" / "store"
        self.run_publish(error="parent")
        self.store = self.root / "store"
        first = self.run_publish()
        index = self.store / "index.json"
        data = index.read_bytes()
        index.unlink()
        (self.root / "fake.json").write_bytes(data)
        index.symlink_to(self.root / "fake.json")
        self.run_publish(error="regular registry file")
        index.unlink()
        index.write_bytes(data.replace(b"1.0.0", b"1.0.1"))
        self.run_publish(error="outside package:publish")
        index.write_bytes(data)
        record = json.loads(data)["packages"][0]["sha256"]
        obj = self.store / f"{record}.json"
        obj.write_bytes(obj.read_bytes() + b" ")
        self.run_publish(error="missing or changed")
        obj.write_bytes(obj.read_bytes()[:-1])
        self.assertEqual(self.run_publish(), first)

    def test_adopts_package_index_output_and_repairs_history(self):
        with redirect_stdout(io.StringIO()):
            catalog.build(self.catalog, self.store)
        first = self.run_publish()
        self.assertEqual(json.loads(self.files()["releases.json"])["releases"][0]["sha256"], first)
        self.create("money", "2.0.0")
        second = self.run_publish()
        # A publish interrupted after index.json is replaced is recorded on the next run.
        history = self.store / "releases.json"
        rows = json.loads(history.read_bytes())
        rows["releases"].pop()
        history.write_bytes(updates.encode(rows))
        self.assertEqual(self.run_publish(), second)
        self.assertEqual([r["sha256"] for r in json.loads(history.read_bytes())["releases"]], [first, second])



if __name__ == "__main__":
    unittest.main()
