"""Run Vela Web's loopback tests on an ARM64 macOS or GNU/Linux runner."""

import argparse
from collections import Counter
import importlib.util
import os
from pathlib import Path
import platform
import sys
import unittest

import linux_build

HERE = Path(__file__).resolve().parent
PORTABLE = ("test.py", "native/test_http.py", "native/test_cli.py", "native/test_pool.py",
            "concurrent/test_cli.py", "concurrent/test_isolation.py", "concurrent/test_plan.py")

# These markers are the prerequisites reported by the tests themselves.
REQUIREMENTS = {
    "databases": "VELA_WEB_TEST_SERVERS",
    "mysql": "VELA_TEST_MYSQL_HOME",
    "redis": "VELA_TEST_REDIS_SERVER",
    "clients": "VELA_TEST_CLIENTS",
    "browser": "VELA_TEST_BROWSER",
    "caddy": "VELA_TEST_CADDY",
    "libsodium": "libsodium",
    "deploy": "VELA_LINUX_SYSROOT",
}
PORTABLE_REQUIREMENTS = {"deploy"}


def arguments():
    parser = argparse.ArgumentParser(description=__doc__)
    scope = parser.add_mutually_exclusive_group()
    scope.add_argument("--portable-only", action="store_true", help="run just portable and concurrent suites")
    scope.add_argument("--framework", action="store_true", help="require the full framework host")
    parser.add_argument("--require", action="append", choices=REQUIREMENTS, default=[], help="fail if skipped, repeatable")
    parser.add_argument("--require-integrations", action="store_true", help="fail on every skipped test")
    parser.add_argument("--list", action="store_true", help="show suite selection without running tests")
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args()
    if (sys.platform, platform.machine()) not in {("darwin", "arm64"), ("linux", "aarch64")}:
        parser.error("Use an Apple Silicon or Linux ARM64 runner")
    available = sys.platform == "darwin" or linux_build.available()
    if not available and (args.framework or args.require_integrations and not args.portable_only):
        parser.error("Install the full framework host (LINUX.md) or explicitly select --portable-only")
    args.framework = available and not args.portable_only
    if not args.framework and set(args.require) - PORTABLE_REQUIREMENTS:
        parser.error("Only deploy is an optional integration in portable mode")
    return args


def load(path):
    # Both transports have a test_cli.py. Give each module a distinct identity.
    name = "web_ci_" + path[:-3].replace("/", "_")
    spec = importlib.util.spec_from_file_location(name, HERE / path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    suite = unittest.TestLoader().loadTestsFromModule(module)
    if not suite.countTestCases():
        raise ValueError(f"No tests discovered in {path}")
    return suite


def required_skips(skips, required, strict):
    return [reason for reason in skips if strict or any(REQUIREMENTS[key] in reason for key in required)]


def main():
    args = arguments()
    # Do not let an application URL, auth backend or delivery configuration
    # select a real service in a test. Keep explicit test fixture locations.
    for name in list(os.environ):
        if name.startswith("VELA_") and not name.startswith(("VELA_TEST_", "VELA_LINUX_")) and name != "VELA_WEB_TEST_SERVERS":
            del os.environ[name]
    if args.framework:
        if args.require_integrations or "databases" in args.require:
            os.environ["VELA_WEB_TEST_SERVERS"] = "1"
        if args.require_integrations or "browser" in args.require:
            os.environ["VELA_TEST_BROWSER"] = "1"
    files = [*PORTABLE]
    if args.framework:
        files.append("framework_tests.py")
    else:
        print("Portable scope. The full framework suite is excluded.", flush=True)
    tests = unittest.TestSuite()
    for path in files:
        group = load(path)
        print(f"{path}  {group.countTestCases()} tests", flush=True)
        tests.addTests(group)
    if args.list:
        return 0
    result = unittest.TextTestRunner(verbosity=2 if args.verbose else 1).run(tests)
    reasons = Counter(reason for _, reason in result.skipped)
    missing = required_skips(reasons, args.require, args.require_integrations)
    print(f"Web CI ran {result.testsRun} tests with {len(result.skipped)} skipped.")
    for reason, count in sorted(reasons.items()):
        status = "REQUIRED" if reason in missing else "SKIP"
        print(f"{status}  {count}  {reason}")
    if missing:
        print("Required integration checks were skipped.", file=sys.stderr)
    return int(bool(missing) or not result.wasSuccessful())


if __name__ == "__main__":
    sys.exit(main())
