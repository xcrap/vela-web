"""Build and supervise the opt-in persistent loopback worker."""
from contextlib import contextmanager
from pathlib import Path
import os
import re
import selectors
import signal
import shutil
import subprocess
import sys
from types import SimpleNamespace

import pool
from web_compiler import compiler_environment

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
NATIVE = HERE / 'native'
CONCURRENT = HERE / 'concurrent'


def _entry(app, work, wrapper=NATIVE):
    # Compile a wrapper against normal project imports, without rewriting the app.
    source = work / 'src'
    source.mkdir()
    for module in app.glob('*.vel'):
        if module.is_symlink() or not module.is_file():
            raise ValueError(f'Expected a regular source file: {module}')
        shutil.copyfile(module, source / module.name)
    entry = source / '__vela_server.vel'
    if entry.exists():
        raise ValueError(f'{entry.name} is reserved for native mode')
    shutil.copyfile(wrapper / 'server.vel', entry)
    return entry


def build_linked(app, work, sysroot, output, *, concurrent=False, quiet=False):
    apple = not sysroot and sys.platform == "darwin"
    if output.is_symlink() or output.suffix.lower() in ('.vel', '.sql', '.json', '.sqlite3'):
        raise ValueError(f'Unsafe output path {output}')
    if output.exists():
        if not output.is_file():
            raise ValueError(f'Expected an output file at {output}')
        with output.open('rb') as previous:
            magic = b'\xcf\xfa\xed\xfe' if apple else b'\x7fELF'
            if previous.read(4) != magic or b'Serving http://127.0.0.1:' not in previous.read():
                raise ValueError(f'Refusing to overwrite an unrelated file at {output}')
    target = ['--target', 'aarch64-linux-gnu', '--sysroot', Path(sysroot).absolute()] if sysroot else []
    entry = _entry(app, work, CONCURRENT if concurrent else NATIVE)
    link = NATIVE / 'linux.link'
    if concurrent:
        link = CONCURRENT / ('apple.link' if apple else 'worker.link')
    # Runtime errors name source files as given here. Leave the copy's folder out.
    subprocess.run([ROOT / 'vela', 'build', entry.name, *target, '--native', link, '-o', output.absolute()],
                   cwd=entry.parent, env=compiler_environment(), check=True,
                   stdout=subprocess.DEVNULL if quiet else None)


def build(app, program, *, concurrent=False):
    work = program.parent
    if sys.platform == 'linux' or concurrent:
        build_linked(app, work, None, program, concurrent=concurrent, quiet=True)
        return
    entry = _entry(app, work)
    assembly = work / 'worker.s'
    subprocess.run([ROOT / 'vela', 'asm', entry.name, '-o', assembly.absolute()],
                   cwd=entry.parent, env=compiler_environment(), check=True)
    lib = Path('/opt/homebrew/opt/llhttp')
    if not (lib / 'include/llhttp.h').is_file():
        raise ValueError('Native mode needs the Homebrew llhttp package')
    subprocess.run(['clang', '-O3', '-mcpu=native', '-I', ROOT / 'packages/vela/src',
                    '-I', lib / 'include', '-L', lib / 'lib', assembly,
                    *sorted(NATIVE.glob('*.c')), ROOT / 'packages/vela-sqlite/src/worker.c',
                    '-lllhttp', '-lsqlite3', '-o', program], check=True)


@contextmanager
def running(app, program, database, *, workers=1, concurrent=False):
    if workers != 1 and not concurrent:
        with pool.running(app, program, database, workers) as server:
            yield server
        return
    args = [program, '0', database] + ([str(workers)] if concurrent else [])
    with subprocess.Popen(args, cwd=app, stdout=subprocess.PIPE,
                          stdin=subprocess.DEVNULL, text=True) as proc:
        try:
            with selectors.DefaultSelector() as selector:
                selector.register(proc.stdout, selectors.EVENT_READ)
                if not selector.select(5):
                    raise ValueError('Timed out waiting for the native listener')
            match = re.fullmatch(r'Serving http://127\.0\.0\.1:(\d+)/', proc.stdout.readline().strip())
            if not match:
                raise ValueError('Native listener failed to start')
            yield SimpleNamespace(server_address=('127.0.0.1', int(match[1])), process=proc, processes=(proc,))
            if proc.poll() is not None:
                raise ValueError(f'Native listener exited unexpectedly with status {proc.returncode}')
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()


def serve(app, program, port, database, *, workers=1, concurrent=False, handler_timeout_ms=5000):
    """Stop the worker even if only the supervising CLI receives SIGTERM."""
    def shutdown(signum, frame):
        raise SystemExit(128 + signum)

    previous = {sig: signal.signal(sig, shutdown) for sig in (signal.SIGTERM, signal.SIGHUP)}
    try:
        if not concurrent:
            with pool.running(app, program, database, workers, port, handler_timeout_ms) as server:
                server.supervise()
            return
        # Terminal signals go to the CLI. The listener also watches for
        # EOF if the CLI is abruptly killed and cannot run its finally.
        read_fd, write_fd = os.pipe()
        args = [program, str(port), database, str(workers), str(handler_timeout_ms), str(read_fd)]
        with os.fdopen(read_fd, 'rb'), os.fdopen(write_fd, 'wb'), \
                subprocess.Popen(args, cwd=app, pass_fds=(read_fd,), start_new_session=True) as proc:
            try:
                status = proc.wait()
                if status:
                    raise subprocess.CalledProcessError(status, proc.args)
            finally:
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        # Give the HTTP listener its signal-driven drain window.
                        proc.wait(timeout=12)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait()
    finally:
        for sig, old in previous.items():
            signal.signal(sig, old)
