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
