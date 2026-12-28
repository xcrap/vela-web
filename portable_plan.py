"""Create a self-contained startup directory for the portable GNU/Linux server."""
import hashlib
import json
from pathlib import Path
import shutil
import sys

import worker

HERE = Path(__file__).resolve().parent
TEMPLATES = HERE / "concurrent/linux"


def add_command(commands):
    plan = commands.add_parser("deploy:plan", help="build a Linux ARM64 loopback deployment directory")
    plan.add_argument("app", type=Path)
    plan.add_argument("-o", "--output", type=Path, required=True, metavar="DIR")
    plan.add_argument("--sysroot", type=Path, help="GNU Linux ARM64 headers and libraries")
    plan.add_argument("--workers", type=int, default=4)
    plan.add_argument("--port", type=int, default=8000)
    plan.add_argument("--handler-timeout-ms", type=int, default=5000)


def copy_assets(app, bundle):
    # The Vela template and translation APIs resolve one directory level.
    # Never follow links out of the selected application.
    groups = (("migrations", "*.sql", "SQL migration"), ("views", "*.html", "view"),
              ("lang", "*.json", "locale catalog"))
    for directory, pattern, label in groups:
        source = app / directory
        if source.is_symlink() or (source.exists() and not source.is_dir()):
            raise ValueError(f"Expected a regular {directory} directory")
        (bundle / directory).mkdir()
        for path in sorted(source.glob(pattern)):
            if directory != "migrations" and path.name.startswith("."):
                continue
            if path.is_symlink() or not path.is_file() or not path.name.isprintable() or "\\" in path.name:
                raise ValueError(f"Expected a regular {label} with a printable name: {path}")
            shutil.copyfile(path, bundle / directory / path.name)


def write_checksums(bundle):
    entries = []
    for path in sorted(bundle.rglob("*")):
        if path.is_dir():
            path.chmod(0o755)
            continue
        path.chmod(0o755 if path.name == "server" else 0o644)
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        entries.append(f"{digest}  {path.relative_to(bundle)}\n")
    (bundle / "SHA256SUMS").write_text("".join(entries), encoding="utf-8")
    (bundle / "SHA256SUMS").chmod(0o644)
    bundle.chmod(0o755)


def build(args, app, work):
    output = args.output.absolute()
    if output.exists() or output.is_symlink():
        raise ValueError(f"Destination already exists: {output}")
    if not 1024 <= args.port <= 65535:
        raise ValueError("Choose an unprivileged --port in 1024..65535")
    if not 1 <= args.workers <= 32:
        raise ValueError("--workers requires 1..32")
    if not 1 <= args.handler_timeout_ms <= 300000:
        raise ValueError("--handler-timeout-ms requires 1..300000 milliseconds")
    if sys.platform != "linux" and not args.sysroot:
        raise ValueError("Cross-building deploy:plan requires --sysroot DIR for GNU Linux ARM64")
    if args.sysroot and not (args.sysroot / "usr/include").is_dir():
        raise ValueError("Expected a Linux ARM64 --sysroot containing usr/include")

    bundle = work / "bundle"
    bundle.mkdir()
    copy_assets(app, bundle)
    shutil.copyfile(HERE / "migrations.py", bundle / "migrations.py")
    for name in ("Dockerfile", ".dockerignore", "start.py", "vela-web.service", "README.md"):
        text = (TEMPLATES / name).read_text(encoding="utf-8").replace("@PORT@", str(args.port))
        (bundle / name).write_text(text, encoding="utf-8")
    settings = {"target": "aarch64-linux-gnu", "bind": "127.0.0.1", "port": args.port,
                "workers": args.workers, "handler_timeout_ms": args.handler_timeout_ms}
    (bundle / "plan.json").write_text(json.dumps(settings, indent=2) + "\n", encoding="utf-8")

    server = bundle / "server"
    worker.build_linked(app, work, args.sysroot, server, concurrent=True, quiet=True)
    with server.open("rb") as binary:
        header = binary.read(20)
    if header[:6] != b"\x7fELF\x02\x01" or header[18:20] != b"\xb7\x00":
        raise ValueError("Expected an AArch64 GNU/Linux executable")
    write_checksums(bundle)
    # No app storage, secrets, generated local databases or unrelated assets.
    output.mkdir(mode=0o700, parents=True, exist_ok=False)
    try:
        shutil.copytree(bundle, output, dirs_exist_ok=True)
    except BaseException:
        shutil.rmtree(output)
        raise
    print(f"Built Linux ARM64 loopback plan at {output}")
    print(f"Review {output / 'README.md'} before starting or installing anything.")
