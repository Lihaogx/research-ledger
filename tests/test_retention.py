from contextlib import closing, redirect_stdout
import fcntl
import io
import json
import os
from pathlib import Path
import runpy
import sqlite3
import sys
from unittest.mock import patch

import client
from tests.support import LocalLedger, REPO


class ReceiptTests(LocalLedger):
    def setUp(self):
        super().setUp()
        self.register()
        self.state = self.root / ".local/state/research-ledger"
        self.batch = self.state / "attempts/study"
        self.batch.mkdir(parents=True)
        self.lock = self.batch / "launch.lock"
        self.lock.touch()
        self.archive = self.state / "receipts_archive.sqlite3"
        self.report_path = self.state / "reports/study.json"
        self.report_path.parent.mkdir()
        self.terminal = dict(status="computed", observed_at="2020-01-01T00:10:00Z", attempt="retry")
        self.observe(**self.terminal)
        self.item = self.report()["batches"][0]
        self.write_old(self.report_path, self.terminal)
        for key in ("first", "retry"):
            self.write_old(self.batch / (key + ".json"), dict(id="study", attempt=key, mode="foreground",
                           exit_code=int(key == "first"), ended_at="2020-01-01T00:09:00Z", argv=["验证"]))

    def write_old(self, path, data):
        path.write_bytes((json.dumps(data, ensure_ascii=False) + "\r\n").encode())
        os.utime(path, (1, 1))

    def snapshot(self):
        return {p: p.read_bytes() for p in self.state.rglob("*") if p.is_file()}

    def command(self, *args):
        out = io.StringIO()
        with patch.object(client, "central", return_value=json.dumps(self.report())) as central, \
                patch.object(client, "receipt_root", return_value=self.state), redirect_stdout(out), \
                patch.object(sys, "argv", ["client.py", *args]):
            client.main()
        if args[0] == "archive-receipts":
            central.assert_called_once_with("report")
        else:
            central.assert_not_called()
        return json.loads(out.getvalue())

    def run_attempt(self, attempt):
        plan = dict(id="study", attempt=attempt, cwd=str(self.root), mode="foreground", argv=["offline"])
        scope = {}
        with patch.object(Path, "home", return_value=self.root), patch.object(sys, "stdin", io.StringIO(json.dumps(plan))), \
                patch("signal.signal"), patch("subprocess.Popen") as launch, self.assertRaises(SystemExit) as result:
            launch.return_value.wait.return_value = 0
            try:
                exec(client.RUNNER, scope)
            finally:
                scope["lock"].close()
        return result.exception.code, launch

    def test_archive_preview_apply_lookup_and_duplicate_guard(self):
        before = self.snapshot()
        command = ("archive-receipts", "study", "--host", "59")
        for mode in ([], ["--dry-run"]):
            self.assertEqual(self.command(*command, *mode), dict(applied=False, receipts={"study": 2}))
            self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.command(*command, "--apply"), dict(applied=True, receipts={"study": 2}))
        self.assertEqual(list(self.snapshot()), [self.archive])
        self.assertEqual(self.command(*command, "--apply")["receipts"], {"study": 0})
        with closing(sqlite3.connect(self.archive)) as db:
            rows = db.execute("select attempt, receipt_json, report_json from receipts where batch_id='study'").fetchall()
            self.assertEqual(len(rows), 2)
            for key, data, report in rows:
                self.assertEqual(data.encode(), before[self.batch / (key + ".json")])
                self.assertEqual(report.encode(), before[self.report_path])
                lookup = self.command("archived-receipt", "study", key)
                self.assertEqual(lookup["receipt"], json.loads(data))
                self.assertEqual(lookup["report"], self.terminal)
                code, launch = self.run_attempt(key)
                self.assertIn("already started", code)
                launch.assert_not_called()
        code, launch = self.run_attempt("fresh")
        self.assertEqual(code, 0)
        launch.assert_called_once()
        self.assertEqual(json.loads(self.report_path.read_text())["attempt"], "fresh")
        self.assertEqual(self.report()["batches"][0]["summary"]["status"], "computed")

    def test_lock_age_and_incomplete_attempt_protect_whole_batch(self):
        before = self.snapshot()
        with self.lock.open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.assertEqual(client.archive_receipts(self.state, self.item, "59", apply=True), 0)
            self.assertEqual(before, self.snapshot())
        receipt = self.batch / "first.json"
        receipt.touch()
        self.assertEqual(client.archive_receipts(self.state, self.item, "59", apply=True), 0)
        self.write_old(receipt, {"id": "study", "attempt": "first"})
        self.assertEqual(client.archive_receipts(self.state, self.item, "59", apply=True), 0)
        self.assertFalse(self.archive.exists())
        self.assertTrue(self.report_path.exists())

    def test_active_or_uncollected_even_if_disposed(self):
        closed = dict(self.item, disposition={"resolved": True})
        for status in ("running", "submitted", "waiting", "pending", "unknown", "registered"):
            with self.subTest(status=status):
                other = dict(self.terminal, host="58", status=status)
                item = dict(closed, hosts=["58", "59"], parts=[*closed["parts"], other])
                self.assertEqual(client.archive_receipts(self.state, item, "59", apply=True), 0)
                self.write_old(self.report_path, dict(self.terminal, status=status))
                self.assertEqual(client.archive_receipts(self.state, closed, "59", apply=True), 0)
                self.write_old(self.report_path, self.terminal)
        for item in (dict(closed, active_execution=1), dict(closed, liveness="live"),
                     dict(closed, summary={"status":"computed", "pending":1})):
            self.assertEqual(client.archive_receipts(self.state, item, "59", apply=True), 0)
        self.write_old(self.report_path, dict(self.terminal, observed_at="2020-01-02T00:00:00Z"))
        self.assertEqual(client.archive_receipts(self.state, closed, "59", apply=True), 0)
        live = dict(self.terminal, runner_pid=os.getpid())
        self.write_old(self.report_path, live)
        self.assertEqual(client.archive_receipts(self.state, dict(closed, parts=[dict(live, host="59")]), "59", apply=True), 0)
        self.assertFalse(self.archive.exists())

    def test_committed_conflict_never_overwrites_or_deletes(self):
        client.store_receipts(self.archive, "study", {"first": "{}"}, "{}")
        before = self.snapshot()
        with self.assertRaisesRegex(ValueError, "archive conflict"):
            client.archive_receipts(self.state, self.item, "59", apply=True)
        self.assertEqual(client.archived_receipt(self.state, "study", "first")["receipt"], {})
        with self.assertRaisesRegex(ValueError, "not found"):
            client.archived_receipt(self.state, "study", "retry")
        for path, data in before.items():
            if path != self.archive:
                self.assertEqual(path.read_bytes(), data)

    def test_archive_failure_and_new_heartbeat_preserve_receipts(self):
        before = self.snapshot()
        with patch.object(client, "store_receipts", side_effect=sqlite3.OperationalError("disk full")), \
                self.assertRaises(sqlite3.OperationalError):
            client.archive_receipts(self.state, self.item, "59", apply=True)
        self.assertEqual(self.snapshot(), before)
        with patch.object(client, "store_receipts", side_effect=lambda *args: self.report_path.write_text('{"status":"running"}')), \
                self.assertRaisesRegex(ValueError, "changed"):
            client.archive_receipts(self.state, self.item, "59", apply=True)
        self.assertEqual(json.loads(self.report_path.read_text())["status"], "running")
        self.assertTrue(self.lock.exists())
        self.assertEqual(len(list(self.batch.glob("*.json"))), 2)

    def test_closed_failed_and_superseded_require_terminal_report(self):
        failed = dict(self.terminal, status="failed")
        self.write_old(self.report_path, failed)
        self.observe(**failed)
        item = self.report()["batches"][0]
        self.assertEqual(client.archive_receipts(self.state, item, "59"), 0)
        self.register("successor")
        result = self.cli("ledger.py", "dispose", payload=dict(id="study", scope="", action="resolve",
                          reason="replaced", resolution_type="superseded", successor="successor"))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.command("archive-receipts", "--host", "59", "--apply")["receipts"]["study"], 2)
        self.assertEqual(client.archived_receipt(self.state, "study", "retry")["report"], failed)

    def test_ambiguous_background_submissions_kept(self):
        for path in self.batch.glob("*.json"):
            self.write_old(path, dict(json.loads(path.read_text()), mode="submit", exit_code=0))
        before = self.snapshot()
        self.assertEqual(client.archive_receipts(self.state, self.item, "59", apply=True), 0)
        self.assertEqual(before, self.snapshot())

    def test_unreadable_archive_blocks_launch(self):
        self.archive.write_bytes(b"damaged database")
        plan = dict(id="study", attempt="fresh", cwd=str(self.root), mode="foreground", argv=["offline"])
        scope = {}
        with patch.object(Path, "home", return_value=self.root), patch.object(sys, "stdin", io.StringIO(json.dumps(plan))), \
                patch("subprocess.Popen") as launch, self.assertRaises(sqlite3.DatabaseError):
            try:
                exec(client.RUNNER, scope)
            finally:
                scope["lock"].close()
        launch.assert_not_called()
        self.assertFalse((self.batch / "fresh.json").exists())

    def test_verify_temp_cleanup(self):
        save = runpy.run_path(str(REPO / ".codex/verify.py"))["save"]
        target = self.root / "verify.json"
        save(target, {"original": True})
        before = set(self.root.iterdir())
        with self.assertRaises(TypeError):
            save(target, {"invalid": object()})
        with patch("os.replace", side_effect=OSError("failure")), self.assertRaises(OSError):
            save(target, {})
        self.assertEqual(set(self.root.iterdir()), before)
        self.assertEqual(json.loads(target.read_text()), {"original": True})
