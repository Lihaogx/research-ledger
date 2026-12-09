from contextlib import closing
import json
import os
import shutil
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import ledger

REPO = Path(__file__).resolve().parents[1]


class LocalLedger(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(dir=REPO)
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.db = self.root / "test.sqlite3"
        for name, value in (("DB", self.db), ("ROOT", self.root)):
            change = patch.object(ledger, name, value)
            change.start()
            self.addCleanup(change.stop)

    def register(self, batch="study", **fields):
        manifest = dict(id=batch, project="P", title=batch, purpose="question", task_plan="plan", hosts=["59"])
        manifest.update(fields)
        with closing(ledger.database()) as conn, conn:
            return ledger.register(conn, manifest)

    def observe(self, batch="study", **fields):
        value = dict(status="running", stage="train", observed_at=ledger.now())
        value.update(fields)
        with closing(ledger.database()) as conn, conn:
            conn.execute("begin immediate")
            ledger.observe(conn, batch, "59", value)

    def query(self, sql):
        with closing(ledger.database()) as conn:
            return [dict(row) for row in conn.execute(sql)]

    def cli(self, *args, payload=None):
        # The child must also see fixture configuration, even on a server
        # with an existing catalog or a non-default source allowlist.
        for module in ("ledger.py", "ingest.py", "portfolio.py", "insights.py"):
            shutil.copyfile(REPO / module, self.root / module)
        return subprocess.run([sys.executable, *args], cwd=self.root, capture_output=True, text=True,
                              env=dict(os.environ, RESEARCH_LEDGER_DB=str(self.db)),
                              input=json.dumps(payload) if payload is not None else None, timeout=10)

    def report(self, batch=None):
        with closing(ledger.database()) as conn:
            return ledger.report(conn, batch)
