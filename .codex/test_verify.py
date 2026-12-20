"""Offline hook contract tests. Run separately from scripts/check.sh."""
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


class HookTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        (self.root / ".codex").mkdir()
        (self.root / "scripts").mkdir()
        self.script = self.root / ".codex/verify.py"
        shutil.copyfile(Path(__file__).with_name("verify.py"), self.script)
        self.data = self.root / "data"
        self.data.write_text("old")
        self.calls = self.root / ".git/calls"
        (self.root / "scripts/check.sh").write_text(
            'echo "${1:-check}" >> .git/calls\n'
            'echo "private test output"\n'
            'if [ "$(cat data)" = reject ] && [ "$1" = --verify ]; then exit 2; fi\n'
            'if grep -q "^bad" data; then exit "$(cut -c4 data)"; fi\n'
        )
        for args in (["init", "-q"], ["add", "."],
                     ["-c", "user.name=test", "-c", "user.email=test@example.invalid",
                      "-c", "commit.gpgsign=false", "commit", "-qm", "fixture"]):
            subprocess.run(["git", "-c", "core.hooksPath=/dev/null", *args], cwd=self.root, check=True)
        self.data.write_text("preexisting changes")
        self.event("UserPromptSubmit")

    def event(self, kind="Stop", **extra):
        event = dict(hook_event_name=kind, session_id="fixture", turn_id="A", cwd=str(self.root))
        event.update(extra)
        output = subprocess.check_output([sys.executable, "-ISB", str(self.script)],
                                         input=json.dumps(event), cwd=self.root, text=True)
        self.assertNotIn("private test output", output)
        return json.loads(output)

    def test_dirty_baseline_no_edit(self):
        self.assertEqual(self.event(), {})
        self.assertFalse(self.calls.exists())

    def test_failed_then_corrected(self):
        self.data.write_text("bad1")
        self.assertEqual(self.event()["decision"], "block")
        self.data.write_text("good")
        self.assertIn("passed", self.event(stop_hook_active=True)["systemMessage"])
        self.assertEqual(self.event(), {})
        self.assertEqual(self.calls.read_text().split(), ["check", "check", "--verify"])

    def test_untracked_and_nested(self):
        (self.root / "new.py").write_text("new")
        self.assertIn("passed", self.event(cwd=str(self.root / "scripts"))["systemMessage"])

    def test_acceptance_failure(self):
        self.data.write_text("reject")
        self.assertIn("--verify exited 2", self.event()["reason"])

    def test_no_progress_and_repeat(self):
        self.data.write_text("bad1")
        self.assertEqual(self.event()["decision"], "block")
        self.assertNotIn("decision", self.event(stop_hook_active=True))
        self.data.write_text("bad1-again")
        self.assertNotIn("decision", self.event(stop_hook_active=True))
        self.assertEqual(self.calls.read_text().split(), ["check", "check"])

    def test_budget(self):
        for n in (1, 2, 3):
            self.data.write_text("bad" + str(n))
            self.assertEqual(self.event(stop_hook_active=n > 1).get("decision"),
                             "block" if n < 3 else None)

    def test_turn_and_session_isolation(self):
        self.data.write_text("bad1")
        for extra in (dict(turn_id="B"), dict(session_id="second")):
            self.assertIn("unavailable", self.event(**extra)["systemMessage"])
        self.assertFalse(self.calls.exists())
        self.assertEqual(self.event()["decision"], "block")


if __name__ == "__main__":
    unittest.main()
