"""Plan compatible updates from reviewed providers without executing them."""

from pathlib import Path
import unicodedata

import provider_remote
import providers
import updates


def candidates(directory, installed):
    discover = isinstance(directory, provider_remote.Registry)
    if not discover:
        manifest = directory / "vela-web.json"
        discover = not (manifest.exists() or manifest.is_symlink())
    pool = {key: {} for key in installed}
    originals = {}
    seen = set()
    for item, root in providers.sources(directory, discover):
        key, value = item["provider"], item["version"]
        if key not in installed:
            if discover:
                continue
            raise ValueError(f"Provider is not installed: {key}")
        current_source = installed[key].get("source", {})
        if current_source.get("index") != item.get("source", {}).get("index"):
            if discover:
                continue
            raise ValueError(f"Cannot change provider source: {key}")
        version = providers.version(value)
        if (key, version) in seen:
            raise ValueError(f"Duplicate provider version: {key} {value}")
        seen.add((key, version))
        current = providers.version(installed[key]["version"])
        if version > current:
            pool[key][value] = (item, root)
        elif version == current:
            if current_source:
                if item["source"] != current_source or providers.manifest(item) != providers.manifest(installed[key]):
                    raise ValueError(f"Provider content differs from the locked version: {key}")
                continue
            if item != providers.manifest(installed[key]):
                raise ValueError(f"Installed version has different requirements: {key} {value}")
            originals[key] = providers.files(root, key)
        elif not discover:
            raise ValueError(f"Refusing to downgrade {key}")
    if not seen:
        raise ValueError("No installed providers found in the catalog")
    return pool, originals


def check_ownership(installed, hashes, originals):
    remaining = set(hashes) - {"providers.vel", "providers.json"}
    unknown = []
    for key, entry in installed.items():
        paths = entry.get("files")
        if paths is None and key in originals:
            paths = entry["files"] = sorted(originals[key])
        if paths is None:
            unknown.append(key)
            continue
        if not remaining.issuperset(paths):
            raise ValueError(f"Provider ownership conflicts with the lock: {key}")
        remaining.difference_update(paths)
    # Old locks knew the checksums but did not map files to providers.
    # Assign only unambiguous paths, never infer ownership from a new version.
    if len(unknown) == 1 and f"{unknown[0]}.vel" in remaining:
        installed[unknown[0]]["files"] = sorted(remaining)
    elif remaining == {f"{key}.vel" for key in unknown}:
        for key in unknown:
            installed[key]["files"] = [f"{key}.vel"]
    else:
        raise ValueError("Ambiguous legacy provider ownership. Include the locked versions in the catalog.")
    for key, files in originals.items():
        if sorted(files) != installed[key]["files"] or any(
                updates.digest(data) != hashes[path] for path, data in files.items()):
            raise ValueError(f"Provider content differs from the locked version: {key}")


def run(app: Path, directory, apply: bool):
    migrations = updates.migration_inventory(app)
    lock = updates.content(app, updates.PROVIDERS)
    hashes = updates.verify(app)
    installed = providers.read(app)
    index = updates.content(app, "providers.vel")
    registry = updates.content(app, "providers.json")
    if index != providers.registry(installed).encode():
        raise ValueError("Refusing to overwrite custom providers.vel")
    pool, originals = candidates(directory, installed)
    check_ownership(installed, hashes, originals)
    pinned = {key: entry for key, entry in installed.items() if not pool[key]}
    chosen = providers.solve(pool, pinned, [8192])
    if chosen is None:
        raise ValueError("Missing or incompatible provider requirements or dependency cycle")
    if len(pinned) == len(chosen):
        print("Installed providers are current.")
        return

    latest = max(migrations, default="")
    plan, changes, paths, report = {}, {}, set(), []
    for key, entry in chosen.items():
        if key in pinned:
            continue
        previous = installed[key]
        files = providers.files(pool[key][entry["version"]][1], key)
        missing = sorted(set(previous["files"]) - files.keys())
        if missing:
            raise ValueError(f"Replacement must retain installed provider file: {missing[0]}")
        entry["files"] = sorted(files)
        report.append(f"Update {key} {previous['version']} -> {entry['version']}")
        if entry["requires"] != previous["requires"]:
            rules = ", ".join(f"{name} {rule}" for name, rule in sorted(entry["requires"].items()))
            report.append("  New requirements: " + (rules or "none"))
        for path, data in files.items():
            normalized = unicodedata.normalize("NFC", path).casefold()
            old = updates.content(app, path)
            owned = path in previous["files"]
            if normalized in paths or (not owned and old is not None):
                raise ValueError(f"Destination already exists: {path}")
            paths.add(normalized)
            if owned and (old is None or updates.digest(old) != hashes[path]):
                raise ValueError(f"Provider file changed while planning: {path}")
            if old == data:
                continue
            if path.startswith("migrations/") and (owned or Path(path).name <= latest):
                raise ValueError(f"Provider migrations are append-only: {path}")
            plan[app / path] = data
            changes[path] = (old, data)
            report.append(f"  {'Replace' if owned else 'Add'} {path}  sha256={updates.digest(data)}")

    code, manifest = providers.metadata(chosen)
    before, checksums = updates.provider_lock(app, plan, code, manifest)
    if before != lock:
        raise ValueError("Provider lock changed while planning")
    changes["providers.vel"] = (index, code)
    changes["providers.json"] = (registry, manifest)
    changes[updates.PROVIDERS] = (lock, checksums)
    print(*report, "Boot order: " + ", ".join(chosen), "New lock SHA-256: " + updates.digest(checksums), sep="\n")
    if not apply:
        print("Preview only. Use --apply to update providers.")
        return
    updates.publish(app, changes, migrations=migrations)
    updates.verify(app)
    print("Updated providers. Review the diff, test the app and check pending migrations.")
