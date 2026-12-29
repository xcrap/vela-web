"""Optional, explicit downloads for the llama.cpp integration. No package manager."""

import argparse
import hashlib
from pathlib import Path
import platform
import subprocess
import tempfile


MODELS = [
    ("model.gguf", "https://huggingface.co/bartowski/SmolLM2-135M-Instruct-GGUF/resolve/"
     "09816acd5d99df7be770d85ea30822623dab342c/SmolLM2-135M-Instruct-Q4_K_M.gguf",
     105454432, "2e8040ceae7815abe0dcb3540b9995eaa1fa0d2ca9e797d0a635ae4433c68c2d"),
    ("mini.gguf", "https://huggingface.co/second-state/All-MiniLM-L6-v2-Embedding-GGUF/resolve/"
     "544f204f2eaa2d71361ffc74d6df7170285b286a/all-MiniLM-L6-v2-Q8_0.gguf",
     25008064, "263215c3cadd6e16740741a7624ab4cbb6c8e777688bd5331ecfbf5681c2f8ed"),
]
SERVER = ("macos.tar.gz", "https://github.com/ggml-org/llama.cpp/releases/download/b7961/"
          "llama-b7961-bin-macos-arm64.tar.gz", 30322217,
          "0a1a7418342c8b7fb94c50e3c43db793234a3fd51ce1306d3681db315fddd553")


def digest(path):
    value = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            value.update(chunk)
    return value.hexdigest()


def prepare(cache, server):
    if server and (platform.system(), platform.machine()) != ("Darwin", "arm64"):
        raise SystemExit("Pass --server /path/to/llama-server to ai.py on this platform.")
    cache.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=cache) as folder:
        stage = Path(folder)
        env = {"HOME": folder, "TMPDIR": folder, "PATH": "/usr/bin:/bin"}
        for name, url, size, expected in ([SERVER] if server else []) + MODELS:
            final = cache / name
            candidate = final if final.exists() else stage / name
            if candidate != final:
                subprocess.run(["curl", "-q", "--fail", "--silent", "--show-error", "--location",
                                "--proto", "=https", "--max-filesize", str(size), "--max-time", "180",
                                "--output", candidate, url], env=env, check=True)
            if candidate.is_symlink() or candidate.stat().st_size != size or digest(candidate) != expected:
                raise SystemExit(f"Unexpected {name} content. Choose an empty cache directory.")
            if candidate != final:
                candidate.rename(final)
        if server:
            # Extract only a verified release into a new private directory.
            subprocess.run(["tar", "-xzf", cache / SERVER[0], "-C", stage], check=True, env=env)
            source, target = stage / "llama-b7961", cache / "llama-b7961"
            if target.exists():
                for path in source.iterdir():
                    if digest(path) != digest(target / path.name):
                        raise SystemExit("Existing llama.cpp files differ from the pinned release.")
            else:
                source.rename(target)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("cache", type=Path)
    parser.add_argument("--server", action="store_true", help="Include the macOS ARM64 server")
    args = parser.parse_args()
    prepare(args.cache.resolve(), args.server)
