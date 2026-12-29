"""Link Vela's ordinary entry point into the native web host."""

from hashlib import sha256
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
NATIVE = HERE / "native"
INCLUDE = HERE.parent / "vela" / "src"
SCRATCH = ROOT / ".build"
CC = ["/usr/bin/clang", "-arch", "arm64", "-O2", "-fobjc-arc", "-Wall"]


def compiler_environment():
    """Web links native adapters, outside the standalone Linux compiler subset."""
    env = os.environ.copy()
    if sys.platform == "linux" and env.get("VELA_DRIVER", "default") == "default":
        env["VELA_DRIVER"] = "reference"
    return env


def include_dir(compiler):
    # A sibling prebuilt driver ships its matching adapter ABI in the same tree.
    binary = Path(compiler).resolve()
    sibling = binary.parent.parent / "packages/vela/src"
    return sibling if binary.parent.name == ".build" and (sibling / "vela.h").is_file() else INCLUDE


def supports_db_reactor(compiler):
    """Both the descriptor bridge and reactor identity must be available."""
    src = include_dir(compiler)
    natives = src / "inspect/natives.txt"
    return ("#define VX_NET_WATCH_FD 1" in (src / "vela.h").read_text() and natives.is_file()
            and "net.id(q: Reactor)" in natives.read_text())


def adapters(work, compiler):
    include = include_dir(compiler)
    cc = CC
    if sys.platform == "linux":
        import linux_build
        cc = linux_build.compiler(NATIVE)
    cc = [*cc, "-I", str(include)]
    # Sources and headers are the only native inputs. Publish completed objects
    # atomically so concurrent CLI invocations never observe half-written files.
    cache = SCRATCH / "web-objects"
    cache.mkdir(exist_ok=True)
    inputs = sha256(repr(cc).encode())
    inputs.update((include / "vela.h").read_bytes())
    if sys.platform == "linux":
        headers = [Path("/usr/include/postgresql/libpq-fe.h"), Path("/usr/include/mariadb/mysql.h"),
                   *sorted((NATIVE / "linux").glob("*.h"))]
    else:
        headers = [Path("/opt/homebrew/opt") / header for header in
                   ("libpq/include/libpq-fe.h", "mariadb/include/mysql/mysql.h")]
    for path in headers:
        if path.is_file():
            inputs.update(str(path.resolve()).encode())
            inputs.update(path.read_bytes())
    for source in sorted(NATIVE.glob("*.m")):
        fingerprint = inputs.copy()
        pending, seen = [source], set()
        while pending:
            path = pending.pop()
            if path in seen:
                continue
            seen.add(path)
            body = path.read_bytes()
            fingerprint.update(body)
            for name in re.findall(rb'^#(?:include|import) "([A-Za-z0-9._-]+)"', body, re.MULTILINE):
                header = NATIVE / name.decode()
                if header.is_file():
                    pending.append(header)
        dest = cache / f"{source.stem}-{fingerprint.hexdigest()}.o"
        if not dest.exists():
            obj = work / (source.stem + ".o")
            subprocess.run([*cc, "-c", source, "-o", obj], check=True)
            obj.replace(dest)
        yield dest


def compile_app(app, program, *, instrumented=False):
    app = Path(app).resolve()
    program = Path(program).absolute()
    if program.is_symlink() or (app / "storage").resolve() in program.resolve().parents:
        raise ValueError(f"Unsafe destination for executable {program}")
    if program.exists():
        if not program.is_file():
            raise ValueError(f"Expected an output file at {program}")
        with program.open("rb") as old:
            magic, symbol = ((b"\x7fELF", b"vw_server_main") if sys.platform == "linux" else
                             (b"\xcf\xfa\xed\xfe", b"_vw_server_main"))
            if old.read(4) != magic or symbol not in old.read():
                raise ValueError(f"Refusing to overwrite an unrelated file at {program}")
    if program.suffix.lower() in (".vel", ".sql", ".json", ".html"):
        raise ValueError(f"Refusing to overwrite source file {program}")
    SCRATCH.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="web-link-", dir=SCRATCH) as staging:
        work = Path(staging)
        asm = work / "app.s"
        compiler = os.environ.get("VELA_WEB_COMPILER") or ROOT / "vela"
        # Runtime errors repeat this path. Keep the build machine's folders out.
        subprocess.run([compiler, "asm", os.path.relpath(app / "main.vel"), "-o", asm],
                       env=compiler_environment(), check=True)
        # Keep _main callable. Darwin launches the host, which calls _main once
        # per request, or exactly once for a command such as --routes.
        with tempfile.TemporaryDirectory(dir=program.parent) as output:
            executable = Path(output) / "web"
            objects = list(adapters(work, compiler))
            if instrumented:
                counters = work / "coverage.o"
                subprocess.run(["cc", "-O2", "-c", HERE / "coverage/hits.c", "-o", counters], check=True)
                objects.append(counters)
            if sys.platform == "linux":
                import linux_build
                linux_build.link(asm, objects, executable, work,
                                 include_dir(compiler), NATIVE, SCRATCH / "web-objects")
            else:
                subprocess.run([CC[0], "-arch", "arm64", asm, *objects,
                                "-framework", "Foundation", "-framework", "CoreImage",
                                "-framework", "CoreGraphics", "-framework", "Security",
                                "-lcurl", "-lsqlite3", "-Wl,-e,_vw_server_main",
                                "-o", executable], check=True)
            executable.replace(program)
