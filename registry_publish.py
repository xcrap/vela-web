"""Append provider versions to a local static registry served to the HTTPS client.

Package objects (`<sha256>.json`) and release catalogs (`index-<sha256>.json`)
are written once and never replaced. `index.json`, `index.sha256` and
`releases.json` move to the newest release by atomic rename, after every
object they reference exists. One exclusive lock serializes publishers.
"""

from contextlib import contextmanager
import fcntl
import os
from pathlib import Path
import stat
import tempfile

import provider_catalog as catalog
import updates


LOCK = ".publish.lock"
HISTORY_LIMIT = 4 * catalog.INDEX_LIMIT


def add_command(commands):
    command = commands.add_parser("package:publish", help="add new provider versions to a local static registry")
    command.add_argument("directory", type=Path, help="provider folder or catalog of provider folders")
    command.add_argument("--registry", type=Path, required=True, metavar="DIR", help="registry directory to create or extend")


def run(args):
    return publish(args.directory.absolute(), args.registry.absolute())


def read(path, limit):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ValueError(f"Expected a regular registry file: {path.name}") from exc
    with os.fdopen(fd, "rb") as file:
        if not stat.S_ISREG(os.fstat(file.fileno()).st_mode):
            raise ValueError(f"Expected a regular registry file: {path.name}")
        data = file.read(limit + 1)
    if len(data) > limit:
        raise ValueError(f"Registry file exceeds the size limit: {path.name}")
    return data


def staged(registry, data):
    fd, name = tempfile.mkstemp(dir=registry, prefix=".publish-")
    try:
        with os.fdopen(fd, "wb") as file:
            os.fchmod(file.fileno(), 0o644)
            file.write(data)
            file.flush()
            os.fsync(file.fileno())
    except BaseException:
        os.unlink(name)
        raise
    return name


def create(registry, name, data):
    """Link a complete file into place once. An existing copy must hold the same bytes."""
    tmp = staged(registry, data)
    try:
        os.link(tmp, registry / name)
    except FileExistsError:
        if read(registry / name, catalog.PACKAGE_LIMIT) != data:
            raise ValueError(f"Refusing to overwrite published file {name}") from None
    finally:
        os.unlink(tmp)


def replace(registry, name, data):
    tmp = staged(registry, data)
    try:
        os.replace(tmp, registry / name)
    except BaseException:
        os.unlink(tmp)
        raise


def sync_directory(registry):
    fd = os.open(registry, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


@contextmanager
def locked(registry):
    if registry.is_symlink() or (registry.exists() and not registry.is_dir()):
        raise ValueError("Expected a registry directory that is not a link")
    if not registry.parent.is_dir():
        raise ValueError("Create the registry's parent directory first")
    registry.mkdir(exist_ok=True)
    try:
        fd = os.open(registry / LOCK, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    except OSError as exc:
        raise ValueError(f"Expected a regular registry lock file: {LOCK}") from exc
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError(f"Expected a regular registry lock file: {LOCK}")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError("Another package:publish is updating this registry") from None
        yield
    finally:
        os.close(fd)


def listing(data):
    return {(e["provider"], e["version"]): {**e, "sha256": d} for e, d in catalog.entries(catalog.parse(data))}


def history(registry):
    data = read(registry / "releases.json", HISTORY_LIMIT)
    if data is None:
        return [], {}
    value = catalog.parse(data)
    if (not isinstance(value, dict) or value.get("format") != 1 or set(value) != {"format", "releases"}
            or not isinstance(value["releases"], list)
            or any(not isinstance(r, dict) or set(r) != {"sha256", "added"} for r in value["releases"])):
        raise ValueError("Invalid registry releases.json")
    previous = {}
    for row in value["releases"]:
        data = snapshot(registry, catalog.checksum(row["sha256"]))
        if data is None:
            raise ValueError("Registry release catalog is missing")
        current = listing(data)
        if row != release(data, previous, current):
            raise ValueError("Registry history disagrees with its release catalog")
        previous = current
    return value["releases"], previous


def snapshot(registry, digest):
    data = read(registry / f"index-{digest}.json", catalog.INDEX_LIMIT)
    if data is not None and updates.digest(data) != digest:
        raise ValueError(f"Registry release catalog changed: index-{digest}.json")
    return data


def release(data, previous, current):
    if not previous.keys() <= current.keys() or any(current[k] != v for k, v in previous.items()):
        raise ValueError("Registry index removed or changed a published version")
    added = [current[k] for k in sorted(current.keys() - previous.keys())]
    if not added:
        raise ValueError("Registry release added no versions")
    return {"sha256": updates.digest(data), "added": added}


def total(size, obj):
    size += len(obj)
    if size > catalog.TOTAL_LIMIT:
        raise ValueError("Provider catalog exceeds the size limit")
    return size


def publish(directory: Path, registry: Path):
    import providers
    with locked(registry):
        releases, previous = history(registry)
        data = read(registry / "index.json", catalog.INDEX_LIMIT)
        published = {}
        recovery = None
        size = 0
        if data is not None:
            published = listing(data)
            digest = updates.digest(data)
            if not releases or releases[-1]["sha256"] != digest:
                # Adopt package:index or recover a publish interrupted after switching index.json.
                if releases and snapshot(registry, digest) is None:
                    raise ValueError("Registry index.json was changed outside package:publish")
                releases.append(release(data, previous, published))
                recovery = (f"index-{digest}.json", data)
            for (name, version), row in published.items():
                obj = read(registry / f"{row['sha256']}.json", catalog.PACKAGE_LIMIT)
                if obj is None or updates.digest(obj) != row["sha256"]:
                    raise ValueError(f"Registry object missing or changed: {name} {version}")
                size = total(size, obj)
        elif releases:
            raise ValueError("Registry index.json is missing")

        additions = {}
        discover = not (directory / "vela-web.json").is_file()
        for item, root in providers.sources(directory, discover):
            contents = {k: v.decode() for k, v in providers.files(root, item["provider"]).items()}
            catalog.validate_files(contents, item["provider"])
            obj = updates.encode({"manifest": item, "files": contents})
            if len(obj) > catalog.PACKAGE_LIMIT:
                raise ValueError("Provider package exceeds the size limit")
            key, digest = (item["provider"], item["version"]), updates.digest(obj)
            if key in additions:
                raise ValueError(f"Duplicate provider version: {key[0]} {key[1]}")
            if key in published:
                if published[key]["sha256"] != digest:
                    raise ValueError(f"{key[0]} {key[1]} is already published with different content. "
                                     "Publish a new version instead.")
                continue
            size = total(size, obj)
            additions[key] = ({**item, "sha256": digest}, obj)

        if additions:
            rows = [*published.values(), *(row for row, _ in additions.values())]
            rows.sort(key=lambda row: (row["provider"], providers.version(row["version"])))
            index = {"format": 1, "packages": rows}
            list(catalog.entries(index))
            data = updates.encode(index)
            if len(data) > catalog.INDEX_LIMIT:
                raise ValueError("Provider index exceeds the size limit")
            releases.append(release(data, published, listing(data)))
        if data is None:
            raise ValueError("No provider versions to publish")
        digest = updates.digest(data)
        journal = updates.encode({"format": 1, "releases": releases})
        if len(journal) > HISTORY_LIMIT:
            raise ValueError("Registry history exceeds the size limit")
        if recovery and additions:
            # Finish the old release first, even if this publish is interrupted too.
            create(registry, *recovery)
            sync_directory(registry)
            replace(registry, "releases.json", updates.encode({"format": 1, "releases": releases[:-1]}))
            sync_directory(registry)
        for row, obj in additions.values():
            create(registry, f"{row['sha256']}.json", obj)
        create(registry, f"index-{digest}.json", data)
        sync_directory(registry)
        replace(registry, "index.json", data)
        sync_directory(registry)
        replace(registry, "index.sha256", f"{digest}  index.json\n".encode())
        replace(registry, "releases.json", journal)
        sync_directory(registry)
    for name, version in sorted(additions):
        print(f"Published {name} {version}")
    if not additions:
        print("No new provider versions")
    print(f"index.json SHA-256: {digest}")
    print(f"Immutable catalog: index-{digest}.json")
    return digest
