"""Start and reap the native host. No request or response crosses Python."""

from contextlib import contextmanager
import os
import selectors
import subprocess
from urllib.parse import urlsplit


@contextmanager
def local_server(app, program, database, port=0, *, isolated=False, counters=None):
    env = os.environ.copy()
    if isolated:
        env = {k: v for k, v in env.items() if not k.startswith("VELA_")}
        env["VELA_ENV"] = "testing"
        if counters:
            env["VELA_WEB_HITS"] = str(counters)
    with subprocess.Popen([program, "--serve", str(port), database], cwd=app, env=env,
                          stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, text=True) as host:
        try:
            with selectors.DefaultSelector() as selector:
                selector.register(host.stdout, selectors.EVENT_READ)
                if not selector.select(timeout=10):
                    raise ValueError("Timed out starting native server")
            line = host.stdout.readline().strip()
            if not line.startswith("Serving http://127.0.0.1:"):
                raise ValueError("Native server failed to start")
            url = urlsplit(line.split()[1])
            yield (url.hostname, url.port)
        finally:
            if host.poll() is None:
                host.terminate()
                try:
                    host.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    host.kill()
                    host.wait()
