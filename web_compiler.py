"""Compiler selection for Web subprocesses, shared by hosts and workers."""
import os
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[2]


def linux_sysroot():
    """Find the Web cross SDK on macOS. An empty override disables discovery."""
    if sys.platform != "darwin":
        return None
    override = os.environ.get("VELA_LINUX_SYSROOT")
    if override is not None:
        return Path(override).expanduser() if override else None
    data = Path(os.environ.get("XDG_DATA_HOME", ""))
    if not data.is_absolute():
        data = Path.home() / ".local/share"
    sdk = data / "vela-sysroots/aarch64-linux-gnu"
    return sdk if sdk.is_dir() else None


def compiler_environment(base=None):
    """Select the native adapter ABI before compiling, respecting explicit choices."""
    env = (os.environ if base is None else base).copy()
    if env.get("VELA_DRIVER", "default") == "default":
        if (ROOT / "tools/legacy.sh").is_file():
            env["VELA_DRIVER"] = "legacy"
        elif sys.platform == "linux":
            # The 0.8 Linux launcher called the same driver "reference".
            env["VELA_DRIVER"] = "reference"
    return env
