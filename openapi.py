"""Generate OpenAPI from the same route enumeration used by 'web routes'."""

import json
import re
import subprocess

# The Vela matcher binds whole segments only. Leave malformed braces in the
# shape so validation rejects them before a client can substitute their value.
PARAMETER = re.compile(r"/\{([A-Za-z_][A-Za-z_0-9]*)\}(?=/|$)")


def describe(app, program, *, portable=False):
    source = app / "config/openapi.json"
    config = json.loads(source.read_text()) if source.exists() else {}
    if not isinstance(config, dict):
        raise ValueError("Expected an OpenAPI configuration object")
    operations = config.get("operations", {})
    if not isinstance(operations, dict):
        raise ValueError("Expected operations keyed by 'METHOD /path'")
    doc = {"openapi": "3.1.1", "info": {"title": "Vela Web", "version": "1.0.0"}, "paths": {}}
    for key in ("info", "servers", "components", "tags", "security"):
        if key in config:
            doc[key] = config[key]
    result = subprocess.run([program, "--routes"], cwd=app, text=True, stdout=subprocess.PIPE, check=True)
    names, shapes = set(), {}
    system = [] if portable else ["GET\t/up"]
    routes = [*system, *result.stdout.splitlines()]
    listed = set(routes)
    # The listener serves HEAD with the GET handler and suppresses its body.
    # Publish it only when requested, preserving separate operation metadata.
    for key in operations:
        method, _, path = key.partition(" ")
        if method == "HEAD" and f"GET\t{path}" in listed and f"HEAD\t{path}" not in listed:
            routes.append(f"HEAD\t{path}")
    for line in routes:
        method, _, path = line.partition("\t")
        if method not in ("GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "HEAD") or not path.startswith("/"):
            raise ValueError(f"Invalid route listing: {line}")
        key = f"{method} {path}"
        wildcard = re.search(r"/[{][*]([a-zA-Z_][a-zA-Z_0-9]*)[}]$", path)
        if wildcard and not portable:
            path = path[:wildcard.start()] + "/{" + wildcard[1] + "}"
        variables = PARAMETER.findall(path)
        shape = PARAMETER.sub("/:", path)
        if len(set(variables)) != len(variables) or re.search(r"[{}\s?#]", shape):
            raise ValueError(f"Invalid route path: {path}")
        if shapes.setdefault(shape, path) != path:
            raise ValueError(f"Ambiguous parameter names in {path}")
        group = doc["paths"].setdefault(path, {})
        if method.lower() in group:
            raise ValueError(f"Duplicate operation: {key}")
        operation = operations.pop(key, {})
        if not isinstance(operation, dict):
            raise ValueError(f"Invalid operation: {key}")
        if "x-vela-wildcard" in operation:
            raise ValueError(f"Reserved wildcard metadata for {key}")
        if wildcard:
            operation["x-vela-wildcard"] = wildcard[1]
        stem = re.sub(r"\W+", "_", path).strip("_") or "root"
        name = operation.setdefault("operationId", f"{method.lower()}_{stem}")
        if not isinstance(name, str) or not name or name in names:
            raise ValueError(f"Invalid or duplicate operationId for {key}")
        names.add(name)
        operation.setdefault("responses", {"default": {"description": "Application response"}})
        parameters = operation.get("parameters", [])
        if not isinstance(parameters, list) or not all(isinstance(p, dict) for p in parameters):
            raise ValueError(f"Invalid parameters for {key}")
        for parameter in parameters:
            if parameter.get("in") == "path" and parameter.get("name") not in variables:
                raise ValueError(f"Unknown path parameter in {key}")
        for var in variables:
            match = next((p for p in parameters if p.get("in") == "path" and p.get("name") == var), None)
            if match is None:
                match = {"in": "path", "name": var, "schema": {"type": "string"}}
                parameters.append(match)
            match["required"] = True
        if parameters:
            operation["parameters"] = parameters
        group[method.lower()] = operation
    if operations:
        raise ValueError("Unmatched OpenAPI operations: " + ", ".join(sorted(operations)))
    return doc


def write(app, program, path, *, portable=False):
    text = json.dumps(describe(app, program, portable=portable), ensure_ascii=False, indent=2) + "\n"
    if path:
        with path.open("x") as output:
            output.write(text)
    else:
        print(text, end="")
