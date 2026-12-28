"""Insert counter calls into a disposable Vela module at checked byte offsets."""

from collections import defaultdict
from pathlib import Path


def result_type(name, module, returns):
    # Preserve the payload of each typed result in the module that imports
    # the original type. Standard file, SQL and string operations return text.
    if name.startswith("Result<"):
        return name
    wrapped = name.startswith("success:")
    if wrapped:
        name = name[8:]
    local = f"{module}.{name}" if module != "main" else name
    typ = returns.get(local, returns.get(name, "Result"))
    if name.startswith("net.") and name != "net.peerHost":
        typ = "Result<u64>"
    if name == "snapshot":
        typ = "Result<Blob>"
    if wrapped and typ != "Result":
        typ = f"Result<{typ}>"
    return typ.replace(f"Result<{module}.", "Result<")


def rewrite(path, name, offsets, probes, detailed, returns):
    source = path.read_bytes()
    pieces = [b"import vwcov\n"]
    start, line = 0, 1
    changes = defaultdict(list)
    openings = defaultdict(list)
    wrappers = {}
    module = Path(name).stem
    for pos, kind, other, arg in sorted(offsets):
        line += source.count(b"\n", start, pos)
        start = pos
        column = len(source[source.rfind(b"\n", 0, pos) + 1:pos].decode()) + 1
        index = len(probes)
        if kind in ("&&", "||", "?"):
            if not detailed:
                continue
            helper = "vwcov.branch"
            if kind == "?":
                typ = result_type(arg, module, returns)
                helper = wrappers.setdefault(typ, f"vwcovResult{len(wrappers)}")
            # Open outer calls first when several operators share a prefix.
            openings[other].insert(0, f"{helper}({index}, ")
            changes[pos].append(") ")
        else:
            probes.append((name, line, column, None, kind))
            if kind in ("if", "while"):
                changes[pos + len(kind)].append(f" vwcov.enter({index}) && vwcov.branch({index + 1}, ")
                changes[other].append(") ")
            else:
                changes[pos].append(f"vwcov.webTestHit({index})\n")
                if kind != "for" or not detailed:
                    continue
                changes[other + 1].append(f"\nvwcov.webTestHit({index + 1})\n")
                changes[int(arg) + 1].append(f"\nvwcov.webTestHit({index + 2})\n")
        probes.extend((name, line, column, taken, kind) for taken in (True, False))
    start = 0
    for pos, parts in openings.items():
        changes[pos].extend(parts)
    for pos, parts in sorted(changes.items()):
        pieces.extend((source[start:pos], "".join(parts).encode()))
        start = pos
    pieces.append(source[start:])
    for typ, helper in wrappers.items():
        pieces.append(f"""
fn {helper}(index: u64, reply: {typ}) -> {typ} {{
    vwcov.branch(index, reply.ok)
    return reply
}}
""".encode())
    return b"".join(pieces)
