"""Instrument a disposable source tree and collect executed Vela statements."""

from array import array
from collections import defaultdict
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

from source_decisions import rewrite
from build import HERE, ROOT, compiler_environment, include_dir


TOOLS = HERE / "coverage"


def arguments(suite, percentage):
    suite.add_argument("--source-coverage", type=Path, metavar="OUT", help="write line and branch coverage as JSON")
    suite.add_argument("--all-branches", action="store_true", help="include for outcomes, short circuits and ? propagation")
    suite.add_argument("--lcov", type=Path, metavar="OUT", help="write app-relative LCOV data")
    suite.add_argument("--source-file", action="append", metavar="FILE", help="measure one app-relative .vel file (repeatable)")
    suite.add_argument("--min-lines", type=percentage, metavar="PERCENT")
    suite.add_argument("--min-branches", type=percentage, metavar="PERCENT")


def rust_compiler():
    # Match the workspace launcher without changing PATH for the application.
    compiler = shutil.which("rustc") or shutil.which("rustc", path=str(Path.home() / ".cargo/bin"))
    if not compiler:
        raise ValueError("Source coverage requires rustc on PATH or in ~/.cargo/bin")
    return compiler


def parser(work, src):
    # Compile a position reader against the compiler's own grammar and scanner.
    for name in ("ast.rs", "tree.rs", "parse.rs", "parse"):
        (work / name).symlink_to(src / name)
    for name in ("lexer.rs", "lexer"):
        if (src / "parse" / name).exists():
            (work / name).symlink_to(src / "parse" / name)
    scan, exe = work / "scan.o", work / "positions"
    flags = ["-D_vela_scan_word=vela_scan_word", "-D_vela_scan_trivia=vela_scan_trivia"] if sys.platform == "linux" else []
    subprocess.run(["cc", "-x", "assembler-with-cpp", *flags, "-c", src / "scan.s", "-o", scan], check=True)
    shutil.copyfile(TOOLS / "positions.rs", work / "positions.rs")
    # Vela 0.8 adds two leaf statements. Keep exhaustive matching on both trees.
    syntax = ["--cfg", "web_loop_control"] if "pub const BREAK:" in (src / "tree.rs").read_text() else []
    subprocess.run([rust_compiler(), "--edition", "2021", *syntax, "-A", "dead_code", "-C", f"link-arg={scan}",
                    work / "positions.rs", "-o", exe], check=True)
    return exe


def application(compiler, app):
    data = subprocess.check_output([compiler, "map", app / "main.vel", "--json"], env=compiler_environment())
    files = {}
    graph = json.loads(data)
    for module in graph["modules"]:
        if module["file"].startswith("@std/"):
            continue
        path = Path(module["file"]).resolve()
        if app not in path.parents or path.suffix != ".vel":
            raise ValueError(f"Source coverage requires app-local modules: {path}")
        if module["name"] == "vwcov":
            raise ValueError("The module name vwcov is reserved for source coverage")
        # The map canonicalizes a symlink. Recreate the requested module
        # name as a regular file in the disposable tree.
        relative = path.relative_to(app).with_name(module["name"] + ".vel")
        if (app / relative).resolve() != path:
            raise ValueError(f"Unable to reconstruct imported module: {relative}")
        files[str(relative)] = path
    returns = {}
    for symbol in graph["symbols"]:
        if "returns" in symbol:
            name = symbol["name"]
            returns[name] = symbol["returns"]
            for param in symbol["parameters"]:
                returns[name + ":" + param["name"]] = param["type"].split(" -> ")[-1]
    return files, returns


def prepare(args, app, scratch):
    if not (args.all_branches or args.source_coverage or args.lcov or args.source_file or args.min_lines is not None or args.min_branches is not None):
        return None
    destinations = {args.coverage.resolve()} if args.coverage else set()
    for path in (args.source_coverage, args.lcov):
        if path:
            if path.is_symlink() or path.exists() or path.resolve() in destinations:
                raise ValueError("Source coverage requires a separate, new output file")
            destinations.add(path.resolve())
    compiler = os.environ.get("VELA_WEB_COMPILER") or ROOT / "vela"
    files, returns = application(compiler, app.resolve())
    selected = sorted(set(args.source_file or files))
    for name in selected:
        if name not in files:
            raise ValueError(f"Not an imported app source: {name}")
    work = scratch / "instrument"
    work.mkdir()
    reader = parser(work, include_dir(compiler))
    output = subprocess.check_output([reader, *(files[name] for name in selected)], text=True)
    offsets = defaultdict(list)
    for row in output.splitlines():
        file, pos, kind, other, arg = row.split()
        offsets[selected[int(file)]].append((int(pos), kind, int(other), arg))
    tree = work / "app"
    tree.mkdir()
    shutil.copyfile(TOOLS / "vwcov.vel", tree / "vwcov.vel")
    probes = []
    for name, path in sorted(files.items()):
        target = tree / name
        target.parent.mkdir(exist_ok=True, parents=True)
        if offsets[name]:
            target.write_bytes(rewrite(path, name, offsets[name], probes, args.all_branches, returns))
        else:
            shutil.copyfile(path, target)
    if not probes:
        raise ValueError("No executable statements in selected app sources")
    counters = work / "hits"
    with counters.open("xb") as stream:
        stream.truncate(8 * len(probes))
    return tree, counters, probes


def lcov(stream, files):
    for name, file in files.items():
        lines, edges = file["lines"], file["branches"]
        print("TN:VelaWeb", f"SF:{name}", sep="\n", file=stream)
        for line, count in sorted(lines.items()):
            print(f"DA:{line},{count}", file=stream)
        print(f"LF:{len(lines)}", f"LH:{sum(bool(n) for n in lines.values())}", sep="\n", file=stream)
        for number, edge in enumerate(edges):
            print(f"BRDA:{edge['line']},{number // 2},{number % 2},{edge['hits']}", file=stream)
        print(f"BRF:{len(edges)}", f"BRH:{sum(edge['hits'] > 0 for edge in edges)}", "end_of_record",
              sep="\n", file=stream)


def report(args, instrumentation, failures):
    _, counters, probes = instrumentation
    counts = array("Q")
    with counters.open("rb") as stream:
        counts.fromfile(stream, len(probes))
    files = {}
    for (name, line, column, taken, kind), count in zip(probes, counts):
        item = files.setdefault(name, {"lines": {}, "branches": []})
        if taken is None:
            # Several statements can share a line. Count the most frequently
            # reached statement, without summing nested statements twice.
            item["lines"][line] = max(item["lines"].get(line, 0), count)
        else:
            edge = {"line": line, "column": column, "taken": taken, "hits": count}
            if args.all_branches:
                edge["kind"] = kind
            item["branches"].append(edge)
    totals = {"lines": [value > 0 for file in files.values() for value in file["lines"].values()],
              "branches": [edge["hits"] > 0 for file in files.values() for edge in file["branches"]]}
    result = {"files": files}
    for kind, flags in totals.items():
        covered, total = sum(flags), len(flags)
        percent = 100 * covered / total if total else None
        result[kind] = {"covered": covered, "total": total, "percent": round(percent, 6) if total else None}
        display = f"{percent:.2f}%" if total else "n/a"
        print(f"Source {kind}: {covered}/{total} ({display})")
        floor = getattr(args, "min_" + kind)
        if floor is not None and (not total and floor or 100 * covered < floor * total):
            failures.append(f"Source {kind} {covered}/{total} cannot meet {floor}%")
    if args.lcov:
        with args.lcov.open("x", encoding="utf-8") as stream:
            lcov(stream, files)
    if args.source_coverage:
        with args.source_coverage.open("x", encoding="utf-8") as stream:
            json.dump(result, stream, indent=2, ensure_ascii=False)
            stream.write("\n")
