"""Read one explicitly approved HTTPS registry without redirects or install hooks."""

from http.client import HTTPException, HTTPSConnection
import os
import re
import ssl
import time
from urllib.parse import urlsplit

import provider_catalog as catalog
import updates


def endpoint(url):
    if (not isinstance(url, str) or len(url) > 2048 or not url.isascii() or not url.isprintable()
            or any(c in url for c in " @?#%\\")):
        raise ValueError("Expected a plain HTTPS index URL without credentials or query")
    parts = urlsplit(url)
    if (parts.scheme != "https" or not parts.hostname or parts.port == 0 or
            not re.fullmatch(r"(?:/[a-zA-Z0-9_~.-]+)+", parts.path) or
            "." in parts.path.split("/") or ".." in parts.path.split("/")):
        raise ValueError("Expected an HTTPS provider index URL")
    return parts


def provenance(value):
    if not isinstance(value, dict) or set(value) != {"index", "sha256"}:
        raise ValueError("Invalid locked provider source")
    endpoint(value["index"])
    catalog.checksum(value["sha256"])
    return value


class Registry:
    def __init__(self, url, ca_file, digest=None, *, cache=None, offline=False, token_env=None):
        self.url = url
        self.parts = endpoint(url)
        self.digest = digest
        if offline and (not cache or token_env is not None or ca_file):
            raise ValueError("--offline requires --cache and cannot use --token-env or --ca-file")
        self.cache, self.offline = cache, offline
        self.headers = {"Accept": "application/json"}
        if token_env is not None:
            if not re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_]*", token_env):
                raise ValueError("Expected an environment variable name for --token-env")
            token = os.environ.get(token_env, "")
            if not re.fullmatch(r"[!-~]{1,4096}", token):
                raise ValueError("Missing or invalid private registry token")
            self.headers["Authorization"] = "Bearer " + token
        self.context = None if offline else ssl.create_default_context(cafile=ca_file)
        self.remaining = catalog.TOTAL_LIMIT + catalog.INDEX_LIMIT
        self.deadline = time.monotonic() + 120

    def fetch(self, path, digest, limit):
        limit = min(limit, self.remaining)
        data = self.cache.read(digest, limit) if self.cache else None
        if data is None:
            if self.offline:
                raise ValueError(f"Provider object not cached: {digest}")
            data = self.download(path, digest, limit)
            if self.cache:
                self.cache.store(digest, data)
        self.remaining -= len(data)
        return catalog.parse(data)

    def download(self, path, digest, limit):
        conn = HTTPSConnection(self.parts.hostname, self.parts.port, timeout=10, context=self.context)
        try:
            if time.monotonic() >= self.deadline:
                raise ValueError("Provider download timed out")
            conn.request("GET", path, headers=self.headers)
            with conn.getresponse() as response:
                if response.status != 200:
                    raise ValueError(f"Provider download returned HTTP {response.status}")
                if response.getheader("Content-Encoding") not in (None, "identity"):
                    raise ValueError("Expected uncompressed provider JSON")
                if response.length is not None and response.length > limit:
                    raise ValueError("Provider download exceeds size limit")
                data = bytearray()
                while True:
                    if time.monotonic() >= self.deadline:
                        raise ValueError("Provider download timed out")
                    chunk = response.read1(min(65536, limit + 1 - len(data)))
                    if not chunk:
                        break
                    data.extend(chunk)
                    if len(data) > limit:
                        raise ValueError("Provider download exceeds size limit")
                if response.length or updates.digest(data) != digest:
                    raise ValueError("Provider SHA-256 mismatch or incomplete download")
        except HTTPException as exc:
            raise ValueError("Invalid provider HTTP response") from exc
        finally:
            conn.close()
        return data

    def packages(self):
        pin = catalog.checksum(self.digest)
        data = self.fetch(self.parts.path, pin, catalog.INDEX_LIMIT)
        for item, digest in catalog.entries(data):
            yield {**item, "source": {"index": self.url, "sha256": digest}}, Bundle(self, item, digest)


class Bundle:
    def __init__(self, registry, manifest, digest):
        self.registry = registry
        self.manifest = manifest
        self.digest = digest

    def files(self):
        path = self.registry.parts.path.rsplit("/", 1)[0] + "/" + self.digest + ".json"
        package = self.registry.fetch(path, self.digest, catalog.PACKAGE_LIMIT)
        if (not isinstance(package, dict) or set(package) != {"manifest", "files"} or
                package["manifest"] != self.manifest):
            raise ValueError("Provider bundle does not match the index")
        files = package["files"]
        catalog.validate_files(files, self.manifest["provider"])
        return {k: v.encode() for k, v in files.items()}


def restore(app, registry, provider=None):
    import providers
    migrations = updates.migration_inventory(app)
    before = updates.content(app, updates.PROVIDERS)
    lock = updates.read_lock(app)
    missing = set()
    for path, digest in lock.items():
        local = updates.content(app, path)
        if local is None:
            missing.add(path)
        elif updates.digest(local) != digest:
            raise ValueError(f"Refusing to overwrite local changes in {path}")
    if "providers.json" in missing:
        raise ValueError("Restore providers.json from version control first")
    installed = providers.read(app)
    if not isinstance(registry, Registry) and all("source" not in item for item in installed.values()):
        return updates.restore(app, registry)
    roots = {}
    if isinstance(registry, Registry):
        for name, item in installed.items():
            source = item.get("source")
            if source and source["index"] == registry.url and (provider is None or name == provider):
                roots[name] = Bundle(registry, providers.manifest(item), source["sha256"])
    else:
        discover = not (registry / "vela-web.json").is_file()
        for candidate, root in providers.sources(registry, discover):
            name = candidate["provider"]
            if name in installed and "source" not in installed[name] and providers.manifest(installed[name]) == candidate:
                if name in roots:
                    raise ValueError(f"Duplicate locked version for {name}")
                roots[name] = root
    if not roots:
        raise ValueError("No locked providers from this source")
    changes = {}
    if "providers.vel" in missing:
        changes["providers.vel"] = (None, providers.registry(installed).encode())
    for name, root in roots.items():
        item = installed[name]
        # A legacy local entry may have no path list. Its files still have
        # exact digests in the lock, so recovery cannot introduce new bytes.
        if "files" in item and not missing.intersection(item["files"]):
            continue
        files = providers.files(root, name)
        if "files" in item and sorted(files) != item["files"]:
            raise ValueError(f"Provider file list differs from the lock: {name}")
        for path, data in files.items():
            if updates.digest(data) != lock.get(path):
                raise ValueError(f"Provider content differs from the lock: {path}")
            if path in missing:
                changes[path] = (None, data)
    if "providers.vel" in changes and updates.digest(changes["providers.vel"][1]) != lock["providers.vel"]:
        raise ValueError("Generated provider registry differs from the lock")
    if before != updates.content(app, updates.PROVIDERS):
        raise ValueError("Provider lock changed while planning")
    for path in lock.keys() - missing:
        current = updates.content(app, path)
        if current is None or updates.digest(current) != lock[path]:
            raise ValueError(f"Provider file changed while planning: {path}")
    updates.publish(app, changes, migrations=migrations)
    print(f"Restored {len(changes)} files")
    if missing - changes.keys():
        print("More provider files need restoration. Run package:verify after restoring them.")
    else:
        updates.verify(app)
