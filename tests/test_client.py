import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

import client
from tests.support import REPO


class ClientTests(unittest.TestCase):
    def test_local_runner_receipt_and_failed_atomic_write(self):
        with tempfile.TemporaryDirectory(dir=REPO) as tmp:
            plan = dict(id="study", attempt="first", cwd=tmp, mode="foreground", argv=[sys.executable,"-c","pass"])
            scope = {}
            with patch.object(Path,"home",return_value=Path(tmp)), patch.object(sys,"stdin",io.StringIO(json.dumps(plan))), \
                    patch("signal.signal"), self.assertRaises(SystemExit) as result:
                exec(client.RUNNER,scope)
            scope["lock"].close()
            self.assertEqual(result.exception.code,0)
            state = Path(tmp)/".local/state/research-ledger"
            report = state/"reports/study.json"
            self.assertEqual(json.loads(report.read_text())["status"],"computed")
            self.assertEqual(json.loads((state/"attempts/study/first.json").read_text())["exit_code"],0)
            saved = report.read_bytes()
            with self.assertRaises(ValueError):
                scope["atomic_write_json"](report,{"invalid":float("nan")})
            self.assertEqual(report.read_bytes(),saved)
            self.assertEqual(list(report.parent.glob(".ledger-*")),[])

    def test_cli_close_archive_and_supersede_dispatch(self):
        from contextlib import closing
        import ledger
        from tests.support import LocalLedger

        helper = LocalLedger()
        helper.setUp()
        self.addCleanup(helper.doCleanups)
        helper.register("parent-old")
        helper.register("parent-new")
        helper.register("child-stale", campaign_id="parent-old", task_id="t1", task_title="Stale step")
        helper.register("parent-arch")

        def fake_central(*args, input=None):
            self.assertEqual(args, ("dispose",))
            with closing(ledger.database()) as conn, conn:
                return ledger.encode(ledger.dispose_cli(conn, json.loads(input)))

        with patch.object(client, "central", side_effect=fake_central):
            for argv in (
                ["client.py", "supersede", "parent-old", "parent-new"],
                ["client.py", "archive", "parent-arch", "--reason", "done"],
                ["client.py", "close", "parent-new", "--reason", "finished"],
            ):
                out = io.StringIO()
                with patch.object(sys, "argv", argv), patch.object(sys, "stdout", out):
                    client.main()
                reply = json.loads(out.getvalue())
                self.assertGreaterEqual(reply["revision"], 1)

        rep = {b["id"]: b for b in helper.report()["batches"]}
        self.assertTrue(rep["parent-old"]["disposition"]["resolved"])
        self.assertEqual(rep["parent-old"]["disposition"]["successor"], "parent-new")
        self.assertTrue(rep["child-stale"]["disposition"]["resolved"])
        self.assertEqual(rep["parent-arch"]["disposition"]["visibility"], "archived")
        self.assertTrue(rep["parent-new"]["disposition"]["resolved"])
