"""Generate ordinary Vela modules and a matching OpenAPI resource contract."""

import json
from pathlib import Path
from string import Template
import tempfile

from build import SCRATCH, compile_app
from openapi import describe

import updates


MODULE = '''import records
import routes
import web

// Edit the controller here. Writes require CSRF or a token and $name.manage.
fn handle(action: routes.Action) -> web.Response {
    return records.handle(action, "$name")
}

fn register(group: routes.Group) -> routes.Group {
    return records.resource(group, "/api/$name", handle)
}
'''


def registry(names):
    imports = "".join(f"import {name}_resource\n" for name in names)
    calls = "".join(f"    current = {name}_resource.register(current)\n" for name in names)
    if not names:
        return (Path(__file__).parent / "starter/resources.vel").read_bytes()
    return ("// Resource modules are registered by make:resource.\nimport routes\n" + imports +
            "\nfn register(group: routes.Group) -> routes.Group {\n    current = group\n" +
            calls + "    return current\n}\n").encode()


def contract(name):
    fields = {"title": {"type": "string", "minLength": 1, "maxLength": 120,
                        "description": "One nonempty line of up to 120 UTF-8 bytes"}}
    body = {"type": "object", "required": ["title"], "properties": fields}
    row = {"type": "object", "required": ["id", "title"],
           "properties": {"id": {"type": "integer"}, **fields}}
    collection = "/api/" + name
    item = collection + "/{id}"
    result = {}
    for method, path, operation, status, schema in (
            ("GET", collection, "list", "200", {"type": "array", "items": row, "maxItems": 50}),
            ("GET", item, "show", "200", row), ("POST", collection, "create", "201", body),
            ("PUT", item, "replace", "204", None), ("PATCH", item, "update", "204", None),
            ("DELETE", item, "delete", "204", None)):
        success = {"description": "Success"}
        if schema:
            success["content"] = {"application/json": {"schema": schema}}
        responses = {status: success, "401": {"description": "Sign in required"},
                     "403": {"description": "Permission or CSRF check failed"}}
        spec = {"operationId": name + "_" + operation, "tags": [name],
                "description": f"Requires {name}.manage. Session writes require a CSRF token.",
                "responses": responses}
        if path == item:
            responses["404"] = {"description": "Record not found"}
        if method in ("POST", "PUT", "PATCH"):
            spec["requestBody"] = {"required": True, "content": {"application/json": {"schema": body}}}
            responses["422"] = {"description": "Invalid title"}
        result[method + " " + path] = spec
    return result


def guard_routes(app, name, extra):
    # Check the real registered controller list, including optional and
    # application-defined routes. Source text cannot reliably tell us this.
    SCRATCH.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=SCRATCH) as scratch:
        server = Path(scratch) / "routes"
        compile_app(app, server)
        paths = describe(app, server)["paths"]
    identifiers = {op["operationId"] for methods in paths.values() for op in methods.values()}
    if any(op["operationId"] in identifiers for op in extra.values()):
        raise ValueError("Resource conflicts with an existing operation ID")
    for path, methods in paths.items():
        parts = path.split("/")[1:]
        if any(value != expected and not value.startswith("{")
               for value, expected in zip(parts, ("api", name))):
            continue
        # A terminal wildcard consumes at least one segment. Its marker is
        # per operation, even when another method has the same OpenAPI path.
        for size, wanted in ((2, {"get", "post"}), (3, {"get", "put", "patch", "delete"})):
            for method in wanted.intersection(methods):
                if len(parts) == size or (len(parts) < size and "x-vela-wildcard" in methods[method]):
                    raise ValueError(f"Resource conflicts with existing route {path}")


def create(app, name, migration, sql):
    current = updates.content(app, "resources.vel")
    raw = updates.content(app, "config/resources.json")
    names = json.loads(raw) if raw is not None else []
    if not isinstance(names, list) or not all(isinstance(k, str) and k.isidentifier() for k in names):
        raise ValueError("Invalid resource list")
    if name in names or current != registry(names):
        raise ValueError("Existing resource or customized resources.vel")
    config = updates.content(app, "config/openapi.json")
    api = json.loads(config or b"{}")
    if not isinstance(api, dict) or not isinstance(api.get("operations", {}), dict):
        raise ValueError("Expected OpenAPI configuration with an operation map")
    operations = api.setdefault("operations", {})
    extra = contract(name)
    guard_routes(app, name, extra)
    operations.update(extra)
    filename = name + "_resource.vel"
    changes = {
        str(migration.relative_to(app)): (None, sql.encode()),
        filename: (None, Template(MODULE).substitute(name=name).encode()),
        "resources.vel": (current, registry(names + [name])),
        "config/resources.json": (raw, updates.encode(names + [name])),
        "config/openapi.json": (config, (json.dumps(api, indent=2, ensure_ascii=False) + "\n").encode())
    }
    updates.publish(app, changes)
    print(f"Created {filename} and {migration.name}. Review and migrate, then grant {name}.manage.")
