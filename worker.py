"""Build and supervise the opt-in persistent loopback worker."""
from contextlib import contextmanager
from pathlib import Path
import re
import selectors
import signal
import shutil
import subprocess
import sys
from types import SimpleNamespace

import pool

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
NATIVE = HERE / 'native'


def _entry(app, work):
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
    shutil.copyfile(NATIVE / 'server.vel', entry)
    return entry


def build_linux(app, work, sysroot, output):
    entry = _entry(app, work)
    subprocess.run([ROOT / 'vela', 'build', entry, '--target', 'aarch64-linux-gnu',
                    '--sysroot', sysroot, '--native', NATIVE / 'linux.link', '-o', output],
                   check=True)


def build(app, program):
    work = program.parent
    entry = _entry(app, work)
    if sys.platform == 'linux':
        subprocess.run([ROOT / 'vela', 'build', entry, '--native', NATIVE / 'linux.link',
                        '-o', program], check=True, stdout=subprocess.DEVNULL)
        return
    assembly = work / 'worker.s'
    subprocess.run([ROOT / 'vela', 'asm', entry, '-o', assembly], check=True)
    lib = Path('/opt/homebrew/opt/llhttp')
    if not (lib / 'include/llhttp.h').is_file():
        raise ValueError('Native mode needs the Homebrew llhttp package')
    subprocess.run(['clang', '-O3', '-mcpu=native', '-I', ROOT / 'packages/vela/src',
                    '-I', lib / 'include', '-L', lib / 'lib', assembly,
                    *sorted(NATIVE.glob('*.c')), '-lllhttp', '-o', program], check=True)


@contextmanager
def running(app, program, database, *, workers=1):
    if workers != 1:
        with pool.running(app, program, database, workers) as server:
            yield server
        return
    with subprocess.Popen([program, '0', database], cwd=app, stdout=subprocess.PIPE,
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


def serve(app, program, port, database, *, workers=1):
    """Stop the worker even if only the supervising CLI receives SIGTERM."""
    def shutdown(signum, frame):
        raise SystemExit(128 + signum)

    previous = {sig: signal.signal(sig, shutdown) for sig in (signal.SIGTERM, signal.SIGHUP)}
    try:
        if workers != 1:
            with pool.running(app, program, database, workers, port) as server:
                server.supervise()
            return
        # Keep terminal signals in the CLI and always reap its child.
        with subprocess.Popen([program, str(port), database], cwd=app,
                              start_new_session=True) as proc:
            try:
                status = proc.wait()
                if status:
                    raise subprocess.CalledProcessError(status, proc.args)
            finally:
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=2)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait()
    finally:
        for sig, old in previous.items():
            signal.signal(sig, old)
