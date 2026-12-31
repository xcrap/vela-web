"""Generate offline HTML documentation and clients from the compiled application."""
import json
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory

from build import HERE, ROOT, SCRATCH, compiler_environment
from openapi import describe

TEMPLATES = HERE / "api"


def add_commands(commands):
    for name in ("api:docs", "api:client"):
        parser = commands.add_parser(name, help="generate a searchable HTML catalog" if name == "api:docs"
                                     else "generate an HTTP client module (.vel or .mjs)")
        parser.add_argument("app", type=Path)
        parser.add_argument("-o", "--output", required=True, type=Path)


def operations(doc, client):
    for path, methods in doc["paths"].items():
        for method, operation in methods.items():
            name = operation["operationId"]
            if client and (not re.fullmatch(r"[a-zA-Z_]\w*", name, re.ASCII) or
                           not re.fullmatch(r"/((?:[a-zA-Z0-9_~-]+|[{]\w+[}])(?:/[a-zA-Z0-9_~{}-]+)*)?", path)):
                raise ValueError(f"Unsupported client operation or path: {name} {path}")
            template = path
            if "x-vela-wildcard" in operation:
                key = operation["x-vela-wildcard"]
                template = path.replace("{" + key + "}", "{*" + key + "}")
            yield {"method": method.upper(), "path": template, "name": name,
                   "summary": operation.get("summary") or operation.get("description", ""),
                   "contract": "" if client else json.dumps(operation, ensure_ascii=False, indent=2)}


def run(args, app, program, *, portable=False):
    client = args.command == "api:client"
    suffix = args.output.suffix
    if suffix not in ((".vel", ".mjs") if client else (".html",)):
        raise ValueError("Expected .vel or .mjs for a client and .html for documentation")
    doc = describe(app, program, portable=portable)
    rows = list(operations(doc, client))
    if suffix == ".mjs":
        text = (TEMPLATES / "client.mjs").read_text()
        for row in rows:
            text += f'export const call_{row["name"]} = endpoint("{row["method"]}", "{row["path"]}")\n'
    else:
        with TemporaryDirectory(dir=SCRATCH) as tmp:
            index = Path(tmp) / "operations.json"
            index.write_text(json.dumps(rows, ensure_ascii=False))
            text = subprocess.check_output([ROOT / "vela", "run", TEMPLATES / "catalog.vel", "--",
                                            index, "vela" if client else "html"], text=True,
                                           env=compiler_environment())
        if client:
            text = (TEMPLATES / "client.vel").read_text() + "\n" + text
        else:
            text = (TEMPLATES / "reference.html").read_text().replace("<!-- operations -->", text)
    with args.output.open("x", encoding="utf-8") as file:
        file.write(text.rstrip() + "\n")
    print(f"Wrote {len(rows)} operations to {args.output}")
