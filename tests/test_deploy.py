import fcntl
import importlib.util
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from tests.support import REPO


class DeploymentTests(unittest.TestCase):
    def test_release_retention_protects_locked_current_and_unknown_entries(self):
        spec = importlib.util.spec_from_file_location("installer", REPO/"scripts/install-collectors.py")
        installer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(installer)
        with tempfile.TemporaryDirectory(dir=REPO) as tmp:
            root = Path(tmp)
            def install(i, **kwargs):
                installer.install(root, {name: f"# version {i}" for name in installer.FILES}, **kwargs)
                path = (root / ".collector-current").resolve()
                os.utime(path, (i, i))
                return path
            first = install(1)
            releases = first.parent
            unknown = releases / ("a" * 64)
            unknown.mkdir()
            (unknown / "important").touch()
            alias = releases / ("b" * 64)
            alias.symlink_to(unknown)
            fd = os.open(first, os.O_RDONLY | os.O_DIRECTORY)
            try:
                fcntl.flock(fd, fcntl.LOCK_SH)
                second, third, fourth, fifth = [install(i) for i in range(2, 6)]
                self.assertFalse(second.exists())
                self.assertTrue(all(p.exists() for p in (first, third, fourth, fifth)))
                self.assertEqual(install(3, keep_releases=1), third)
                self.assertTrue(first.exists())
                self.assertFalse(fourth.exists() or fifth.exists())
            finally:
                os.close(fd)
            install(3, keep_releases=1)
            self.assertFalse(first.exists())
            self.assertTrue(alias.is_symlink() and (unknown / "important").exists())
            with self.assertRaises(ValueError):
                install(6, keep_releases=0)
            self.assertEqual((root / ".collector-current").resolve(), third)

    def test_failed_local_copy_cleans_staging(self):
        # Exercise only the local copy block, with the destination in a fixture.
        block = (REPO / "scripts/deploy.sh").read_text().split("if [[ $mode == all ||", 1)[1]
        block = block.split("then\n", 1)[1].split("\nfi\n", 1)[0]
        with tempfile.TemporaryDirectory(dir=REPO) as tmp:
            target = Path(tmp) / "skill.py"
            target.write_text("original")
            script = 'set -eu\ndry=0\nskills=("$1")\ninstall() { return 17; }\n' + block
            result = subprocess.run(["bash", "-c", script, "fixture", str(target)], cwd=REPO, capture_output=True)
            self.assertEqual(result.returncode, 17)
            self.assertEqual(list(Path(tmp).iterdir()), [target])
            self.assertEqual(target.read_text(), "original")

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
