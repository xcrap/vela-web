"""Native GNU/Linux host for full Web apps. Build on a Linux ARM64 machine."""

from hashlib import sha256
import shlex
import shutil
import subprocess


def flags(option):
    if not shutil.which("gnustep-config") or not shutil.which("clang"):
        raise ValueError("Install the Vela Web Linux runtime (see LINUX.md) or use web --portable")
    values = shlex.split(subprocess.check_output(["gnustep-config", option], text=True))
    # Do not search an app's working directory for headers or libraries.
    return [v for v in values if v not in ("-MP", "-MMD", "-g", "-I.", "-L.")]


def available():
    try:
        return "-fobjc-runtime=gnustep-2.0" in flags("--objc-flags")
    except (ValueError, OSError, subprocess.CalledProcessError):
        return False


def compiler(native):
    options = flags("--objc-flags")
    if "-fobjc-runtime=gnustep-2.0" not in options:
        raise ValueError("The full framework needs modern GNUstep with libobjc2. See LINUX.md.")
    return ["clang", *options, "-D_GNU_SOURCE", "-fobjc-arc", "-fblocks", "-include",
            str(native / "linux/host.h"), "-I/usr/include/mariadb"]


def runtime(work, cache, source, native):
    # core.c includes the runtime and package implementations as a single unit.
    # Cache only complete compilations and invalidate on changes to any input.
    cc = ["clang", "-O2", "-fPIE", "-ffunction-sections", "-fdata-sections", "-DVX_full", "-I", str(source)]
    entry = native / "linux/entry.c"
    digest = sha256(repr(cc).encode())
    for directory in (source, source / "runtime", *(source.parents[1] / ("vela-" + package) / "src"
                      for package in ("sqlite", "json", "http"))):
        for path in sorted(directory.glob("*.[ch]")):
            digest.update(path.name.encode())
            digest.update(path.read_bytes())
    digest.update(entry.read_bytes())
    target = cache / f"linux-{digest.hexdigest()}.o"
    if not target.exists():
        obj = work / "runtime.o"
        subprocess.run([*cc, "-c", entry, "-o", obj], check=True)
        obj.replace(target)
    return target


def link(asm, objects, executable, work, source, native, cache):
    core = runtime(work, cache, source, native)
    subprocess.run(["clang", "-pie", "-Wl,-z,noexecstack,-z,relro,-z,now,--gc-sections",
                    asm, core, *objects, *flags("--base-libs"), "-ldispatch", "-lBlocksRuntime",
                    "-lcurl", "-lsqlite3", "-lcrypto", "-lsodium", "-lqrencode", "-lpng",
                    "-licui18n", "-licuuc", "-ldl", "-lm", "-o", executable], check=True)
