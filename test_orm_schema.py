"""Cross-driver migration and typed-record assertions, called from test_orm.py."""

import json
import os
from pathlib import Path
import subprocess
import tempfile

from build import compile_app, compiler_environment
from test_orm_blueprint import verify_blueprint

ROOT = Path(__file__).resolve().parents[2]

MODEL = r'''import orm
import tags_record

fn main() {
    q = tags_record.query(orm.connection(""))
    found = tags_record.where_id(q, i64(1))
    row = tags_record.decode(orm.first(found)?)
    if !row.valid || row.id != i64(1) { fail("Missing typed tag") }
    print(row.label)
    bad = tags_record.decode("{\"id\":\"1\",\"label\":\"invalid integer\"}")
    if bad.valid { fail("Accepted the wrong JSON type") }
    print(orm.count(tags_record.where_label(q, "Reading"))?)
}
'''


def verify_tools(test, database):
    env = {k: v for k, v in os.environ.items() if not k.startswith(("VELA_", "PG", "MYSQL"))}
    env["VELA_DATABASE_URL"] = str(database)
    with tempfile.TemporaryDirectory(dir=test.base) as tmp:
        app = Path(tmp) / "typed"
        def web(command, *args, ok=True):
            result = subprocess.run([ROOT / "vela", "web", command, app, *args], cwd=ROOT, env=env,
                                    capture_output=True, timeout=90, text=True)
            test.assertEqual(result.returncode == 0, ok, result.stderr + result.stdout)
            return result.stdout if ok else result.stderr

        web("new")
        test.assertIn("pending 001_tags.json", web("db:status"))
        test.assertIn("up 001_tags.json", web("db:migrate"))
        test.assertIn("No pending", web("db:migrate"))
        test.assertIn("applied 001_tags.json", web("db:status"))
        test.assertIn("Inserted 2", web("db:seed"))
        test.assertIn("Inserted 0", web("db:seed"))
        verify_blueprint(test, web, app, env)
        web("db:model", "tags")
        web("db:check")
        (app / "main.vel").write_text(MODEL)
        exe = Path(tmp) / "model"
        compile_app(app, exe)
        out = subprocess.check_output([exe], cwd=app, env=env, text=True, timeout=30)
        test.assertEqual(out, "Fieldwork\n1\n")

        (app / "main.vel").write_text(MODEL.replace("i64(1)", '"1"', 1))
        bad = subprocess.run([ROOT / "vela", "check", app / "main.vel", "--json"],
                             env=compiler_environment(env),
                             capture_output=True, text=True, timeout=30)
        test.assertEqual(bad.returncode, 1)
        test.assertEqual(json.loads(bad.stdout)["code"], "type_mismatch")

        versions = app / "database/migrations"
        extra = versions / "002_add_category.json"
        extra.write_text(json.dumps({"up": ["ALTER TABLE tags ADD COLUMN category VARCHAR(60)"],
                                     "down": ["ALTER TABLE tags DROP COLUMN category"]}))
        test.assertIn("up 002", web("db:migrate"))
        test.assertIn("Schema or generated code changed", web("db:check", ok=False))
        # Exercise primary-key discovery on every configured database engine.
        web("db:model", "tags", "--refresh", "--writes")
        web("db:check")
        test.assertIn("fn set_label(", (app / "tags_record.vel").read_text())
        source = (app / "tags_record.vel").read_text()
        test.assertIn("category_is_null: bool", source)
        (app / "tags_record.vel").write_text(source + "// manual edit\n")
        test.assertIn("edited model", web("db:model", "tags", "--refresh", ok=False))

        original = extra.read_text()
        extra.write_text(original + "\n")
        test.assertIn("history changed", web("db:migrate", ok=False))
        extra.write_text(original)
        test.assertIn("down 002", web("db:rollback"))
        extra.unlink()
        broken = versions / "002_bad.json"
        broken.write_text(json.dumps({"up": ["INSERT INTO tags VALUES (3, 'Local')",
                                              "INSERT INTO missing VALUES (1)"],
                                      "down": ["DELETE FROM tags WHERE id = 3"]}))
        test.assertIn("002_bad.json", web("db:migrate", ok=False))
        # If the failed migration committed the first insert, the next migration fails.
        broken.write_text(json.dumps({"up": ["INSERT INTO tags VALUES (3, 'Local')"],
                                      "down": ["DELETE FROM tags WHERE id = 3"]}))
        test.assertIn("up 002", web("db:migrate"))
        test.assertIn("down 001", web("db:rollback", "--steps", "2"))
        test.assertIn("pending 001_tags.json", web("db:status"))

        # A failed DDL batch is either rolled back or visibly marked incomplete.
        broken.write_text(json.dumps({"up": ["CREATE TABLE dispute (id INTEGER PRIMARY KEY)",
                                              "CREATE TABLE dispute (id INTEGER PRIMARY KEY)"],
                                      "down": ["DROP TABLE dispute"]}))
        test.assertIn("002_bad.json", web("db:migrate", ok=False))
        state = web("db:status")
        if str(database).startswith(("mysql://", "mariadb://")):
            test.assertIn("applied 001_tags.json", state)
            test.assertIn("applying 002_bad.json", state)
            test.assertIn("Incomplete migration", web("db:migrate", ok=False))
        else:
            test.assertIn("pending 001_tags.json", state)
            test.assertIn("pending 002_bad.json", state)
