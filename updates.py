"""Plan changes against the exact template copied by web new."""

from hashlib import sha256
import json
import os
from pathlib import Path
import re
import tempfile

LOCK = ".vela-web.lock"
PROVIDERS = "providers.lock"


def digest(data):
    return sha256(data).hexdigest()


def encode(value):
    return (json.dumps(value, indent=2, sort_keys=True) + "\n").encode()


def content(root, name):
    path = root / name
    if not name or Path(name).is_absolute() or ".." in Path(name).parts:
        raise ValueError(f"Invalid managed path: {name}")
    current = root
    for part in Path(name).parts:
        current /= part
        if current.is_symlink():
            raise ValueError(f"Linked managed path: {name}")
    if not path.exists():
        return None
    if not path.is_file():
        raise ValueError(f"Expected a regular file: {name}")
    return path.read_bytes()


def migration_inventory(root):
    return frozenset(path.name for path in (root / "migrations").glob("*.sql"))


def publish(root, changes, *, migrations=None):
    """Replace only files checked in the plan. Restore originals on an I/O failure."""
    with tempfile.TemporaryDirectory(prefix=".update-", dir=root) as tmp:
        staged = []
        for i, (name, (before, after)) in enumerate(changes.items()):
            if content(root, name) != before:
                raise ValueError(f"File changed while planning: {name}")
            replacement = Path(tmp) / str(i)
            replacement.write_bytes(after)
            dest = root / name
            original = None
            if before is not None:
                # Restore the original inode even if the module is read-only.
                original = Path(tmp) / f"{i}.old"
                os.link(dest, original, follow_symlinks=False)
                replacement.chmod(dest.stat().st_mode & 0o777)
            staged.append((name, before, replacement, original))
        if migrations is not None and migration_inventory(root) != migrations:
            raise ValueError("Migration inventory changed while planning")
        applied, added_dirs = [], []
        try:
            for name, before, source, original in staged:
                if content(root, name) != before:
                    raise ValueError(f"File changed while applying: {name}")
                dest = root / name
                if before is None:
                    # An exclusive hard link will not replace a newly created file.
                    for parent in reversed(dest.relative_to(root).parents):
                        folder = root / parent
                        if not folder.exists():
                            folder.mkdir()
                            added_dirs.append(folder)
                    os.link(source, dest)
                else:
                    source.replace(dest)
                applied.append((dest, original))
            if migrations is not None:
                added = {Path(name).name for name in changes if name.startswith("migrations/")}
                if migration_inventory(root) != migrations | added:
                    raise ValueError("Migration inventory changed while applying")
        except BaseException:
            for dest, old in reversed(applied):
                if old is None:
                    dest.unlink()
                else:
                    old.replace(dest)
            for folder in reversed(added_dirs):
                try:
                    folder.rmdir()
                except OSError:
                    pass  # Another writer may already have populated it.
            raise


def snapshot(app, typed):
    files = {str(p.relative_to(app)): digest(p.read_bytes()) for p in app.rglob("*")
             if p.is_file() and p.name != LOCK}
    return {"format": 1, "typed": typed, "files": files}


def upgrade(app, scaffold, apply):
    raw = content(app, LOCK)
    if not raw:
        raise ValueError("No baseline lock. Compare this project with a clean scaffold manually.")
    old = json.loads(raw)
    if (not isinstance(old, dict) or old.get("format") != 1 or not isinstance(old.get("typed"), bool)
            or not isinstance(old.get("files"), dict) or "main.vel" not in old["files"]
            or not all(isinstance(value, str) and re.fullmatch("[0-9a-f]{64}", value)
                       for value in old["files"].values())):
        raise ValueError("Invalid scaffold lock")
    changes, conflicts = {}, []
    latest = max((path.name for path in (app / "migrations").glob("*.sql")), default="")
    with tempfile.TemporaryDirectory() as work:
        new = Path(work) / "app"
        scaffold(new, old["typed"], quiet=True)
        baseline = content(new, LOCK)
        files = json.loads(baseline)["files"]
        for name, checksum in files.items():
            previous = old["files"].get(name)
            if previous == checksum:
                continue
            data = content(app, name)
            current = None if data is None else digest(data)
            if current == checksum:
                continue
            early = name.startswith("migrations/") and (previous or Path(name).name <= latest)
            if previous != current or early:
                conflicts.append(name)
                continue
            print(("Update " if previous else "Add ") + name)
            changes[name] = (data, content(new, name))
        for name in sorted(old["files"].keys() - files.keys()):
            print("Retain obsolete file " + name)
        if conflicts:
            raise ValueError("Merge these files manually before upgrading: " + ", ".join(conflicts))
        if raw == baseline:
            print("Scaffold is current")
        elif apply:
            changes[LOCK] = (raw, baseline)
            publish(app, changes)
            print("Updated scaffold. Review the diff, run tests and check pending migrations.")
        else:
            print("Preview only. Use --apply to update the scaffold.")


def provider_lock(app, plan, index, manifest):
    old = content(app, PROVIDERS)
    hashes = {} if old is None else verify(app)
    hashes.update({str(dest.relative_to(app)): digest(data) for dest, data in plan.items()})
    hashes.update({"providers.vel": digest(index), "providers.json": digest(manifest)})
    return old, encode(hashes)


def read_lock(app):
    raw = content(app, PROVIDERS)
    if not raw:
        raise ValueError("No providers.lock found")
    files = json.loads(raw)
    if not isinstance(files, dict) or not {"providers.vel", "providers.json"} <= files.keys():
        raise ValueError("Invalid provider lock")
    return files


def verify(app):
    files = read_lock(app)
    for name, expected in files.items():
        data = content(app, name)
        if data is None or digest(data) != expected:
            raise ValueError(f"Provider file missing or changed: {name}")
    return files


def restore(app, directory):
    import providers
    migrations = migration_inventory(app)
    lock = read_lock(app)
    manifest = content(app, "providers.json")
    if manifest is None or digest(manifest) != lock["providers.json"]:
        raise ValueError("Restore providers.json from version control first")
    wanted = providers.read(app)
    with tempfile.TemporaryDirectory() as work:
        stage = Path(work)
        (stage / "providers.vel").write_text(providers.registry({}))
        providers.install(stage, directory, True, pinned=wanted)
        if read_lock(stage) != lock:
            raise ValueError("Provider content differs from the lock")
        changes = {}
        for name, expected in lock.items():
            local = content(app, name)
            if local is None:
                changes[name] = (None, content(stage, name))
            elif digest(local) != expected:
                raise ValueError(f"Refusing to overwrite local changes in {name}")
        publish(app, changes, migrations=migrations)
    verify(app)
    print(f"Restored {len(changes)} files")
