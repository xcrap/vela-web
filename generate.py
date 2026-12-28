"""Generate one named starter file, leaving route registration explicit."""

from pathlib import Path
import re
from string import Template

CONTROLLER = '''import orm
import template
import web

fn index(request: web.Request) -> web.Response {
    query = orm.table(orm.connection(request.database), "$name")
    rows = orm.select(orm.page(orm.orderBy(query, "id", true), 1, 20), "id, title")
    if !rows.ok { return web.error(500, "Could not load $title") }
    return web.data(200, rows.value)
}

fn show(request: web.Request, id: string) -> web.Response {
    row = orm.find(orm.connection(request.database), "$name", id)
    if !row.ok { return web.error(500, "Could not load record") }
    if row.value == "null" { return web.error(404, "Record not found") }
    page = template.view("$name", row.value)
    if !page.ok { return web.error(500, "Could not render record") }
    return web.html(200, page.value)
}
'''

MODEL = '''import json
import orm

fn find(database: string, id: string) -> Result {
    return orm.find(orm.connection(database), "$name", id)
}

fn create(database: string, title: string) -> Result {
    return orm.insert(orm.connection(database), "$name", "{\\"title\\":" + json.quote(title) + "}")
}

fn rename(database: string, id: string, title: string) -> Result {
    query = orm.where(orm.table(orm.connection(database), "$name"), "id", id)
    return orm.update(query, "{\\"title\\":" + json.quote(title) + "}")
}

fn destroy(database: string, id: string) -> Result {
    query = orm.where(orm.table(orm.connection(database), "$name"), "id", id)
    return orm.delete(query)
}
'''

JOB = '''import json
import services

fn run(database: string, payload: string) -> Result {
    recipient = json.getString(payload, "recipient")?
    message = json.getString(payload, "message")?
    return services.notify(database, recipient, "$title · " + message)
}
'''

VIEW = '''<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{{title}} · $title</title>
</head>
<body>
  <main>
    <p>$title</p>
    <h1>{{title}}</h1>
  </main>
</body>
</html>
'''

MIGRATION = '''CREATE TABLE "$name" (
    id INTEGER PRIMARY KEY,
    title TEXT NOT NULL CHECK (length(title) > 0)
);
'''

FACTORY = r'''import json
import orm

// Repeatable defaults. Pass a different index or a title override for each row.
fn make(index: u64, title: string) -> string {
    value = title
    if value == "" { value = "$title " + text(index) }
    return "{\"title\":" + json.quote(value) + "}"
}

fn create(database: string, index: u64, title: string) -> Result {
    return orm.insert(database, "$name", make(index, title))
}

fn batch(database: string, count: u64) -> Result {
    if count == 0 || count > 100 { return failure("Expected 1 to 100 rows") }
    rows = "["
    i = 0
    while i < count {
        if i > 0 { rows = rows + "," }
        rows = rows + make(i + 1, "")
        i = i + 1
    }
    return orm.insertMany(database, "$name", rows + "]")
}
'''

STARTERS = {
    "factory": ("${name}_factory.vel", FACTORY, "Call ${name}_factory.batch(testDatabase, 3) on a disposable database."),
    "controller": ("${name}_controller.vel", CONTROLLER, '''In main.vel add import ${name}_controller, then register these routes in dispatch
    r = router.get(r, "/$name")
    if r.matched { return ${name}_controller.index(request) }
    r = router.get(r, "/$name/{id}")
    if r.matched { return ${name}_controller.show(request, router.param(r, "id")) }
Create the $name table with make:migration and the detail template with make:view.'''),
    "model": ("${name}_model.vel", MODEL, '''Add import ${name}_model to a controller. Call ${name}_model.find(request.database, id) for a Result.'''),
    "job": ("${name}_job.vel", JOB, '''In jobs.vel add import ${name}_job, then register this handler in run
    if name == "$name" { return ${name}_job.run(database, payload) }
Supply a JSON payload with recipient and message strings.'''),
    "view": ("views/$name.html", VIEW, '''In a view helper use template.view("$name", row) with a JSON object containing title.'''),
    "migration": ("migrations/$name.sql", MIGRATION, '''Review the SQL and apply it with vela web migrate APP.'''),
}


def add_commands(subparsers):
    for kind in (*STARTERS, "resource"):
        command = subparsers.add_parser("make:" + kind, help=f"generate a {kind} starter")
        command.set_defaults(generator=True)
        command.add_argument("app", type=Path, nargs="?", default=Path.cwd())
        command.add_argument("name", help="lowercase snake_case, e.g. field_notes")


# Reserve names already declared by the starter and by application migrations.
# Never run migrations or open the live database during code generation.
OBJECT = re.compile(
    r"\bCREATE\s+(?:VIRTUAL\s+)?(?:TABLE|VIEW|(?:UNIQUE\s+)?INDEX)\s+"
    r"(?:IF\s+NOT\s+EXISTS\s+)?(?:main\s*\.\s*)?"
    r'(?:"(\w+)"|`(\w+)`|\[(\w+)\]|(\w+))', re.IGNORECASE | re.ASCII)
COMMENTS = re.compile(r"--[^\n]*|/\*.*?\*/|'(?:''|[^'])*'", re.DOTALL)


def migration_path(folder, name):
    if folder.is_symlink():
        raise ValueError(f"Refusing a linked directory: {folder}")
    files = sorted(folder.glob("*.sql"))
    if not files:
        return folder / f"001_{name}.sql"
    if any(re.fullmatch(r"[0-9]+_" + name, path.stem) for path in files):
        raise ValueError(f"A migration for {name} already exists")
    for path in files:
        if path.is_symlink() or not path.is_file():
            raise ValueError(f"Expected a regular migration file: {path}")
        sql = COMMENTS.sub(" ", path.read_text(encoding="utf-8"))
        if any(name == match[match.lastindex].lower() for match in OBJECT.finditer(sql)):
            raise ValueError(f"Schema name {name} already exists in {path.name}")
    last = files[-1].name
    prefix = last.partition("_")[0]
    if prefix.isascii() and prefix.isdecimal():
        number = str(int(prefix) + 1).zfill(len(prefix))
        candidate = f"{number}_{name}.sql"
        if candidate > last:
            return folder / candidate
    raise ValueError(f"Cannot safely append after {last}. Create a later migration manually.")


def run(args, app):
    name = args.name
    if len(name) > 48 or not re.fullmatch(r"[a-z][a-z0-9]*(?:_[a-z0-9]+)*", name) or name.startswith("sqlite_"):
        raise ValueError("Expected a lowercase snake_case name of up to 48 characters, without paths or sqlite_")
    kind = args.command.split(":")[1]
    if kind == "resource":
        import resources
        migration = migration_path(app / "migrations", name)
        resources.create(app, name, migration, Template(MIGRATION).substitute(name=name))
        return
    filename, content, hint = STARTERS[kind]
    values = {"name": name, "title": name.replace("_", " ").capitalize()}
    path = app / Template(filename).substitute(values)
    if path.parent.is_symlink():
        raise ValueError(f"Refusing to write through a linked directory: {path.parent}")
    if kind == "migration":
        path = migration_path(path.parent, name)
    path.parent.mkdir(exist_ok=True)
    try:
        with path.open("x", encoding="utf-8") as file:
            file.write(Template(content).substitute(values))
    except FileExistsError:
        raise ValueError(f"Destination already exists: {path}") from None
    print(f"Created {path}")
    print(Template(hint).substitute(values))
