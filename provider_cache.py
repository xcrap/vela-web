"""Opt-in local cache for pinned index and provider JSON bytes."""

import os
from pathlib import Path
import stat
import tempfile

import provider_catalog as catalog
import updates


class Cache:
    def __init__(self, directory: Path, app=None):
        if directory.is_symlink() or directory.exists() and not directory.is_dir():
            raise ValueError("Expected a provider cache directory without a symlink")
        self.root = directory.resolve()
        if app and self.root.is_relative_to(app.resolve()):
            raise ValueError("Keep the provider cache outside the application")

    def read(self, digest, limit):
        path = self.root / (catalog.checksum(digest) + ".json")
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise ValueError("Expected a regular file in the provider cache") from exc
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode):
                raise ValueError("Expected a regular file in the provider cache")
            data = stream.read(limit + 1)
        if len(data) > limit:
            raise ValueError("Cached provider exceeds size limit")
        if updates.digest(data) != digest:
            raise ValueError(f"Cached provider SHA-256 mismatch: {path.name}")
        return data

    def store(self, digest, data):
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        path = self.root / (catalog.checksum(digest) + ".json")
        # A concurrent reader sees complete bytes or a miss. Never replace
        # another writer's entry or follow a destination link.
        with tempfile.NamedTemporaryFile(dir=self.root, prefix=".fetch-") as stage:
            stage.write(data)
            stage.flush()
            try:
                os.link(stage.name, path)
            except FileExistsError:
                if self.read(digest, len(data)) is None:
                    raise ValueError("Provider cache changed during download")
