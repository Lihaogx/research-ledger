from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, redirect_stdout
from datetime import datetime, timedelta, timezone
import io
import json
import os
import sqlite3
from unittest.mock import patch

import ingest
import ledger
from tests.support import LocalLedger


class LedgerTests(LocalLedger):
    def test_initialize_once_concurrently_and_private_files(self):
        def read(_):
            with closing(ledger.database()) as conn:
                return conn.execute("pragma synchronous").fetchone()[0]
        with patch.object(ledger, "initialize", wraps=ledger.initialize) as init, ThreadPoolExecutor(8) as pool:
            self.assertEqual(list(pool.map(read, range(16))), [1] * 16)
            self.assertEqual(init.call_count, 1)
        with closing(ledger.database()) as conn:
            self.assertEqual(conn.execute("pragma journal_mode").fetchone()[0], "wal")
            conn.execute("insert into sources values ('59','','','[]')")
            for suffix in ("", "-wal", "-shm"):
                self.assertEqual(os.stat(str(self.db) + suffix).st_mode & 0o077, 0)
        # A different database in the same process requires its own schema.
        with patch.object(ledger, "DB", self.root / "other.sqlite3"):
            self.assertEqual(self.query("select * from batches"), [])

    def test_existing_schema_data_and_indexed_velocity_baselines(self):
        manifest = dict(id="study", title="old", project="p", purpose="test", task_plan="plan", hosts=["59"])
        current = datetime.now(timezone.utc)
        with closing(sqlite3.connect(self.db)) as old, old:
            old.executescript("""
                create table batches(id text primary key,manifest text not null,created text not null);
                create table history(seq integer primary key,batch text not null,source text not null,
                                     at text not null,summary text not null);
            """)
            old.execute("insert into batches values(?,?,?)", ("study",json.dumps(manifest),current.isoformat()))
            for hours, done in ((26,1),(2,4)):
                at = (current-timedelta(hours=hours)).isoformat()
                summary = json.dumps(dict(stage="train",status="running",done=done,total=10))
                old.execute("insert into history(batch,source,at,summary) values(?,?,?,?)", ("study","59",at,summary))
        self.db.chmod(0o644)
        self.observe(done=7,total=10)
        self.assertEqual(self.db.stat().st_mode & 0o777,0o600)
        batch = self.report("study")["batches"][0]
        self.assertEqual(batch["title"], "old")
        self.assertEqual(batch["velocity"], {"hour":{"kind":"delta","value":3},"day":{"kind":"delta","value":6}})
        self.assertEqual([e["done"] for e in batch["history"]], [7,4,1])

    def test_register_idempotent_validation_and_cli(self):
        self.assertEqual(self.register(), self.register())
        with self.assertRaises(ValueError):
            self.register(title="changed")
        for hosts in ([], [["59"]], ["59", "59"]):
            with self.assertRaises(ValueError):
                self.register(hosts=hosts)
        run = self.cli("ledger.py", "observe", "study", "59", payload={"status":"running", "observed_at":"2025-01-01T00:00:00Z"})
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(json.loads(self.cli("ledger.py", "report", "study").stdout)["batches"][0]["summary"]["status"], "running")

    def test_observe_timezones_and_validation(self):
        self.register()
        self.observe(observed_at="2026-11-30T09:00:00+08:00", done=2)
        self.observe(observed_at="2026-11-30T01:01:00Z", done=3)
        self.observe(observed_at="2026-11-30T09:00:59+08:00", done=1)
        self.assertEqual(self.report()["batches"][0]["summary"]["done"], 3)
        self.observe(observed_at="legacy-a", done=4)
        self.observe(observed_at="legacy-0", done=5)
        self.assertEqual(self.report()["batches"][0]["summary"]["done"], 4)
        for fields in (dict(observed_at=" "), dict(observed_at=None), dict(status=[]), dict(done=True),
                       dict(done=5, total=4), dict(detail="中"*700000), dict(signals=[3]),
                       dict(stage={}), dict(tasks=[4]), dict(resources=[])):
            with self.subTest(fields=tuple(fields)), self.assertRaises(ValueError):
                self.observe(**fields)
        self.assertEqual(len(self.query("select * from history")), 3)

    def test_history_throttles_detail_and_flushes_pending_change(self):
        self.register()
        for minute, signal, done in [(0,"a",0),(1,"b",0),(4,"c",0),(5,"c",0),(6,"d",1),(7,"e",1)]:
            with patch.object(ledger, "now", return_value=f"2020-01-01T00:{minute:02}:00+00:00"):
                self.observe(done=done, signals=[signal])
        events = self.query("select summary from history order by seq")
        self.assertEqual([json.loads(e["summary"])["signals"][0] for e in events], ["a","c","d"])
        self.assertEqual(self.report()["batches"][0]["parts"][0]["signals"], ["e"])

    def test_prune_keeps_boundaries_recent_and_per_batch_tail(self):
        self.register()
        for i in range(12):
            with patch.object(ledger, "now", return_value=f"2020-01-01T00:{i:02}:00+00:00"):
                self.observe(done=i, stage="a" if i < 5 else "b")
        self.observe(done=12, stage="b")
        result = self.cli("ledger.py", "prune-history", "--keep-days", "30", "--keep-per-batch", "3")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["removed"], 7)
        done = [json.loads(e["summary"])["done"] for e in self.query("select summary from history order by seq")]
        self.assertEqual(done, [0,4,5,10,11,12])
        self.assertNotEqual(self.cli("ledger.py", "prune-history", "--keep-days", "-1").returncode, 0)

    def test_bulk_report_count_independent_of_detail(self):
        for i in range(12):
            self.register(str(i))
            self.observe(str(i), tasks=[{"id":"a"}], done=0, total=2)
        with closing(ledger.database()) as conn:
            statements = []
            conn.set_trace_callback(statements.append)
            data = ledger.report(conn)
            self.assertEqual(sum("select batch,source,sample,seen,change_at" in s for s in statements), 1)
            self.assertEqual(sum("from dispositions" in s for s in statements), 1)
            self.assertLess(len(statements), 15)
            self.assertNotIn("tasks", data["batches"][0]["parts"][0])
            detail = ledger.report(conn,"3")
            self.assertEqual(detail["counts"], data["counts"])
            self.assertEqual(detail["batches"][0]["parts"][0]["tasks"], [{"id":"a"}])

    def test_primary_attempt_activity_and_scientific_units(self):
        self.register("parent", research={"scientific_groups":True, "unit":"custom"}, hosts=["209"])
        for batch in ("primary", "sibling"):
            self.register(batch, campaign_id="parent", task_id=batch, task_title=batch + " task")
            self.observe(batch, status="failed")
        catalog = {"batches":{"parent":{"primary_attempt":"primary"}}}
        catalog_path = self.root / "research_catalog.json"
        catalog_path.write_text(json.dumps(catalog))
        data = self.report()
        items = {i["id"]:i for i in data["batches"]}
        parent = items["parent"]
        reasons = [r["code"] for r in parent["attention"]["reasons"]]
        self.assertIn("failed", reasons)
        self.assertIn("attempt:sibling", reasons)
        self.assertNotIn("attempt:primary", reasons)
        self.assertIsNot(parent["parts"][0], items["primary"]["parts"][0])
        self.assertIsNot(parent["summary"], items["primary"]["summary"])
        self.assertEqual(parent["research"]["unit"], "custom")
        self.assertTrue(any(e["id"] == "parent" and "sibling task" in e["title"] for e in data["activity"]))
        catalog_path.write_text(json.dumps({"batches":{"parent":{"unit":""}}}))
        unit = self.report("parent")["batches"][0]["research"]["unit"]
        self.assertIn("2 组", unit)
        self.assertIn("sibling", unit)

    def test_ingest_rejects_malformed_packets_and_preserves_good_observations(self):
        self.register()
        packet = dict(errors={}, discoveries=[], observations={})
        for resources in ([], {"observed_at":"t","cpu":[]}, {"observed_at":"t","cpu":{"load":[{},1,2]}},
                          {"observed_at":"t","memory":"bad"}, {"observed_at":"t","gpus":{}},
                          {"observed_at":"t","gpus":[{"index":0,"name":"n","processes":["oops"]}]}):
            with self.subTest(resources=resources), self.assertRaises(ValueError):
                ingest.ingest("59", dict(packet, resources=resources))
        for job in (0, {}, {"pid":3,"cwd":"a"*4097,"program":"a"}, {"pid":[],"cwd":"a","program":"a"}):
            with self.assertRaises(ValueError):
                ingest.ingest("59", dict(packet, discoveries=[job]))
        self.assertEqual(self.query("select * from sources"), [])
        with redirect_stdout(io.StringIO()):
            ingest.ingest("59", dict(packet, observations={"bad":[], "study":{"status":"running","observed_at":"t"}}))
        self.assertIn("bad", self.query("select error from sources")[0]["error"])
        self.assertEqual(len(self.query("select * from observations")), 1)
        (self.root / "allowed_hosts.json").write_text('["local"]')
        with self.assertRaises(ValueError):
            ingest.ingest("59", packet)
        with redirect_stdout(io.StringIO()):
            ingest.ingest("local", packet)
