"""One loopback listener shared by a bounded set of native processes."""
from bisect import insort
from contextlib import contextmanager
import selectors
import socket
import subprocess
import sys
import time

MAX_WORKERS = 16


def stop(processes):
    """Terminate all children together, then enforce one shutdown deadline."""
    for proc in processes:
        proc.terminate()
    deadline = time.monotonic() + 2
    for proc in processes:
        try:
            proc.wait(timeout=max(0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()


class Pool:
    def __init__(self, app, program, database, listener, selector, handler_timeout_ms):
        self.handler_timeout_ms = handler_timeout_ms
        self.app, self.program, self.database = app, program, database
        self.listener, self.selector = listener, selector
        self.server_address = listener.getsockname()
        self.children = {}

    @property
    def processes(self):
        return tuple(self.children.values())

    def start(self):
        # The child acknowledges adoption over a private socket. It also
        # watches that socket for EOF, including an abrupt supervisor death.
        parent, child = socket.socketpair()
        try:
            with child:
                handles = (self.listener.fileno(), child.fileno())
                descriptor = "fd:%d:%d" % handles
                if self.handler_timeout_ms is not None:
                    descriptor += f":{self.handler_timeout_ms}"
                proc = subprocess.Popen([self.program, descriptor, self.database], cwd=self.app,
                                        pass_fds=handles, stdin=subprocess.DEVNULL,
                                        start_new_session=True)
                self.children[parent] = proc
            parent.settimeout(5)
            if parent.recv(1) != b"+":
                raise ValueError("Native worker failed before accepting requests")
            self.selector.register(parent, selectors.EVENT_READ)
        except BaseException:
            parent.close()
            proc = self.children.pop(parent, None)
            if proc:
                stop([proc])
            raise

    def check(self):
        for proc in self.processes:
            if proc.poll() is not None:
                raise ValueError(f"Native worker exited unexpectedly with status {proc.returncode}")

    def supervise(self):
        """Development mode only. Tests and measurements fail on any exit."""
        print("Serving http://%s:%d/" % self.server_address, flush=True)
        failures, replacements = [], []
        while True:
            # Back off crash loops without sleeping on the control channels
            # or tearing down healthy workers and their in-flight requests.
            wait = max(0, replacements[0] - time.monotonic()) if replacements else None
            for key, _ in self.selector.select(wait):
                sock = key.fileobj
                self.selector.unregister(sock)
                sock.close()
                proc = self.children.pop(sock)
                stop([proc])
                now = time.monotonic()
                failures = [t for t in failures[-6:] if now - t < 10]
                delay = 0 if len(failures) < 3 else .125 * 2 ** (len(failures) - 3)
                failures.append(now)
                insort(replacements, now + delay)
                print(f"Replacing native worker after exit {proc.returncode}", file=sys.stderr)
            while replacements and replacements[0] <= time.monotonic():
                replacements.pop(0)
                try:
                    self.start()
                except (ValueError, OSError) as exc:
                    print(f"Native replacement failed, retrying in one second ({exc})", file=sys.stderr)
                    insort(replacements, time.monotonic() + 1)


@contextmanager
def running(app, program, database, workers, port=0, handler_timeout_ms=None):
    if not 1 <= workers <= MAX_WORKERS:
        raise ValueError(f"Expected 1..{MAX_WORKERS} workers for a pool")
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener, selectors.DefaultSelector() as selector:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(("127.0.0.1", port))
        listener.listen(32)
        pool = Pool(app, program, database, listener, selector, handler_timeout_ms)
        try:
            for _ in range(workers):
                pool.start()
            pool.check()
            yield pool
            pool.check()
        finally:
            stop(pool.processes)
            for sock in pool.children:
                sock.close()
