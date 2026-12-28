"""A static provider index and content-addressed, text-only package objects."""

import json
from pathlib import Path
import re
import tempfile
import unicodedata

import updates


INDEX_LIMIT = 1024 * 1024
PACKAGE_LIMIT = 4 * INDEX_LIMIT
TOTAL_LIMIT = 32 * INDEX_LIMIT


def parse(data):
    def unique(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError("Duplicate provider JSON key")
        return result

    try:
        return json.loads(data.decode("utf-8"), object_pairs_hook=unique)
    except RecursionError as exc:
        raise ValueError("Provider JSON is too deeply nested") from exc


def checksum(value):
    if not isinstance(value, str) or not re.fullmatch("[0-9a-f]{64}", value):
        raise ValueError("Expected a lowercase SHA-256 digest")
    return value


def validate_files(files, name):
    if not isinstance(files, dict) or len(files) > 256 or f"{name}.vel" not in files:
        raise ValueError(f"Expected {name}.vel and at most 256 provider files")
    seen = set()
    for path, text in files.items():
        key = unicodedata.normalize("NFC", path).casefold()
        if (len(path.encode()) > 240 or key in seen or key == "providers.vel" or
                not re.fullmatch(r"(?:[a-zA-Z_]\w*\.vel|views/[\w-][\w.-]*\.html|lang/[\w-][\w.-]*\.json"
                                 r"|migrations/[\w-][\w.-]*\.sql)", path) or
                not isinstance(text, str) or "\0" in text):
            raise ValueError(f"Invalid provider file: {path!r}")
        seen.add(key)


def entries(index):
    import providers
    if not isinstance(index, dict) or set(index) != {"format", "packages"} or type(index["format"]) is not int \
            or index["format"] != 1 or not isinstance(index["packages"], list) or not 1 <= len(index["packages"]) <= 128:
        raise ValueError("Expected a version 1 catalog with 1 to 128 packages")
    seen = set()
    for record in index["packages"]:
        entry = providers.manifest(record)
        digest = checksum(record.get("sha256"))
        if record != {**entry, "sha256": digest}:
            raise ValueError("Unexpected provider catalog fields")
        key = entry["provider"], providers.version(entry["version"])
        if key in seen:
            raise ValueError(f"Duplicate provider version: {key[0]} {entry['version']}")
        seen.add(key)
        yield entry, digest


def build(directory: Path, output: Path):
    import providers
    if output.exists() or output.is_symlink():
        raise ValueError("Choose a new provider index directory")
    records, size = [], 0
    with tempfile.TemporaryDirectory(dir=output.parent) as tmp:
        stage = Path(tmp) / "registry"
        stage.mkdir()
        discover = not (directory / "vela-web.json").is_file()
        for item, root in providers.sources(directory, discover):
            contents = {k: v.decode() for k, v in providers.files(root, item["provider"]).items()}
            validate_files(contents, item["provider"])
            data = updates.encode({"manifest": item, "files": contents})
            size += len(data)
            if len(data) > PACKAGE_LIMIT or size > TOTAL_LIMIT:
                raise ValueError("Provider package or catalog exceeds the size limit")
            digest = updates.digest(data)
            (stage / f"{digest}.json").write_bytes(data)
            records.append({**item, "sha256": digest})
        records.sort(key=lambda row: (row["provider"], providers.version(row["version"])))
        index = {"format": 1, "packages": records}
        list(entries(index))
        data = updates.encode(index)
        if len(data) > INDEX_LIMIT:
            raise ValueError("Provider index exceeds the size limit")
        (stage / "index.json").write_bytes(data)
        stage.rename(output)
    print(f"Built {len(records)} provider packages in {output}")
    print(f"index.json SHA-256: {updates.digest(data)}")
