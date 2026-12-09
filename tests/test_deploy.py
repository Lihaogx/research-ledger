import importlib.util
from pathlib import Path
import subprocess
import tempfile
import unittest

from tests.support import REPO


class DeploymentTests(unittest.TestCase):
    def test_release_switch_and_preserved_state(self):
        spec = importlib.util.spec_from_file_location("installer", REPO/"scripts/install-collectors.py")
        installer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(installer)
        with tempfile.TemporaryDirectory(dir=REPO) as tmp:
            root = Path(tmp)
            for name in ("sender-key","known_hosts","publish.sh","probe.py"):
                (root/name).write_text("original")
            for name in ("reports","attempts"):
                (root/name).mkdir()
                (root/name/"example.json").write_text("original")
            sources = {name:(REPO/name).read_text() for name in installer.FILES}
            installer.install(root,sources)
            previous = (root/"probe.py").resolve()
            installer.install(root,sources)
            self.assertEqual((root/"probe.py").resolve(),previous)
            with self.assertRaises(SyntaxError):
                installer.install(root,dict(sources,**{"probe.py":"def"}))
            self.assertEqual((root/"probe.py").resolve(),previous)
            sources["probe.py"] += "\n# next release\n"
            installer.install(root,sources)
            self.assertNotEqual((root/"probe.py").resolve(),previous)
            for name in installer.FILES:
                self.assertEqual((root/name).read_text(),sources[name])
            for name in ("sender-key","known_hosts","publish.sh","reports/example.json","attempts/example.json"):
                self.assertEqual((root/name).read_text(),"original")

    def test_dry_run_and_host_validation(self):
        def plan(*args):
            return subprocess.run(["bash","scripts/deploy.sh","--dry-run","--skip-tests",*args],cwd=REPO,
                                  text=True,capture_output=True)
        result = plan()
        self.assertEqual(result.returncode,0)
        for host in ("209","58","59","60","247","248"):
            self.assertIn(host+":",result.stdout)
        for name in ("ledger.sqlite3","known_hosts","allowed_hosts.json","coverage.json","publish.sh"):
            self.assertNotIn(name,result.stdout)
        result = plan("--collectors-only","--hosts","59")
        self.assertNotIn("209:",result.stdout)
        self.assertNotIn("58:",result.stdout)
        self.assertIn("59:",result.stdout)
        self.assertNotEqual(plan("--hosts","-bad").returncode,0)
