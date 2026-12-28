"""Keep CI skip policy and platform selection independent of the host."""

from contextlib import redirect_stderr, redirect_stdout
import io
import os
import unittest
from unittest.mock import patch

import ci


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

    def test_platforms(self):
        linux = self.invoke("--list", platform="linux", machine="aarch64")
        self.assertIn("concurrent/test_isolation.py", linux)
        self.assertNotIn("framework_tests.py", linux)
        self.assertNotIn("framework_tests.py", self.invoke("--portable-only", "--require", "deploy"))
        self.assertIn("framework_tests.py", self.invoke("--list"))
        self.assertIn("ARM64", self.invoke(machine="x86_64", code=2))
        self.assertIn("portable mode", self.invoke("--portable-only", "--require", "browser", code=2))


if __name__ == "__main__":
    unittest.main()
