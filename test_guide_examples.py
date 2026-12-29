"""Check complete Vela examples against the modules delivered to a new app."""

import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from build import compiler_environment, HERE, ROOT, SCRATCH, supports_db_reactor
from cli import scaffold
from integrations import search


class GuideExamples(unittest.TestCase):
    def test_native_driver_selection(self):
        with patch("build.sys.platform", "linux"), patch.dict(os.environ, {}, clear=True):
            self.assertEqual(compiler_environment()["VELA_DRIVER"], "reference")
            self.assertNotIn("VELA_DRIVER", os.environ)
            os.environ["VELA_DRIVER"] = "default"
            self.assertEqual(compiler_environment()["VELA_DRIVER"], "reference")
            os.environ["VELA_DRIVER"] = "self-hosted"
            self.assertEqual(compiler_environment()["VELA_DRIVER"], "self-hosted")
        with patch("build.sys.platform", "darwin"), patch.dict(os.environ, {}, clear=True):
            self.assertNotIn("VELA_DRIVER", compiler_environment())

    def test_isolated_search_verifier(self):
        compiler = os.environ.get("VELA_WEB_COMPILER") or ROOT / "vela"
        SCRATCH.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=SCRATCH) as path:
            app = Path(path)
            for name in search.MODULES:
                shutil.copyfile(HERE / "starter" / (name + ".vel"), app / (name + ".vel"))
            shutil.copyfile(HERE / "integrations/search/main.vel", app / "main.vel")
            run = subprocess.run([compiler, "check", "main.vel"], cwd=app, text=True, env=compiler_environment(),
                                 capture_output=True, timeout=30)
            self.assertEqual(run.returncode, 0, run.stdout + run.stderr)

    def test_driver_and_service_examples(self):
        compiler = os.environ.get("VELA_WEB_COMPILER") or ROOT / "vela"
        reactor = supports_db_reactor(compiler)
        SCRATCH.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=SCRATCH) as path:
            app = Path(path) / "example"
            scaffold(app, quiet=True)
            if reactor:
                shutil.copyfile(HERE / "reactor/dbReactor.vel", app / "dbReactor.vel")
            for guide, modules in {
                "model-lifecycle": {"ormModel"},
                "search-bulk": {"ormSearchProfile"},
                "search-joined": {"ormSearchProfile"},
                "search-relations": {"ormSearchRelations"},
                "search-setup": {"ormSearchSetup"},
                "soft-deletes": {"ormSoftDeletes"},
                "embedding-providers": {"embeddings"},
                "search-futures": {"ormSearchProfile", "ormAsync"},
                "local-search": {"ormLocalSearch"},
                "algolia-queries": {"ormSearchQuery"},
                "slack-controls": {"slackControls"},
                "search-profiles": {"ormSearchProfile", "ormSearchQuery"},
                "workflow-inbox": {"workflow", "workflowInbox"},
                "redis-data": {"redis"},
                "slack-apps": {"slackApps"},
                "ai-tools": {"aiDynamic", "aiHosted", "aiSimilarity"},
                "storage-streams": {"cloud"},
                "database": {"ormConnections", "ormStream", "db", "ormVector", "ormAsync", "ormBatch", "ormsearch", "ormSearchBatch",
                             "ormHooks", "ormHybrid", "ormSearchQuery", "ormSemantic", "routeModels"},
                "http": {"domains", "jsonStream"},
                "services": {"redis", "agentSteps", "slack", "slackJobs", "mail", "aiImages"},
                "cloud": {"cloud", "disk"},
            }.items():
                seen = set()
                text = (HERE / "docs" / (guide + ".md")).read_text()
                for block in re.finditer(r"^```vela\n(import .*?)^```", text, re.M | re.S):
                    code = block.group(1)
                    imports = set(re.findall(r"^import (\w+)$", code, re.M))
                    if not modules.intersection(imports) or ("dbReactor" in imports and not reactor):
                        continue
                    seen.update(imports)
                    with self.subTest(guide=guide, line=text.count("\n", 0, block.start()) + 1):
                        source = app / "guideExample.vel"
                        source.write_text(code)
                        result = subprocess.run([compiler, "check", source], cwd=app, text=True, env=compiler_environment(),
                                                capture_output=True, timeout=30)
                        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertTrue(modules <= seen, modules - seen)
                if reactor and guide == "database":
                    self.assertIn("dbReactor", seen)


if __name__ == "__main__":
    unittest.main()
