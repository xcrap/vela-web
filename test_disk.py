"""Named private local disks. Synthetic files in isolated scratch directories only."""

from base64 import b64encode
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from build import compile_app

HERE = Path(__file__).resolve().parent
SCRATCH = HERE.parents[1] / ".build"
LIMIT = 8 * 1024 * 1024

SOURCE = r'''import disk
import web

fn run(action: string, name: string, path: string, value: string) -> Result {
    if action == "mkdir" { return disk.makeDirectory(name, path) }
    if action == "list" { return disk.list(name, path) }
    if action == "rmdir" { return disk.removeDirectory(name, path) }
    if action == "put" { return disk.put(name, path, value) }
    if action == "replace" { return disk.replace(name, path, value) }
    if action == "get" { return disk.get(name, path) }
    if action == "copy" { return disk.copyFile(name, path, value) }
    if action == "move" { return disk.moveFile(name, path, value) }
    if action == "delete" { return disk.delete(name, path) }
    if action == "exists" { return disk.exists(name, path) }
    if action == "metadata" { return disk.metadata(name, path) }
    return failure("Unknown fixture action")
}

fn main() {
    if web.isProduction() != 0 { fail("Fixture requires testing") }
    value = arg(4)
    if arg(5) == "--file" { value = readFile(arg(4))? }
    print(run(arg(1), arg(2), arg(3), value)?)
}
'''


def encode(data):
    return b64encode(data).decode()


class Disk(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        SCRATCH.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(prefix="disk-", dir=SCRATCH)
        cls.addClassCleanup(tmp.cleanup)
        cls.base = Path(tmp.name).resolve()
        cls.exe = cls.base / "fixture"
        for name in ("web.vel", "disk.vel", "validate.vel", "input.vel", "accept.vel", "strings.vel", "support.vel"):
            shutil.copyfile(HERE / "starter" / name, cls.base / name)
        (cls.base / "main.vel").write_text(SOURCE)
        compile_app(cls.base, cls.exe)
        cls.env = {"VELA_ENV": "testing", "VELA_WORKERS": "1", "HOME": str(cls.base),
                   "TMPDIR": str(cls.base), "PATH": os.environ["PATH"]}

    def setUp(self):
        work = tempfile.TemporaryDirectory(prefix="case-", dir=self.base)
        self.addCleanup(work.cleanup)
        self.work = Path(work.name)
        self.root = self.work / "local"
        self.root.mkdir(mode=0o700)
        self.root.chmod(0o700)
        self.outside = self.work / "outside"
        self.outside.mkdir()
        (self.outside / "secret.txt").write_bytes(b"secret")

    def command(self, *args, **env):
        options = dict(self.env, VELA_DISK_LOCAL=str(self.root))
        options.update(env)
        return [str(self.exe), *args], options

    def invoke(self, *args, ok=True, **env):
        argv, options = self.command(*args, **env)
        result = subprocess.run(argv, env=options, cwd=self.base, capture_output=True, timeout=30, text=True)
        self.assertEqual(result.returncode, 0 if ok else 1, result.stderr)
        return result.stdout.removesuffix("\n") if ok else result.stderr

    def rejects(self, message, *args, **env):
        self.assertIn(message, self.invoke(*args, ok=False, **env))

    def leftovers(self):
        return [p for p in self.root.rglob("*") if p.name.startswith(".vela-disk-")]

    def test_binary_round_trip_and_no_clobber(self):
        data = bytes([0, 254, 17, 255, 0, 10, 13])
        self.assertEqual(self.invoke("exists", "local", "docs/a.bin"), "false")
        self.assertEqual(self.invoke("put", "local", "docs/a.bin", encode(data)), "docs/a.bin")
        self.assertEqual((self.root / "docs/a.bin").read_bytes(), data)
        self.assertEqual((self.root / "docs/a.bin").stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.invoke("get", "local", "docs/a.bin"), encode(data))
        self.assertEqual(self.invoke("exists", "local", "docs/a.bin"), "true")
        self.assertEqual(self.invoke("exists", "local", "docs"), "true")
        self.rejects("Already exists", "put", "local", "docs/a.bin", encode(b"other"))
        self.assertEqual((self.root / "docs/a.bin").read_bytes(), data)
        meta = json.loads(self.invoke("metadata", "local", "docs/a.bin"))
        self.assertEqual((meta["type"], meta["size"]), ("file", len(data)))
        self.assertEqual(meta["modified"], int((self.root / "docs/a.bin").stat().st_mtime))
        self.assertEqual(json.loads(self.invoke("metadata", "local", "docs"))["type"], "directory")
        self.invoke("replace", "local", "docs/a.bin", encode(b"new"))
        self.assertEqual((self.root / "docs/a.bin").read_bytes(), b"new")
        self.invoke("put", "local", "empty", "")
        self.assertEqual(self.invoke("get", "local", "empty"), "")
        self.assertEqual(self.invoke("delete", "local", "docs/a.bin"), "docs/a.bin")
        self.assertEqual(self.invoke("exists", "local", "docs/a.bin"), "false")
        self.rejects("Not found", "delete", "local", "docs/a.bin")
        self.rejects("Not found", "get", "local", "missing/a.bin")
        self.rejects("Not found", "metadata", "local", "missing")
        self.rejects("Not a file", "delete", "local", "docs")
        self.rejects("Not a file", "get", "local", "docs")
        self.rejects("Not a file", "replace", "local", "docs", encode(b"x"))
        self.rejects("Not a directory", "put", "local", "empty/inner", encode(b"x"))
        self.assertEqual(self.leftovers(), [])

    def test_directories(self):
        self.assertEqual(self.invoke("list", "local", ""), "")
        self.assertEqual(self.invoke("mkdir", "local", "a/b/c"), "a/b/c")
        self.invoke("mkdir", "local", "a/b/c")
        self.assertEqual((self.root / "a/b/c").stat().st_mode & 0o077, 0)
        self.invoke("put", "local", "a/b/c/z.txt", encode(b"z"))
        self.invoke("put", "local", "a/b/A.txt", encode(b"A"))
        (self.root / "a/b/.hidden").write_bytes(b"h")
        os.mkfifo(self.root / "a/b/pipe")
        (self.root / "a/b/link").symlink_to(self.outside)
        self.assertEqual(self.invoke("list", "local", ""), "a/")
        self.assertEqual(self.invoke("list", "local", "a/b").splitlines(), ["A.txt", "c/"])
        self.rejects("Already exists", "mkdir", "local", "a/b/A.txt")
        self.rejects("Directory not empty", "rmdir", "local", "a/b/c")
        self.rejects("Not a directory", "rmdir", "local", "a/b/A.txt")
        self.rejects("Not a directory", "list", "local", "a/b/A.txt")
        self.rejects("Invalid disk path", "rmdir", "local", "")
        self.rejects("Not found", "list", "local", "nope")
        self.rejects("Unsupported entry", "exists", "local", "a/b/pipe")
        self.rejects("Not a file", "get", "local", "a/b/pipe")
        self.invoke("delete", "local", "a/b/c/z.txt")
        self.invoke("rmdir", "local", "a/b/c")
        self.assertFalse((self.root / "a/b/c").exists())
        self.rejects("Not found", "rmdir", "local", "a/b/c")

    def test_copy_and_move(self):
        data = bytes(range(256))
        self.invoke("put", "local", "src.bin", encode(data))
        self.invoke("put", "local", "taken", encode(b"keep"))
        self.assertEqual(self.invoke("copy", "local", "src.bin", "deep/copy.bin"), "deep/copy.bin")
        self.assertEqual((self.root / "deep/copy.bin").read_bytes(), data)
        self.rejects("Already exists", "copy", "local", "src.bin", "taken")
        self.rejects("Already exists", "move", "local", "src.bin", "taken")
        self.rejects("Already exists", "move", "local", "src.bin", "src.bin")
        self.assertEqual((self.root / "taken").read_bytes(), b"keep")
        self.assertEqual(self.invoke("move", "local", "src.bin", "moved/x.bin"), "moved/x.bin")
        self.assertFalse((self.root / "src.bin").exists())
        self.assertEqual((self.root / "moved/x.bin").read_bytes(), data)
        self.rejects("Not found", "copy", "local", "src.bin", "again")
        self.rejects("Not found", "move", "local", "src.bin", "again")
        self.rejects("Not a file", "move", "local", "deep", "elsewhere")
        self.rejects("Invalid disk path", "copy", "local", "taken", "../escape")
        self.rejects("Invalid disk path", "move", "local", "taken", "/tmp/escape")
        self.assertEqual(self.leftovers(), [])

    def test_traversal_rejected(self):
        for path in ("../x", "/abs", "a//b", "a/./b", "a/../b", ".hidden", "a/.x", "a/", ".",
                     "a\\b", "a b", "café", "x" * 256, "/".join(["d"] * 33), "a/" * 512 + "b"):
            self.rejects("Invalid disk path", "put", "local", path, encode(b"x"))
            self.rejects("Invalid disk path", "exists", "local", path)
        self.rejects("Invalid disk path", "get", "local", "")
        self.assertEqual(sorted(p.name for p in self.root.iterdir()), [])
        self.assertEqual(self.invoke("put", "local", "/".join(["d"] * 32), encode(b"deep")), "/".join(["d"] * 32))

    def test_symlinks_not_followed(self):
        (self.root / "dir").symlink_to(self.outside)
        (self.root / "file").symlink_to(self.outside / "secret.txt")
        self.invoke("put", "local", "real", encode(b"r"))
        link = "Symbolic links are not followed"
        self.rejects(link, "put", "local", "dir/new", encode(b"x"))
        self.rejects(link, "mkdir", "local", "dir/sub")
        self.rejects(link, "list", "local", "dir")
        self.rejects(link, "get", "local", "file")
        self.rejects(link, "get", "local", "dir/secret.txt")
        self.rejects(link, "exists", "local", "file")
        self.rejects(link, "metadata", "local", "dir")
        self.rejects(link, "delete", "local", "file")
        self.rejects(link, "rmdir", "local", "dir")
        self.rejects(link, "copy", "local", "file", "stolen")
        self.rejects(link, "move", "local", "real", "dir/real")
        self.rejects("Already exists", "put", "local", "file", encode(b"x"))
        self.rejects(link, "mkdir", "local", "file")
        self.invoke("replace", "local", "file", encode(b"replaced"))
        self.assertFalse((self.root / "file").is_symlink())
        self.assertEqual(sorted(p.name for p in self.outside.iterdir()), ["secret.txt"])
        self.assertEqual((self.outside / "secret.txt").read_bytes(), b"secret")
        self.assertEqual(self.invoke("list", "local", "").splitlines(), ["file", "real"])

    def test_invalid_configuration(self):
        self.rejects("Disk is not configured", "list", "other", "")
        self.rejects("Disk is not configured", "list", "local", "", VELA_DISK_LOCAL="")
        for name in ("", "Local", "../local", "local/x", "1local", "l" * 33, "lo-cal"):
            self.rejects("Invalid disk name", "list", name, "")
        (self.work / "file").write_bytes(b"")
        (self.work / "alias").symlink_to(self.root)
        open_dir = self.work / "open"
        open_dir.mkdir()
        open_dir.chmod(0o750)
        for root in ("local", str(self.root) + "/", str(self.root) + "/.", str(self.work / "local/../local"),
                     str(self.work / "missing"), str(self.work / "file"), str(self.work / "alias"),
                     str(open_dir), "/", "/" + "x" * 1100):
            self.rejects("Invalid disk root", "list", "local", "", VELA_DISK_LOCAL=root)
        self.rejects("Invalid disk root", "put", "local", "x", encode(b"x"), VELA_DISK_LOCAL=str(open_dir))
        self.assertEqual(list(open_dir.iterdir()), [])
        second = self.work / "second_disk"
        second.mkdir(mode=0o700)
        second.chmod(0o700)
        self.invoke("put", "media_2", "x", encode(b"2"), VELA_DISK_MEDIA_2=str(second))
        self.assertEqual((second / "x").read_bytes(), b"2")
        self.assertFalse((self.root / "x").exists())

    def test_bounds_and_encoding(self):
        for value in ("abc", "AA==\n", "!!!!", "AAA=AAAA", " QQ==", "QR=="):
            self.rejects("Invalid Base64", "put", "local", "bad", value)
        self.assertFalse((self.root / "bad").exists())
        exact = self.work / "exact.b64"
        exact.write_text(encode(b"\xab" * LIMIT))
        self.invoke("put", "local", "exact", str(exact), "--file")
        self.assertEqual((self.root / "exact").stat().st_size, LIMIT)
        self.assertEqual(len(self.invoke("get", "local", "exact")), exact.stat().st_size)
        over = self.work / "over.b64"
        over.write_text(encode(b"\x01" * (LIMIT + 1)))
        self.rejects("File exceeds 8 MiB", "put", "local", "over", str(over), "--file")
        self.assertFalse((self.root / "over").exists())
        with open(self.root / "large", "wb") as f:
            f.truncate(LIMIT + 1)
        self.rejects("File exceeds 8 MiB", "get", "local", "large")
        self.rejects("File exceeds 8 MiB", "copy", "local", "large", "copy")
        self.assertEqual(json.loads(self.invoke("metadata", "local", "large"))["size"], LIMIT + 1)
        crowd = self.root / "crowd"
        crowd.mkdir()
        for i in range(10000):
            (crowd / f"f{i}").touch()
        self.assertEqual(len(self.invoke("list", "local", "crowd").splitlines()), 10000)
        (crowd / "f10000").touch()
        self.rejects("Directory exceeds 10000 entries", "list", "local", "crowd")

    def test_concurrent_writers_never_clobber(self):
        def race(make):
            procs = []
            for i in range(8):
                argv, env = self.command(*make(i))
                procs.append(subprocess.Popen(argv, env=env, cwd=self.base, stdout=subprocess.PIPE,
                                              stderr=subprocess.PIPE, text=True))
            results = [(p.wait(timeout=30), p.communicate()[1]) for p in procs]
            winners = [i for i, (code, _) in enumerate(results) if code == 0]
            self.assertEqual(len(winners), 1, results)
            for code, err in results:
                if code:
                    self.assertIn("Already exists", err)
            return winners[0]
        won = race(lambda i: ("put", "local", "shared/one", encode(bytes([i]) * 4096)))
        self.assertEqual((self.root / "shared/one").read_bytes(), bytes([won]) * 4096)
        for i in range(8):
            self.invoke("put", "local", f"src{i}", encode(bytes([i])))
        won = race(lambda i: ("move", "local", f"src{i}", "shared/two"))
        self.assertEqual((self.root / "shared/two").read_bytes(), bytes([won]))
        self.assertFalse((self.root / f"src{won}").exists())
        won = race(lambda i: ("copy", "local", f"src{(won + 1) % 8}", "shared/three"))
        self.assertEqual(self.leftovers(), [])


if __name__ == "__main__":
    unittest.main()
