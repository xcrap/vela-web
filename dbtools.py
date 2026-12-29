"""Transactional SQL migrations and model generation for Vela Web."""

from contextlib import contextmanager, nullcontext
from hashlib import sha256
import json
import math
import os
from pathlib import Path
import re
import subprocess
import tempfile

from build import compiler_environment, compile_app
from dbschema import Blueprint, identifier, quoted

HERE = Path(__file__).resolve().parent


def add_commands(commands, *, packaged=False):
    for name, description in (
        ("db:make", "generate a reversible application table migration"),
        ("db:plan", "preview application migrations as SQL without opening a database"),
        ("db:migrate", "apply versioned application migrations"),
        ("db:rollback", "reverse recent application migrations"),
        ("db:seed", "insert the application seed data"),
        ("db:status", "list applied and pending migrations"),
        ("db:model", "generate a checked Vela record and typed filters"),
        ("db:check", "compare generated records to the live schema"),
    ):
        if packaged and name in ("db:model", "db:check", "db:make", "db:plan"):
            continue
        command = commands.add_parser(name, help=description)
        command.set_defaults(dbtool=True)
        if name not in ("db:make", "db:plan"):
            command.add_argument("--storage", type=Path)
        command.add_argument("app", type=Path, nargs="?", default=Path.cwd())
        if name == "db:plan":
            command.add_argument("--dialect", choices=("sqlite", "mysql", "postgres"), default="sqlite")
        if name == "db:make":
            command.add_argument("table")
            command.add_argument("--add", action="append", default=[], metavar="COLUMN:TYPE")
        if name == "db:rollback":
            command.add_argument("--steps", type=int, default=1)
        if name == "db:model":
            command.add_argument("table")
            command.add_argument("--refresh", action="store_true", help="regenerate an unchanged generated file")
            command.add_argument("--writes", action="store_true", help="include typed drafts and model writes")

# The compiled driver speaks JSON lines on private pipes. URLs never enter argv.
DRIVER = """extern fn ormConnection(fallback: string) -> string
extern fn ormConsole(database: string) -> Result

fn main() {
    ormConsole(ormConnection(arg(1)))?
}
"""
ROOT = HERE.parents[1]
LEDGER = """CREATE TABLE IF NOT EXISTS _vx_versions (
    name VARCHAR(150) PRIMARY KEY,
    digest CHAR(64) NOT NULL,
    phase VARCHAR(12) NOT NULL
)"""
DIALECTS = {"postgres": "postgres", "postgresql": "postgres", "mysql": "mysql", "mariadb": "mysql"}


class Session:
    def __init__(self, process, dialect):
        self.process = process
        self.dialect = dialect

    def request(self, **frame):
        self.process.stdin.write(json.dumps(frame, allow_nan=False) + "\n")
        self.process.stdin.flush()
        output = self.process.stdout.readline()
        if not output:
            raise ValueError("Database driver exited before replying")
        reply = json.loads(output)
        if "error" in reply:
            raise ValueError(reply["error"])
        return reply["value"]

    def sql(self, sql, *args, read=False):
        # Only internal statements use placeholders. Migration SQL passes through intact.
        if args and self.dialect == "postgres":
            numbers = iter(range(1, len(args) + 1))
            sql = re.sub(r"\?", lambda _: f"${next(numbers)}", sql)
        values = [None if x is None else str(x) for x in args]
        return self.request(sql=sql, args=values, read=read)

    def rows(self, sql, *values):
        return self.sql(sql, *values, read=True)

    @contextmanager
    def transaction(self):
        self.request(transaction="begin")
        try:
            yield
        except BaseException:
            self.request(transaction="rollback")
            raise
        self.request(transaction="commit")

    def lock(self):
        # Session locks release even on failure when the CLI closes the pipe.
        if self.dialect == "postgres":
            held = self.rows("SELECT pg_try_advisory_lock(20380127) AS held")[0]["held"]
        elif self.dialect == "mysql":
            held = self.rows("SELECT GET_LOCK(CONCAT('vx:', LEFT(DATABASE(),60)), 5) AS held")[0]["held"]
        else:
            return  # BEGIN IMMEDIATE serializes SQLite migrations.
        if held != 1:
            raise ValueError("Another process is migrating this database")


@contextmanager
def session(app, local, bundled=False):
    url = os.environ.get("VELA_DATABASE_URL", "")
    dialect = DIALECTS.get(url.partition("://")[0]) if "://" in url else "sqlite"
    if not dialect:
        raise ValueError("Expected SQLite path, postgresql:// or mysql://")
    scratch = ROOT / ".build"
    if not bundled:
        scratch.mkdir(exist_ok=True)
    with nullcontext() if bundled else tempfile.TemporaryDirectory(prefix="db-tools-", dir=scratch) as work:
        if bundled:
            command = [app / "server", "--database-console", local]
        else:
            source = Path(work)
            program = source / "database"
            (source / "main.vel").write_text(DRIVER, encoding="utf-8")
            compile_app(source, program)
            command = [program, local]
        with subprocess.Popen(command, cwd=app, text=True, encoding="utf-8",
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE) as process:
            try:
                yield Session(process, dialect)
            finally:
                process.stdin.close()
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
            if process.returncode:
                raise ValueError("Database driver exited with an error")


def record_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"Duplicate key {key}")
        if isinstance(value, float) and not math.isfinite(value):
            raise ValueError(f"Nonfinite number in {key}")
        result[key] = value
    return result


def records(app, folder):
    path = app / "database" / folder
    if path.is_symlink() or path.parent.is_symlink():
        raise ValueError(f"Refusing a linked directory: {path}")
    if not path.is_dir():
        raise ValueError(f"Expected {path}")
    for file in sorted(path.glob("*.json")):
        if file.is_symlink() or not file.is_file() or not re.fullmatch(r"[a-z0-9_]{1,140}\.json", file.name):
            raise ValueError(f"Expected a regular lowercase JSON file: {file}")
        content = file.read_bytes()
        try:
            doc = json.loads(content.decode("utf-8"), object_pairs_hook=record_object)
        except ValueError as exc:
            raise ValueError(f"{file.name}: {exc}") from exc
        if not isinstance(doc, dict):
            raise ValueError(f"{file.name}: expected a JSON object")
        yield file.name, doc, sha256(content).hexdigest()


def migrations(app, dialect):
    allowed = re.compile(r"(CREATE\s+(UNIQUE\s+)?(TABLE|INDEX)|ALTER\s+TABLE|DROP\s+(TABLE|INDEX)|"
                         r"INSERT\s+INTO|UPDATE|DELETE\s+FROM)\s", re.I)
    plan = []
    for name, spec, digest in records(app, "migrations"):
        if set(spec) == {"schema"}:
            try:
                steps = Blueprint(dialect).build(spec["schema"])
            except ValueError as exc:
                raise ValueError(f"{name}: {exc}") from exc
            plan.append((name, digest, steps))
            continue
        if spec.keys() - {"up", "down", "postgres", "mysql", "sqlite"}:
            raise ValueError(f"{name}: unknown migration keys")
        steps = spec.get(dialect, spec)
        for direction in ("up", "down"):
            statements = steps.get(direction) if isinstance(steps, dict) else None
            if (not isinstance(statements, list) or not statements or
                    any(not isinstance(q, str) or not allowed.match(q.lstrip()) for q in statements)):
                raise ValueError(f"{name}: expected an array of schema or data statements in {direction}")
        plan.append((name, digest, steps))
    return plan


def applied(db):
    catalog = {
        "sqlite": "SELECT name FROM sqlite_master WHERE type = 'table' AND name = '_vx_versions'",
        "postgres": "SELECT 1 FROM information_schema.tables WHERE table_schema = current_schema() AND table_name = '_vx_versions'",
        "mysql": "SELECT 1 FROM information_schema.tables WHERE table_schema = DATABASE() AND table_name = '_vx_versions'",
    }
    if not db.rows(catalog[db.dialect]):
        return []
    # Filename order must be independent of the database collation.
    return sorted(db.rows("SELECT name, digest, phase FROM _vx_versions"), key=lambda row: row["name"])


def change(db, entry, direction):
    name, digest, steps = entry
    sql = steps[direction]
    # MySQL commits schema statements implicitly. Leave an explicit in-progress
    # row if a crash or SQL failure occurs before all steps are accounted for.
    ddl = any(re.match(r"\s*(CREATE|ALTER|DROP)\b", q, re.I) for q in sql)
    transactional = db.dialect == "mysql" and not ddl
    try:
        with db.transaction() if transactional else nullcontext():
            if direction == "up":
                db.sql("INSERT INTO _vx_versions(name, digest, phase) VALUES (?, ?, 'applying')", name, digest)
            else:
                db.sql("UPDATE _vx_versions SET phase='reverting' WHERE name=?", name)
            for statement in sql:
                db.sql(statement)
            if direction == "up":
                db.sql("UPDATE _vx_versions SET phase='applied' WHERE name=?", name)
            else:
                db.sql("DELETE FROM _vx_versions WHERE name=?", name)
    except ValueError as exc:
        raise ValueError(f"{name} ({direction}): {exc}") from exc


def seed(db, app):
    created = 0
    for name, data, _ in records(app, "seeds"):
        table = quoted(db, data.get("table"))
        rows = data.get("rows")
        if not isinstance(rows, list) or set(data) != {"table", "rows"}:
            raise ValueError(f"{name}: expected table and rows")
        for row in rows:
            if (not isinstance(row, dict) or not 1 <= len(row) <= 64 or
                    type(row.get("id")) not in (str, int) or
                    any(type(v) not in (str, int, bool, float, type(None)) for v in row.values())):
                raise ValueError(f"{name}: expected a scalar row with an explicit id")
            columns = ", ".join(quoted(db, key) for key in row)
            if db.rows(f"SELECT id FROM {table} WHERE id=?", row["id"]):
                continue
            marks = ", ".join("?" for _ in row)
            values = [int(value) if type(value) is bool else value for value in row.values()]
            created += db.sql(f"INSERT INTO {table} ({columns}) VALUES ({marks})", *values)
    return f"Inserted {created} seed rows"


def migrate(db, app, command, steps=1):
    plan = migrations(app, db.dialect)
    if command != "db:status":
        db.lock()
    if command == "db:migrate":
        db.sql(LEDGER)
    batch = (db.dialect != "mysql" and command != "db:status") or command == "db:seed"
    with db.transaction() if batch else nullcontext():
        history = applied(db)
        if [(r["name"], r["digest"]) for r in history] != [(n, d) for n, d, _ in plan[:len(history)]]:
            raise ValueError("Migration history changed. Restore the original files before proceeding.")
        pending = plan[len(history):]
        if command == "db:status":
            return "\n".join([f"{r['phase']} {r['name']}" for r in history] +
                             [f"pending {name}" for name, _, _ in pending]) or "No migrations"
        for row in history:
            if row["phase"] != "applied":
                raise ValueError(f"Incomplete migration {row['name']} ({row['phase']}). Inspect the schema before retrying.")
        if command == "db:seed":
            if pending:
                raise ValueError("Run db:migrate before seeding")
            return seed(db, app)
        if command == "db:rollback":
            if not 1 <= steps <= len(history):
                raise ValueError("Choose a positive --steps within the applied migration count")
            entries = reversed(plan[len(history)-steps:len(history)])
            direction = "down"
        else:
            entries = pending
            direction = "up"
        changed = []
        for entry in entries:
            change(db, entry, direction)
            changed.append(f"{direction} {entry[0]}")
        return "\n".join(changed) or "No pending migrations"


def make_migration(app, table, additions):
    identifier(table)
    existing = [name for name, _, _ in records(app, "migrations")]
    last = existing[-1] if existing else "000"
    prefix = last.partition("_")[0]
    if not prefix.isdigit():
        raise ValueError("Use numbered migrations before generating a new one")
    columns = {}
    for pair in additions:
        column, _, kind = pair.partition(":")
        if identifier(column) in columns or not kind:
            raise ValueError("Expected distinct COLUMN:TYPE options")
        columns[column] = {"type": kind, "nullable": True}
    action = ({"alter": table, "add": columns} if additions else
              {"create": table, "columns": {"id": "id", "title": "string"}, "timestamps": True})
    for dialect in ("mysql", "postgres", "sqlite"):
        Blueprint(dialect).build([action])
    number = str(int(prefix) + 1).zfill(len(prefix))
    verb = "alter" if additions else "create"
    name = f"{number}_{verb}_{table}.json"
    if name <= last or len(name) > 145:
        raise ValueError("Choose a filename ordered after the latest migration")
    path = app / "database/migrations" / name
    with path.open("x", encoding="utf-8") as file:
        json.dump({"schema": [action]}, file, indent=2)
        file.write("\n")
    print(f"Generated {path}")


def run(args, app, local, bundled=False):
    if args.command == "db:make":
        return make_migration(app, args.table, args.add)
    if args.command == "db:plan":
        plan = migrations(app, args.dialect)
        print(json.dumps([{"file": name, "up": steps["up"], "down": steps["down"]}
                          for name, _, steps in plan], indent=2))
        return
    target = os.getenv("VELA_DATABASE_URL") or str(local)
    if args.command == "db:status" and "://" not in target and not (app / target).exists():
        plan = migrations(app, "sqlite")
        print("\n".join(f"pending {name}" for name, _, _ in plan) or "No migrations")
        return
    if args.command == "db:migrate" and not os.getenv("VELA_DATABASE_URL"):
        local.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if not local.exists():
            os.close(os.open(local, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
    with session(app, local, bundled) as db:
        if args.command in ("db:model", "db:check"):
            return models(db, app, getattr(args, "table", None), getattr(args, "refresh", False),
                          getattr(args, "writes", False))
        print(migrate(db, app, args.command, getattr(args, "steps", 1)))


def columns(db, table):
    """Read column order, type and nullability using bound table names."""
    catalog = {
        "sqlite": 'SELECT name, type AS declared, "notnull" OR pk > 0 AS required FROM pragma_table_info(?) ORDER BY cid',
        "postgres": """SELECT column_name AS name, data_type AS declared, is_nullable = 'NO' AS required
            FROM information_schema.columns WHERE table_schema=current_schema() AND table_name=?
            ORDER BY ordinal_position""",
        "mysql": """SELECT column_name AS name, column_type AS declared, is_nullable = 'NO' AS required
            FROM information_schema.columns WHERE table_schema=DATABASE() AND table_name=?
            ORDER BY ordinal_position""",
    }
    fields = db.rows(catalog[db.dialect], identifier(table))
    if not fields:
        raise ValueError(f"No columns found for {table}")
    for field in fields:
        identifier(field["name"])
        declared = field["declared"].lower().split("(")[0].strip()
        if declared in ("boolean", "bool") or field["declared"].lower() == "tinyint(1)":
            field["type"] = "bool"
        elif declared in ("integer", "tinyint", "smallint", "mediumint", "int", "bigint", "int8", "int4", "int2"):
            field["type"] = "i64"
        elif declared in ("varchar", "character varying", "character", "char", "text", "tinytext", "mediumtext", "longtext",
                          "date", "datetime", "time", "timestamp", "time without time zone", "time with time zone",
                          "timestamp without time zone", "timestamp with time zone", "uuid", "json", "jsonb"):
            field["type"] = "string"
        else:
            raise ValueError(f"Unsupported field type: {field['name']} {field['declared']}")
        field["required"] = bool(field["required"])
    return fields


def check_write_key(db, table):
    """The lifecycle helpers require a unique scalar ID for scoped writes."""
    catalog = {
        "sqlite": 'SELECT name FROM pragma_table_info(?) WHERE pk > 0 ORDER BY pk',
        "postgres": """SELECT k.column_name AS name FROM information_schema.key_column_usage k
            JOIN information_schema.table_constraints c ON c.constraint_schema=k.constraint_schema
            AND c.constraint_name=k.constraint_name AND c.table_name=k.table_name
            WHERE k.table_schema=current_schema() AND k.table_name=? AND c.constraint_type='PRIMARY KEY'
            ORDER BY k.ordinal_position""",
        "mysql": """SELECT column_name AS name FROM information_schema.key_column_usage
            WHERE table_schema=DATABASE() AND table_name=? AND constraint_name='PRIMARY'
            ORDER BY ordinal_position""",
    }
    keys = db.rows(catalog[db.dialect], identifier(table))
    if [row["name"] for row in keys] != ["id"]:
        raise ValueError("Typed writes need id as the sole primary key")


def write_methods(table, fields, timestamps):
    """Generate a model-specific draft and validate even directly constructed drafts."""
    kinds = {identifier(f["name"]): f["type"] for f in fields}
    key = kinds.get("id")
    if key not in ("string", "i64"):
        raise ValueError("Typed writes need an integer or text id")
    encode = "text(id)" if key == "i64" else "id"
    generated = {"id", "rowid", "oid", "created_at", "updated_at"}
    methods = ["struct Draft {", "    fields: string", "}", "",
               "fn draft() -> Draft {", '    return Draft("{}")', "}", ""]
    checks = []
    projection = ["id"]
    for field in fields:
        name, kind = field["name"], field["type"]
        if name in generated:
            continue
        projection.append(name)
        setter = {"string": "withText", "i64": "withInteger", "bool": "withBoolean"}[kind]
        methods += [f"fn set_{name}(changes: Draft, value: {kind}) -> Result<Draft> {{",
                    f'    return success(Draft(ormModel.{setter}(changes.fields, "{name}", value)?))', "}", ""]
        checks.append(f'        if column == "{name}" {{')
        if kind == "i64":
            checks += ["            number = scan.integer(raw, 0)",
                       "            valid = number.end == raw.len && text(number.value) == raw"]
        elif kind == "string":
            checks.append("            valid = raw[0] == '\"'")
        else:
            checks.append('            valid = raw == "true" || raw == "false" || raw == "0" || raw == "1"')
        if not field["required"]:
            methods += [f"fn clear_{name}(changes: Draft) -> Result<Draft> {{",
                        f'    return success(Draft(ormModel.withNull(changes.fields, "{name}")?))', "}", ""]
            checks.append('            if raw == "null" { valid = true }')
        checks.append("        }")
    methods.append("fn checked(changes: Draft) -> Result {")
    if not timestamps:
        methods += [f'    if modelHooks.timestamps("{table}") {{',
                    f'        return failure("Disable timestamps for {table} in modelHooks.timestamps")', "    }"]
    methods += [
        "    names = dict()", "    fields = ormModel.columns(changes.fields, mut names)?",
        "    for i in 0..names.len {", "        column = keyAt(names, i)",
        "        raw = json.raw(fields, column)?", "        valid = false", *checks,
        '        if !valid { return failure("Invalid model field " + column) }', "    }",
        "    return success(fields)", "}", "",
        "fn create(database: string, changes: Draft) -> Result {",
        f'    return ormModel.create(database, "{table}", checked(changes)?)', "}", "",
        f"fn scopedKey(scope: orm.Query, id: {key}) -> Result {{",
        f'    if scope.model != "{table}" || scope.ordering != "" || scope.number != 0 || scope.size != 0 {{',
        f'        return failure("Expected an unordered, unpaged {table} scope")', "    }",
        *(['    if id == "" { return failure("Missing model ID") }'] if key == "string" else []),
        f"    return success({encode})", "}", "",
        f"fn update(scope: orm.Query, id: {key}, changes: Draft) -> Result {{",
        "    return ormModel.update(scope, scopedKey(scope, id)?, checked(changes)?)", "}", "",
        f"fn delete(scope: orm.Query, id: {key}) -> Result {{",
        "    return ormModel.delete(scope, scopedKey(scope, id)?)", "}", "",
        f"fn replicate(scope: orm.Query, id: {key}, changes: Draft) -> Result<Draft> {{",
        "    key = scopedKey(scope, id)?", "    overrides = checked(changes)?",
        '    target = orm.page(orm.where(scope, "id", key), 1, 1)',
        f'    row = json.at(orm.select(target, "{",".join(projection)}")?, 0)?',
        '    if json.get(row, "id")? != key { return failure("Expected one canonical model ID") }',
        "    copy = Draft(ormModel.replicate(row, overrides)?)",
        "    return success(Draft(checked(copy)?))", "}", "",
    ]
    return methods


def record_source(table, fields, writes=False):
    identifier(table)
    members = ["    valid: bool"]
    checks, values, methods = [], [], []
    for i, field in enumerate(fields):
        name, kind = field["name"], field["type"]
        nullable = not field["required"]
        members.append(f"    {name}: {kind}")
        reader = "getString" if kind == "string" else "raw"
        checks.append(f'    field{i} = json.{reader}(row, "{name}")')
        checks.append(f"    raw{i} = field{i}.value")
        valid = f"field{i}.ok"
        if kind == "i64":
            checks.append(f"    n{i} = scan.integer(raw{i}, 0)")
            valid += f" && n{i}.end > 0 && n{i}.end == raw{i}.len"
            values.append(f"n{i}.value")
            encode = "text(value)"
        elif kind == "bool":
            valid += f' && (raw{i} == "true" || raw{i} == "false" || raw{i} == "1" || raw{i} == "0")'
            values.append(f'raw{i} == "true" || raw{i} == "1"')
            encode = "encoded"
        else:
            values.append(f"raw{i}")
            encode = "value"
        if nullable:
            members.append(f"    {name}_is_null: bool")
            checks.append(f'    token{i} = json.raw(row, "{name}")')
            checks.append(f'    null{i} = token{i}.ok && token{i}.value == "null"')
            values.append(f"null{i}")
            valid = f"null{i} || ({valid})"
        checks.append(f"    valid = valid && ({valid})")
        methods.append(f"fn where_{name}(query: orm.Query, value: {kind}) -> orm.Query {{")
        if kind == "bool":
            methods += ['    encoded = "0"', '    if value { encoded = "1" }']
        methods += [f'    return orm.where(query, "{name}", {encode})', "}", ""]
    if len(members) > 8:
        raise ValueError("A Vela record fits seven fields, including nullable flags. Use an explicit projection.")
    imports = ["import orm", "import json", "import scan"]
    if writes:
        timestamps = {"created_at", "updated_at"} <= {f["name"] for f in fields}
        imports.append("import ormModel")
        if not timestamps:
            imports.append("import modelHooks")
        methods.extend(write_methods(table, fields, timestamps))
    lines = [*imports, "", "struct Record {", *members, "}", "",
             "fn query(database: string) -> orm.Query {", f'    return orm.table(database, "{table}")', "}", "",
             "fn decode(row: string) -> Record {", "    valid = true", *checks,
             "    return Record(valid, " + ", ".join(values) + ")", "}", "", *methods]
    body = "\n".join(lines)
    schema = sha256(json.dumps(fields, sort_keys=True).encode()).hexdigest()
    digest = sha256(body.encode()).hexdigest()
    mode = "writes " if writes else ""
    return f"// vela web db:model {table} {mode}{schema} {digest}\n" + body


def generated_source(db, table, writes):
    fields = columns(db, table)
    if writes:
        check_write_key(db, table)
    return record_source(table, fields, writes)


def models(db, app, table, refresh, writes=False):
    compiler = os.environ.get("VELA_WEB_COMPILER") or ROOT / "vela"
    if table is None:
        found = 0
        for path in sorted(app.glob("*_record.vel")):
            if path.is_symlink():
                raise ValueError(f"Linked record file: {path}")
            text = path.read_text(encoding="utf-8")
            if not text.startswith("// vela web db:model "):
                continue
            name = path.name[:-len("_record.vel")]
            with_writes = text.startswith(f"// vela web db:model {name} writes ")
            if generated_source(db, name, with_writes) != text:
                raise ValueError(f"Schema or generated code changed for {name}. Review the changes before regenerating.")
            subprocess.run([compiler, "check", path], env=compiler_environment(), check=True)
            found += 1
        if not found:
            raise ValueError("No generated models. Run db:model APP TABLE first.")
        return
    identifier(table)
    target = app / f"{table}_record.vel"
    if target.is_symlink():
        raise ValueError(f"Refusing a linked model file: {target}")
    if target.exists():
        if not refresh:
            raise ValueError(f"Model already exists: {target}")
        header, _, body = target.read_text(encoding="utf-8").partition("\n")
        marker = re.fullmatch(rf"// vela web db:model {table} (writes )?[0-9a-f]{{64}} ([0-9a-f]{{64}})", header)
        if not marker or marker[2] != sha256(body.encode()).hexdigest():
            raise ValueError(f"Refusing to overwrite an edited model: {target}")
        writes = writes or bool(marker[1])
    source = generated_source(db, table, writes)
    with tempfile.NamedTemporaryFile("w", dir=app, suffix=".vel", delete=False, encoding="utf-8") as file:
        staging = Path(file.name)
        file.write(source)
    try:
        # Type-check as a sibling so the user's installed orm.vel participates.
        subprocess.run([compiler, "check", staging], env=compiler_environment(),
                       check=True, stdout=subprocess.DEVNULL)
        if refresh:
            staging.replace(target)
        else:
            os.link(staging, target)
    finally:
        staging.unlink(missing_ok=True)
    print(f"Generated {target}")
