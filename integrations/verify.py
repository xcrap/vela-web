"""Run independent, loopback-only provider checks from a source checkout."""

import argparse
from contextlib import suppress
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile

from build import SCRATCH

HERE = Path(__file__).resolve().parent
PROVIDERS = {
    "ai": ("llama.cpp", ("LLAMA_SERVER", "LLAMA_MODEL")),
    "search": ("Meilisearch", ("MEILISEARCH",)),
    "storage": ("RustFS", ("RUSTFS",)),
    "mail": ("Mailpit", ("MAILPIT",)),
    "sqs": ("ElasticMQ", ("ELASTICMQ", "CADDY")),
}
BUILD_ENV = ("PATH", "PYTHONPATH", "VELA_WEB_COMPILER", "VELA_LINUX_SYSROOT",
             "DEVELOPER_DIR", "SDKROOT", "MACOSX_DEPLOYMENT_TARGET", "RUSTUP_HOME")
TIMEOUT = 240


def provider(name):
    if name not in PROVIDERS:
        raise argparse.ArgumentTypeError("choose a provider from " + ", ".join(PROVIDERS))
    return name


def add_commands(commands):
    verify = commands.add_parser("providers:verify", help="exercise local providers with synthetic data")
    verify.add_argument("providers", nargs="*", type=provider, metavar="PROVIDER",
                        help="defaults to all of " + ", ".join(PROVIDERS))


def invoke(name, env):
    # A probe owns several grandchildren. A timeout must stop its local
    # servers and compiler too. Never relay provider logs or error bodies.
    command = [sys.executable, "-B", HERE / f"{name}.py"]
    with tempfile.TemporaryFile(dir=env["TMPDIR"]) as output, subprocess.Popen(
            command, cwd=HERE.parent, env=env, stdin=subprocess.DEVNULL, stdout=output,
            stderr=subprocess.DEVNULL, start_new_session=True) as process:
        try:
            status = process.wait(timeout=TIMEOUT)
        except (KeyboardInterrupt, subprocess.TimeoutExpired):
            # Give the probe a chance to remove its private workspace before
            # forcibly stopping any unresponsive processes.
            with suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGTERM)
                with suppress(subprocess.TimeoutExpired):
                    process.wait(timeout=5)
                # The leader can exit before an unresponsive descendant.
                os.killpg(process.pid, signal.SIGKILL)
            raise
        if status:
            return None
        output.seek(0)
        data = output.read(65537)
        return json.loads(data) if len(data) <= 65536 else None


def verify(name):
    backend, tools = PROVIDERS[name]
    result = {"provider": name, "backend": backend, "status": "failed"}
    env = {key: os.environ[key] for key in BUILD_ENV if key in os.environ}
    env.setdefault("PATH", os.defpath)
    # The Vela launcher may need rustc before the probe runs. Resolve its
    # existing toolchain before assigning the child a fresh home directory.
    if not env.get("RUSTUP_HOME") and (Path.home() / ".rustup").is_dir():
        env["RUSTUP_HOME"] = str(Path.home() / ".rustup")
    if name == "sqs" and "JAVA_HOME" in os.environ:
        env["JAVA_HOME"] = os.environ["JAVA_HOME"]
    if name == "ai" and os.getenv("VELA_TEST_LLAMA_EMBED_MODEL"):
        tools += ("LLAMA_EMBED_MODEL",)
    missing = []
    for tool in tools:
        key = "VELA_TEST_" + tool
        path = Path(os.getenv(key, ""))
        mode = os.R_OK if tool in ("ELASTICMQ", "LLAMA_MODEL", "LLAMA_EMBED_MODEL") else os.X_OK
        try:
            valid = path.is_absolute() and path.is_file() and os.access(path, mode)
        except OSError:
            valid = False
        if valid:
            env[key] = str(path)
        else:
            missing.append(key)
    if missing:
        return dict(result, error="Set valid absolute paths for " + ", ".join(missing))
    try:
        SCRATCH.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=SCRATCH, prefix=f"verify-{name}-") as home:
            env.update(HOME=home, TMPDIR=home, XDG_CACHE_HOME=home, PYTHONNOUSERSITE="1")
            reply = invoke(name, env)
    except subprocess.TimeoutExpired:
        return dict(result, error="Provider check timed out")
    except (OSError, ValueError, RecursionError):
        reply = None
    if isinstance(reply, dict) and reply.get("provider") == name and reply.get("backend") == backend:
        checks = reply.get("checks")
        if reply.get("status") == "passed" and isinstance(checks, list) and checks and all(
                isinstance(check, str) and check for check in checks):
            return dict(result, status="passed", checks=len(checks))
    return dict(result, error=f"Provider check failed. See integrations/{name}.md")


def run(names):
    reports = [verify(name) for name in dict.fromkeys(names or PROVIDERS)]
    ok = all(row["status"] == "passed" for row in reports)
    print(json.dumps({"status": "passed" if ok else "failed", "providers": reports}))
    if not ok:
        raise SystemExit(1)
