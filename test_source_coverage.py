"""Executable statements and branch outcomes come from the compiled handlers."""

import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from build import ROOT, SCRATCH
from source_coverage import rust_compiler


MODULE = '''fn label(name: string) -> string {
    if name == "Pico" { return "high" }
    else if name == "São Jorge" {
        return "ridge"
    }
    i = 0
    while i < 2 { i = i + 1 }
    return "other"
}
'''

APP = '''import web
import router
import routes
import island

fn main() {
    r = web.request()
    g = routes.start(r, router.start(r))
    g = routes.get(g, "/islands/{name}", fn[](a) {
        name = routes.param(a, "name")
        if name == "{" { return web.error(400, "bad") }
        return web.html(200, island.label(name))
    })
    if r.method != "--routes" { web.send(routes.finish(g)) }
}
'''


class CoverageTools(unittest.TestCase):
    def test_find_rustc_without_modifying_path(self):
        with tempfile.TemporaryDirectory() as work, patch.dict(os.environ, HOME=work, PATH=work):
            with self.assertRaisesRegex(ValueError, "rustc"):
                rust_compiler()
            local = Path(work) / ".cargo/bin/rustc"
            local.parent.mkdir(parents=True)
            local.touch(mode=0o755)
            self.assertEqual(rust_compiler(), str(local))
            preferred = Path(work) / "rustc"
            preferred.touch(mode=0o755)
            self.assertEqual(rust_compiler(), str(preferred))
            self.assertEqual(os.environ["PATH"], work)


class Sources(unittest.TestCase):
    def setUp(self):
        SCRATCH.mkdir(exist_ok=True)
        temp = tempfile.TemporaryDirectory(dir=SCRATCH)
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.app = self.root / "Área de teste"
        self.report = self.root / "lines.json"
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("VELA_")}
        self.cli("new")
        (self.app / "island.vel").write_text(MODULE)
        (self.app / "main.vel").write_text(APP)
        (self.app / "tests.json").write_text(json.dumps([
            {"method": "GET", "path": "/islands/Pico", "status": 200, "text": "high"}]))
        (self.app / "tests").mkdir(exist_ok=True)
        (self.app / "tests/second.json").write_text(json.dumps([
            {"method": "GET", "path": "/islands/Flores", "status": 200, "text": "other"}]))

    def cli(self, command, *args, ok=True):
        result = subprocess.run([ROOT / "vela", "web", command, self.app, *args], cwd=ROOT, env=self.env,
                                timeout=120, text=True, capture_output=True)
        self.assertEqual(result.returncode == 0, ok, result.stderr + result.stdout)
        return result.stdout if ok else result.stderr

    def test_parallel_branches_and_floors(self):
        route = self.root / "routes.json"
        lcov = self.root / "source.info"
        args = ("--source-coverage", self.report, "--lcov", lcov, "--source-file", "island.vel",
                "--coverage", route, "--jobs", "2")
        err = self.cli("suite", *args, "--min-lines", "100", "--min-branches", "83.334", ok=False)
        self.assertIn("Source lines 5/6", err)
        self.assertIn("Source branches 5/6", err)
        result = json.loads(self.report.read_text())
        self.assertEqual(list(result["files"]), ["island.vel"])
        self.assertNotIn(str(self.root), self.report.read_text())
        file = result["files"]["island.vel"]
        self.assertEqual(file["lines"]["4"], 0)
        self.assertEqual(file["lines"]["7"], 3)
        data = lcov.read_text()
        self.assertIn("SF:island.vel\nDA:2,2", data)
        self.assertIn("BRF:6\nBRH:5\nend_of_record", data)
        self.assertEqual([edge["hits"] for edge in file["branches"]], [1, 1, 0, 1, 2, 1])
        self.assertEqual(json.loads(route.read_text())["covered"], 1)
        self.assertEqual((self.app / "island.vel").read_text(), MODULE)
        self.assertFalse((self.app / "vwcov.vel").exists())
        self.assertIn("new output file", self.cli("suite", "--source-coverage", self.report, ok=False))

    def test_early_return_counts_line_without_either_outcome(self):
        module = '''import json

fn label(name: string) -> string {
    result = read("{}")
    if name == "Pico" { return "high" }
    return "other"
}
fn read(input: string) -> Result {
    if json.getString(input, "missing")? == "" { return success("") }
    return success("present")
}
'''
        (self.app / "island.vel").write_text(module)
        self.cli("suite", "--source-file", "island.vel", "--source-coverage", self.report)
        file = json.loads(self.report.read_text())["files"]["island.vel"]
        self.assertEqual(file["lines"]["9"], 2)
        self.assertEqual(file["lines"]["10"], 0)
        self.assertEqual([edge["hits"] for edge in file["branches"] if edge["line"] == 9], [0, 0])

    def test_extended_branches_preserve_evaluation_and_typed_payloads(self):
        module = '''fn label(name: string) -> string {
    value = count(name)
    if value.ok { return "high" }
    return "other"
}
fn valid(check: Result<bool>) -> Result<bool> {
    return success(check?)
}
fn count(name: string) -> Result<u64> {
    size = 0
    for byte in name {
        if (byte == 80 || byte == 70) && size == 0 { size = size + 1 }
    }
    for i in 0..size { size = size + i }
    chosen = valid(success(name == "Pico"))
    if !chosen? { return failure("not selected") }
    return success(size)
}
'''
        (self.app / "island.vel").write_text(module)
        self.cli("suite", "--source-file", "island.vel", "--source-coverage", self.report, "--all-branches")
        edges = json.loads(self.report.read_text())["files"]["island.vel"]["branches"]
        for kind, counts in [("for", [10, 2, 2, 2]), ("&&", [2, 8]), ("||", [1, 9]), ("?", [2, 0, 2, 0])]:
            self.assertEqual([edge["hits"] for edge in edges if edge["kind"] == kind], counts, kind)

    def test_extended_propagation_counts_success_and_failure(self):
        module = r'''import json
fn label(name: string) -> string {
    result = extract(name)
    if result.ok { return "high" }
    return "other"
}
fn extract(name: string) -> Result {
    return success(json.getString("{\"Pico\":\"peak\"}", name)?)
}
'''
        (self.app / "island.vel").write_text(module)
        self.cli("suite", "--source-file", "island.vel", "--source-coverage", self.report, "--all-branches")
        edges = json.loads(self.report.read_text())["files"]["island.vel"]["branches"]
        self.assertEqual([edge["hits"] for edge in edges if edge["kind"] == "?"], [1, 1])

    def test_match_arms_count_lines(self):
        module = '''const peak = "Pico"
enum Height { Low, Middle, High }

fn label(name: string) -> string {
    result = height(name)
    match result.value {
        Low { return "other" }
        Middle, High {
            if result.ok && result.value == Height.High { return "high" }
            return "ridge"
        }
    }
}
fn height(name: string) -> Result<Height> {
    return success(known(name)?)
}
fn known(name: string) -> Result<Height> {
    if name == peak { return success(Height.High) }
    return failure("unknown island")
}
'''
        (self.app / "island.vel").write_text(module)
        self.cli("suite", "--source-file", "island.vel", "--source-coverage", self.report, "--all-branches")
        file = json.loads(self.report.read_text())["files"]["island.vel"]
        self.assertEqual([file["lines"][n] for n in ("6", "7", "9", "10")], [2, 1, 1, 0])
        self.assertEqual([edge["hits"] for edge in file["branches"] if edge["kind"] == "?"], [1, 1])

    def test_closure_and_file_selection(self):
        source = self.app / "island.vel"
        source.rename(self.app / "labels.vel")
        source.symlink_to("labels.vel")
        self.cli("suite", "--source-coverage", self.report, "--source-file", "main.vel", "--min-lines", "90")
        self.assertTrue(source.is_symlink())
        result = json.loads(self.report.read_text())
        self.assertEqual([b["hits"] for b in result["files"]["main.vel"]["branches"]], [0, 2, 2, 0])
        self.assertIn("Not an imported app source", self.cli("suite", "--source-file", "../bad.vel", ok=False))
        self.assertIn("separate", self.cli("suite", "--source-coverage", self.root / "out",
                                           "--coverage", self.root / "out", ok=False))


if __name__ == "__main__":
    unittest.main()
