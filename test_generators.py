"""Generate starter files, compile them together, and run against a fresh database."""

import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]

PROGRAM = '''import products_controller
import products_model
import products_factory
import orm
import report_job
import services
import web

fn main() {
    db = arg(1)
    request = web.Request("GET", "/products", "{}", db)
    products_model.create(db, arg(2))?
    index = products_controller.index(request)
    print(index.body)
    detail = products_controller.show(request, "1")
    if detail.status != 200 { fail("missing view") }
    print(detail.body)
    products_model.rename(db, "1", "New title")?
    print(products_model.find(db, "1")?)
    products_model.destroy(db, "1")?
    missing = products_controller.show(request, "1")
    print(missing.status)
    report_job.run(db, arg(3))?
    print(services.notifications(db, "ana")?)
    products_factory.batch(db, 3)?
    products_factory.create(db, 4, "A!_% test")?
    products = orm.table(db, "products")
    filtered = orm.search(products, "title", "!_%")
    print(orm.select(filtered, "title")?)
}
'''


class Generators(unittest.TestCase):
    def setUp(self):
        scratch = ROOT / ".build"
        scratch.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(prefix="generators-", dir=scratch)
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.app = self.base / "My project"
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("VELA_")}
        self.env.update(TMPDIR=tmp.name, PYTHONDONTWRITEBYTECODE="1")
        self.cli("new")

    def cli(self, command, *args, ok=True):
        result = subprocess.run([ROOT / "vela", "web", command, self.app, *args],
                                capture_output=True, text=True, timeout=90, env=self.env)
        self.assertEqual(result.returncode == 0, ok, result.stderr + result.stdout)
        return result.stdout if ok else result.stderr

    def test_existing_schema_names_are_reserved(self):
        self.app = self.base / "Teams"
        self.cli("new", "--teams")
        script = self.app / "migrations/008_custom.sql"
        script.write_text('CREATE VIEW IF NOT EXISTS main."Summaries" AS SELECT id FROM notes;')
        before = {p: p.read_bytes() for p in self.app.rglob("*") if p.is_file()}
        for name in ("auth_users", "team_invoices", "summaries"):
            for command in ("make:resource", "make:migration"):
                self.assertIn("already exists", self.cli(command, name, ok=False))
        self.assertEqual(before, {p: p.read_bytes() for p in self.app.rglob("*") if p.is_file()})
        self.assertFalse((self.app / "storage").exists())

    def test_scaffold_extensions(self):
        original = {p: p.read_bytes() for p in self.app.rglob("*") if p.is_file()}
        self.cli("migrate")
        for kind in ("controller", "job", "model", "migration", "view", "factory"):
            name = "report" if kind == "job" else "products"
            self.assertIn(name, self.cli("make:" + kind, name))
            self.assertIn("already exists", self.cli("make:" + kind, name, ok=False))
        self.assertEqual(original, {p: p.read_bytes() for p in original})
        self.assertIn("_products.sql", self.cli("migrate"))
        (self.app / "main.vel").write_text(PROGRAM)
        binary = self.base / "demo"
        self.cli("build", "-o", binary)
        title = 'São <script>1</script> & "tea"'
        payload = json.dumps({"recipient": "ana", "message": "Ready"})
        result = subprocess.run([binary, self.app / "storage/app.sqlite3", title, payload],
                                cwd=self.app, env=self.env, text=True, timeout=10, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        lines = result.stdout.splitlines()
        self.assertEqual(json.loads(lines[0]), [{"id": 1, "title": title}])
        self.assertEqual(json.loads(lines.pop()), [{"title": "A!_% test"}])
        html = "\n".join(lines[1:-3])
        self.assertIn("São &lt;script&gt;1&lt;/script&gt; &amp; &quot;tea&quot;", html)
        self.assertNotIn("<script>", html)
        self.assertEqual(json.loads(lines[-3])["title"], "New title")
        self.assertEqual(lines[-2], "404")
        self.assertEqual(json.loads(lines[-1])[0]["message"], "Report · Ready")

    def test_no_paths_overwrites_or_early_migrations(self):
        for name in ("../escape", "a/b", "notes.vel", "sql;drop", "sqlite_temp", "", "a" * 49):
            self.assertIn("snake_case", self.cli("make:model", name, ok=False))
        target = self.base / "linked"
        target.mkdir()
        (self.app / "views").rename(self.app / "old_views")
        (self.app / "views").symlink_to(target, target_is_directory=True)
        self.assertIn("linked directory", self.cli("make:view", "new_page", ok=False))
        (self.app / "report_job.vel").symlink_to(target / "empty")
        self.assertIn("already exists", self.cli("make:job", "report", ok=False))
        self.assertFalse(list(target.iterdir()))
        (self.app / "migrations/999_boundary.sql").write_text("SELECT 1;")
        self.assertIn("Cannot safely append", self.cli("make:migration", "products", ok=False))


if __name__ == "__main__":
    unittest.main()
