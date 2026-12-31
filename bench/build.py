"""Build the real example and two native callback equivalents."""
import ctypes
import hashlib
from pathlib import Path
import platform
import shutil
import sqlite3
import subprocess
import sys
import time

HERE = Path(__file__).resolve().parent
WEB = HERE.parent
ROOT = WEB.parents[1]
APP = WEB / "example"
NATIVE = WEB / "native"
LLHTTP = Path("/opt/homebrew/opt/llhttp")
C_FLAGS = ["-O3", "-mcpu=native"]
sys.path[:0] = [str(ROOT), str(WEB)]
from bench.run import BLOOD_FLAGS, LANGS, RUST_FLAGS, run
import worker


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def environment():
    def version(*args):
        return run(*args, capture=True).splitlines()[0]

    files = [ROOT / "vela", ROOT / "bench/run.py", WEB / "web_compiler.py",
             WEB / "worker.py", WEB / "pool.py", WEB / "migrations.py"]
    for folder, patterns in [
        (HERE, ["*.py", "*.rs", "*.c", "*.vel", "blood/*.blood"]),
        (APP, ["*.vel", "migrations/*.sql"]),
        (NATIVE, ["*.c", "*.h", "*.vel"]),
        (ROOT / "packages", ["*/src/**/*.rs", "*/src/**/*.s", "*/src/**/*.vel",
                             "*/src/**/*.c", "*/src/**/*.h"]),
    ]:
        for pattern in patterns:
            # Local package aliases must not duplicate inputs in the published manifest.
            files.extend(src for src in folder.glob(pattern)
                         if not (folder / src.relative_to(folder).parts[0]).is_symlink())
    return {
        "os": platform.platform(), "architecture": platform.machine(),
        "cpu": version("sysctl", "-n", "machdep.cpu.brand_string"),
        "vela": version("./vela", "--version"),
        "blood": version("blood", "--version"), "rust": version("rustc", "--version"),
        "clang": version("clang", "--version"), "python": platform.python_version(),
        "sqlite_fixture_version": sqlite3.sqlite_version,
        "system_sqlite": version("/usr/bin/sqlite3", "--version"),
        "llhttp": str(LLHTTP.resolve()), "c_flags": C_FLAGS,
        "blood_flags": BLOOD_FLAGS, "BLOOD_CPU": "native", "rust_flags": RUST_FLAGS,
        "source_sha256": {str(src.relative_to(ROOT)): sha(src) for src in sorted(files)},
    }


def compile_worker(lang, work, exe):
    if lang == "vela":
        worker.build(APP, exe)
        return work / "worker.s"
    library = work / f"lib{lang}.a"
    if lang == "blood":
        package = work / "package"
        shutil.copytree(HERE / "blood", package)
        run("blood", "build", "notes", *BLOOD_FLAGS, "-o", library,
            "--emit-header", work / "notes.h", cwd=package, BLOOD_CPU="native")
    elif lang == "rust":
        run("rustc", *RUST_FLAGS, HERE / "notes.rs", "-o", library)
    else:
        raise ValueError(f"Unknown server {lang}")
    runtime = work / "runtime.s"
    run("./vela", "asm", HERE / "runtime.vel", "-o", runtime)
    run("clang", *C_FLAGS, "-I", ROOT / "packages/vela/src", "-I", work,
        "-I", LLHTTP / "include", "-L", LLHTTP / "lib", f"-D{lang.upper()}_WORKER",
        HERE / "callback.c", runtime, *sorted(NATIVE.glob("*.c")), library,
        "-lllhttp", "-lsqlite3", "-o", exe)
    return runtime


def build(work, check):
    binaries, builds = {}, {}
    for lang in LANGS:
        folder = work / lang
        folder.mkdir()
        exe = binaries[lang] = folder / "server"
        start = None if check else time.perf_counter_ns()
        asm = compile_worker(lang, folder, exe)
        builds[lang] = {
            "build_wall_ns": None if check else time.perf_counter_ns() - start,
            "executable_bytes": exe.stat().st_size, "vela_assembly_sha256": sha(asm),
        }
        links = subprocess.check_output(["otool", "-L", exe], text=True)
        for lib in ("libllhttp", "/usr/lib/libsqlite3"):
            if lib not in links:
                raise ValueError(f"{lang} does not link {lib}")
    return binaries, builds


def cpu_sampler(work):
    lib = work / "usage.dylib"
    run("clang", *C_FLAGS, "-dynamiclib", HERE / "usage.c", "-o", lib)
    read = ctypes.CDLL(str(lib)).worker_cpu_ns
    read.argtypes = [ctypes.c_int]
    read.restype = ctypes.c_uint64

    def sample(pid):
        value = read(pid)
        if not value:
            raise OSError("Could not read Darwin worker CPU counters")
        return value

    return sample
