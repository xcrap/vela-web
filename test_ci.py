"""Keep CI skip policy and platform selection independent of the host."""

from contextlib import redirect_stderr, redirect_stdout
import io
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import ci


class CrossBuild(unittest.TestCase):
    def options(self, *args, platform="darwin"):
        import portable
        with patch.object(ci.sys, "platform", platform), patch.object(ci.sys, "argv", ["web", *args]):
            return portable.arguments()

    def test_sysroot_discovery_and_overrides(self):
        plan = ("deploy:plan", "notes", "-o", "bundle")
        build = ("build", "notes", "-o", "server")
        with tempfile.TemporaryDirectory() as home, patch.dict(os.environ, HOME=home, clear=True):
            self.assertIsNone(self.options(*plan).sysroot)
            sdk = Path(home) / ".local/share/vela-sysroots/aarch64-linux-gnu"
            sdk.mkdir(parents=True)
            self.assertEqual(self.options(*plan).sysroot, sdk)
            self.assertEqual(self.options(*build, "--target", "aarch64-linux-gnu").sysroot, sdk)
            self.assertIsNone(self.options(*build, "--concurrent").sysroot)
            data = Path(home) / "data"
            os.environ["XDG_DATA_HOME"] = str(data)
            self.assertIsNone(self.options(*plan).sysroot)
            custom = data / "vela-sysroots/aarch64-linux-gnu"
            custom.mkdir(parents=True)
            self.assertEqual(self.options(*plan).sysroot, custom)
            os.environ["VELA_LINUX_SYSROOT"] = "~/other"
            self.assertEqual(self.options(*plan).sysroot, Path(home) / "other")
            self.assertEqual(self.options(*plan, "--sysroot", "explicit").sysroot, Path("explicit"))
            self.assertIsNone(self.options(*plan, platform="linux").sysroot)
            self.assertIsNone(self.options(*build, "--concurrent").sysroot)
            os.environ["VELA_LINUX_SYSROOT"] = ""
            self.assertIsNone(self.options(*plan).sysroot)


class Runtime(unittest.TestCase):
    def test_linux_build_includes_sqlite_and_sockets(self):
        # Exercise the actual runtime selection on both hosts without requiring GNUstep.
        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory)
            (work / "linux").mkdir()
            (work / "linux/entry.c").write_text(
                '#include "core.c"\nvoid probe(void) { (void)&vx_sql; (void)&vx_net_new; }\n'
            )
            source = ci.HERE.parent / "vela/src"
            ci.linux_build.runtime(work, work, source, work)


class Policy(unittest.TestCase):
    def invoke(self, *args, platform="darwin", machine="arm64", code=0):
        stream = io.StringIO()

        def fixture(path):
            def check():
                self.assertNotIn("VELA_DATABASE_URL", os.environ)
                self.assertEqual(os.environ["VELA_TEST_CHROMIUM"], "test-path")
            group = unittest.TestSuite([unittest.FunctionTestCase(check)])
            if path == "framework_tests.py":
                def missing():
                    raise unittest.SkipTest("set VELA_TEST_REDIS_SERVER for a TLS-enabled Redis")
                group.addTest(unittest.FunctionTestCase(missing))
            return group

        with patch.object(ci.sys, "platform", platform), patch.object(ci.platform, "machine", return_value=machine), \
             patch.object(ci.sys, "argv", ["ci.py", *args]), patch.object(ci, "load", side_effect=fixture), \
             patch.dict(os.environ, VELA_TEST_CHROMIUM="test-path", VELA_DATABASE_URL="invalid://never-use"), \
             redirect_stderr(stream), redirect_stdout(stream):
            try:
                status = ci.main()
            except SystemExit as error:
                status = error.code
        self.assertEqual(status, code, stream.getvalue())
        return stream.getvalue()

    def test_requirements(self):
        self.assertIn("SKIP  1", self.invoke("--require", "mysql"))
        self.assertIn("REQUIRED  1", self.invoke("--require", "redis", code=1))
        self.assertIn("REQUIRED  1", self.invoke("--require-integrations", code=1))

    def test_scaffold_selection(self):
        import cli
        with patch.object(cli.sys, "platform", "linux"), patch.object(cli.sys, "argv", ["cli.py", "new", "notes"]):
            with patch.object(ci.linux_build, "flags", side_effect=ValueError("not installed")):
                self.assertTrue(cli.portable_mode())
            with patch.object(ci.linux_build, "flags", return_value=["-fobjc-runtime=gcc"]):
                self.assertTrue(cli.portable_mode())
            with patch.object(ci.linux_build, "flags", return_value=["-fobjc-runtime=gnustep-2.0"]):
                self.assertFalse(cli.portable_mode())
            with patch.object(cli.sys, "argv", ["cli.py", "--framework", "new", "notes"]):
                self.assertFalse(cli.portable_mode())

    def test_platforms(self):
        with patch.object(ci.linux_build, "flags", return_value=["-fobjc-runtime=gnustep-2.0"]):
            full = self.invoke("--list", "--framework", platform="linux", machine="aarch64")
            self.assertIn("framework_tests.py", full)
        with patch.object(ci.linux_build, "flags", return_value=["-fobjc-runtime=gcc"]):
            linux = self.invoke("--list", platform="linux", machine="aarch64")
            for flag in ("--framework", "--require-integrations"):
                self.assertIn("LINUX.md", self.invoke(flag, platform="linux", machine="aarch64", code=2))
        self.assertIn("concurrent/test_isolation.py", linux)
        self.assertNotIn("framework_tests.py", linux)
        self.assertNotIn("framework_tests.py", self.invoke("--portable-only", "--require", "deploy"))
        self.assertIn("framework_tests.py", self.invoke("--list"))
        self.assertIn("ARM64", self.invoke(machine="x86_64", code=2))
        self.assertIn("portable mode", self.invoke("--portable-only", "--require", "browser", code=2))


if __name__ == "__main__":
    unittest.main()
