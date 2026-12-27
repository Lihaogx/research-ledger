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
                create table sources(host text primary key,checked text not null,error text,discoveries text not null);
                insert into sources values ('59','2020-01-01',null,'[]');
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
        self.assertEqual(self.report()["sources"][0]["unregistered"], [])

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

    def test_default_prune_keeps_terminal_heartbeat_and_rejects_late_retry(self):
        self.register()
        with closing(ledger.database()) as conn, conn:
            conn.execute("begin immediate")
            for i in range(205):
                at = (datetime(2020, 1, 1, tzinfo=timezone.utc) + timedelta(minutes=i)).isoformat()
                with patch.object(ledger, "now", return_value=at):
                    ledger.observe(conn, "study", "59", dict(status="running", observed_at=at, done=i))
        self.observe(status="computed", observed_at="2020-01-02T00:00:00Z", attempt="retry")
        self.observe(status="computed", observed_at="2020-01-02T00:01:00Z", attempt="retry")
        before = self.query("select * from observations")
        result = self.cli("ledger.py", "prune-history")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["removed"], 5)
        self.observe(status="running", observed_at="2020-01-01T23:59:59Z", attempt="first")
        self.assertEqual(self.query("select * from observations"), before)
        part = self.report("study")["batches"][0]["parts"][0]
        self.assertEqual((part["status"], part["observed_at"]), ("computed", "2020-01-02T00:01:00Z"))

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

    def test_unregistered_reports_are_bounded_and_replaced_per_host(self):
        self.register()
        sample = {"observed_at": ledger.now(), "status": "running"}
        leftovers = {f"old-{i}": sample for i in range(55)}
        packet = dict(errors={}, discoveries=[], observations=leftovers)
        with redirect_stdout(io.StringIO()):
            ingest.ingest("58", dict(packet, observations={"other": sample}))
            ingest.ingest("59", dict(packet, observations={**leftovers, "study": sample}))
        host = self.report()["sources"][1]
        self.assertEqual((host["freshness"], host["error"]), ("live", None))
        self.assertEqual(set(host["unregistered"]), set(list(leftovers)[:50]))
        self.assertFalse(self.report("study")["batches"][0]["parts"][0]["collection_issue"])
        with redirect_stdout(io.StringIO()):
            ingest.ingest("59", dict(packet, errors={"probe":"timeout"}, observations={"old-9":sample, "study":{}}))
        other, host = self.report()["sources"]
        self.assertEqual(other["unregistered"], ["other"])
        self.assertEqual(host["unregistered"], ["old-9"])
        self.assertEqual(host["freshness"], "error")
        self.assertIn("study:", host["error"])
        self.assertIn("probe: timeout", host["error"])
        self.assertNotIn("old-9", host["error"])
        with redirect_stdout(io.StringIO()):
            ingest.ingest("59", dict(packet, observations={}))
        self.assertEqual(self.report()["sources"][1]["unregistered"], [])

    def test_manual_collection_health_depends_on_host(self):
        for batch, status in (("manual","paused"), ("blocked","blocked"), ("done","delivered"), ("historic","running")):
            self.register(batch, archived=batch == "historic")
            self.observe(batch, status=status)
        with closing(ledger.database()) as conn, conn:
            conn.execute("update observations set seen='2020-01-01'")
        def issues():
            return {b["id"] for b in self.report()["batches"] if b["parts"][0]["collection_issue"]}
        self.assertEqual(issues(), {"manual","blocked"})
        with closing(ledger.database()) as conn, conn:
            conn.execute("insert into sources values ('59',?,null,'[]')", (ledger.now(),))
        self.assertEqual(issues(), set())
        for minutes, error in ((5,None), (0,"probe failed")):
            with closing(ledger.database()) as conn, conn:
                checked = datetime.now(timezone.utc) - timedelta(minutes=minutes)
                conn.execute("update sources set checked=?, error=?", (checked.isoformat(), error))
            self.assertEqual(issues(), {"manual","blocked"})

    def test_heartbeat_thresholds_sort_and_recovery(self):
        now = datetime.now(timezone.utc)
        for batch, status, minutes, override, expected in (
                ("recent", "running", 119, None, "live"), ("boundary", "submitted", 120, None, "stalled"),
                ("lower-bound", "running", 14, 1, "live"), ("upper-bound", "running", 10080, 99999, "stalled"),
                ("custom", "running", 16, 15, "stalled"), ("queued", "waiting", 200, None, "waiting")):
            self.register(batch, **({"stale_after_minutes":override} if override else {}))
            self.observe(batch, status=status, observed_at=(now - timedelta(minutes=minutes)).isoformat())
            item = self.report(batch)["batches"][0]
            self.assertEqual(item["liveness"], expected)
            part = item["parts"][0]
            self.assertEqual(part["heartbeat_age_minutes"], minutes)
            self.assertEqual(part["stale_running"], expected == "stalled")
            reasons = {r["code"]:r for r in item["attention"]["reasons"]}
            self.assertEqual("stalled" in reasons, expected == "stalled")
            if expected == "stalled":
                self.assertEqual(reasons["stalled"], dict(code="stalled", level=2, label="疑似已停（长时间无心跳）", hosts=["59"]))
        ranks = [{"live":0,"waiting":1,"stalled":2}[b["liveness"]] for b in self.report()["batches"]]
        self.assertEqual(ranks, sorted(ranks))
        self.observe("boundary", status="submitted")
        item = self.report("boundary")["batches"][0]
        self.assertEqual(item["liveness"], "live")
        self.assertNotIn("stalled", item["attention"]["signature"])

    def test_terminal_campaigns_need_live_children_for_active_count(self):
        for status in ("computed", "verified", "delivered"):
            self.register(status, research={"tasks":[{"id":"task","title":"follow-up","issue":"check results"}]})
            self.observe(status, status=status)
        self.register("child", campaign_id="delivered", task_id="task", task_title="follow-up")
        self.observe("child", status="submitted", observed_at="2020-01-01")
        (self.root / "research_catalog.json").write_text(json.dumps({"batches":{"delivered":{"primary_attempt":"child"}}}))
        report = self.report("delivered")
        parent = report["batches"][0]
        self.assertEqual(parent["summary"]["status"], "delivered")
        self.assertEqual((parent["live_execution"], parent["stale_execution"], parent["active_execution"]), (0,1,1))
        self.assertEqual((report["counts"]["active"], report["counts"]["complete"], report["counts"]["attention"]), (0,3,3))
        self.observe("child")
        report = self.report("delivered")
        self.assertEqual(report["batches"][0]["liveness"], "live")
        self.assertEqual(report["counts"]["active"], 1)
        with closing(ledger.database()) as conn, conn:
            record = dict(ledger.portfolio.EMPTY, resolved=True)
            conn.execute("insert into dispositions values ('delivered','task',1,?,?)", (json.dumps(record), ledger.now()))
        report = self.report("delivered")
        self.assertEqual((report["counts"]["active"],report["batches"][0]["liveness"]), (0,"ended"))

    def test_multihost_progress_and_latest_heartbeat_on_primary(self):
        self.register("parent")
        self.register("study", hosts=["247", "248"], campaign_id="parent", task_id="gpu", task_title="GPU")
        (self.root / "research_catalog.json").write_text(json.dumps({"batches":{"parent":{"primary_attempt":"study"}}}))
        with closing(ledger.database()) as conn, conn:
            for host, done, total, at in (("247",7791,10027,"2020-01-01"), ("248",5450,7171,ledger.now())):
                ledger.observe(conn, "study", host, dict(status="running", done=done, total=total, failed=0,
                               running=1, observed_at=at, progress_summary=f"{done}/{total}"))
        for item in self.report()["batches"]:
            self.assertEqual(item["research"]["progress"], "247 + 248 合计 13,241 / 17,198 · 运行中 2 · 失败 0")
            self.assertEqual([p["progress_summary"] for p in item["parts"]], ["7791/10027","5450/7171"])
            self.assertEqual([p["stale_running"] for p in item["parts"]], [True,False])
            self.assertEqual(item["liveness"], "live")

    def test_duplicate_primary_prefers_live_then_progress_then_recency(self):
        for batch in ("empty", "new", "progress", "live"):
            self.register(batch, title="same")
        self.register("other", title="same", project="other")
        self.register("attempt", title="same", campaign_id="empty", task_id="trial", task_title="trial")
        self.register("historic", title="same", archived=True)
        self.observe("new", status="waiting", done=1)
        self.observe("progress", status="waiting", done=2)
        self.observe("live", done=0)
        def duplicates():
            return {b["id"]:b["duplicate_of"]["id"] for b in self.report()["batches"] if "duplicate_of" in b}
        self.assertEqual(duplicates(), {"empty":"live","new":"live","progress":"live"})
        with closing(ledger.database()) as conn, conn:
            record = dict(ledger.portfolio.EMPTY, visibility="archived")
            conn.execute("insert into dispositions values ('live','',1,?,?)", (json.dumps(record), ledger.now()))
        self.assertEqual(duplicates(), {"empty":"progress","new":"progress"})
        self.observe("new", status="waiting", done=2)
        with closing(ledger.database()) as conn, conn:
            conn.execute("update observations set change_at='2020-01-01' where batch='progress'")
        self.assertEqual(duplicates()["progress"], "new")
        with closing(ledger.database()) as conn, conn:
            conn.execute("update observations set change_at='2020-01-01' where batch='new'")
            conn.execute("update batches set created='2019-01-01' where id='new'")
        self.assertEqual(duplicates()["new"], "progress")
