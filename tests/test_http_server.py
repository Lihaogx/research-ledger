from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import gzip
from http.client import HTTPConnection
import json
import os
import socket
from socketserver import ThreadingUnixStreamServer
import sqlite3
import threading
from unittest.mock import patch

import ledger
from tests.support import LocalLedger, REPO


class LocalHTTP(HTTPConnection):
    def __init__(self, path):
        super().__init__("127.0.0.1", timeout=6)
        self.path = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.path)


class HTTPTests(LocalLedger):
    def setUp(self):
        super().setUp()
        self.register()
        self.observe(status="failed")
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("insert into sources values (?,?,null,'[]')", ("59", ledger.now()))
        (self.root / "index.html").write_bytes((REPO / "index.html").read_bytes())
        cache = ledger.ReportCache()
        change = patch.object(ledger, "CACHE", cache)
        change.start()
        self.addCleanup(change.stop)
        self.addCleanup(lambda: cache.conn and cache.conn.close())

        class Quiet(ledger.Web):
            def log_message(self, *args):
                pass

        self.socket = os.path.relpath(self.root / "s")
        service = ThreadingUnixStreamServer(self.socket, Quiet)
        self.addCleanup(service.server_close)
        thread = threading.Thread(target=service.serve_forever, kwargs={"poll_interval":0.01})
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(service.shutdown)

    def request(self, path, method="GET", payload=None, headers=None):
        conn = LocalHTTP(self.socket)
        try:
            body = json.dumps(payload) if payload is not None and not isinstance(payload, bytes) else payload
            conn.request(method, path, body=body, headers=headers or {})
            response = conn.getresponse()
            return response.status, dict(response.getheaders()), response.read()
        finally:
            conn.close()

    def post(self, route, payload):
        return self.request("/api/" + route, "POST", payload,
                            headers={"Origin":"http://127.0.0.1","Content-Type":"application/json"})

    def assertSecurity(self, headers):
        self.assertIn("frame-ancestors 'none'", headers["Content-Security-Policy"])
        self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
        self.assertEqual(headers["Referrer-Policy"], "no-referrer")

    def assertError(self, response, expected):
        status, headers, body = response
        self.assertEqual(status, expected, body)
        self.assertEqual(set(json.loads(body)), {"error"})
        self.assertSecurity(headers)

    def test_routes_and_errors(self):
        self.assertEqual(os.stat(self.socket).st_mode & 0o077, 0)
        for path, expected in (("/healthz",b"ok\n"),("/",b"data:image/svg+xml"),("/favicon.ico",b"")):
            status, headers, data = self.request(path)
            self.assertEqual(status, 204 if path == "/favicon.ico" else 200)
            self.assertSecurity(headers)
            self.assertIn(expected, data)
        self.assertError(self.request("/unknown"), 404)
        self.assertError(self.request("/healthz",headers={"Host":"external:9000"}),403)
        self.assertError(self.request("/api/report?batch=missing"),404)
        self.assertError(self.request("/api/report?batch=bad%2Fid"),400)
        self.assertError(self.request("/api/report","PUT"),405)
        (self.root / "coverage.json").write_text("{invalid")
        self.assertError(self.request("/api/report"),500)
        self.assertError(self.post("review",dict(id="study",ack="seen")),500)
        self.assertError(self.request("/app.js"),500)
        with patch.object(ledger,"database",side_effect=sqlite3.OperationalError("secret database path")):
            response = self.request("/healthz")
            self.assertError(response,500)
            self.assertNotIn(b"secret",response[2])

    def test_concurrent_cache_compression_external_commits_and_configs(self):
        with patch.object(ledger, "report", wraps=ledger.report) as build:
            with ThreadPoolExecutor(5) as pool:
                replies = list(pool.map(lambda _:self.request("/api/report"), range(5)))
            self.assertEqual(build.call_count,1)
        status, headers, raw = replies[0]
        self.assertEqual(status,200)
        tag = headers["ETag"]
        self.assertTrue(all(r[1]["ETag"] == tag for r in replies))
        self.assertIn("no-cache",headers["Cache-Control"])
        self.assertEqual(headers["Vary"],"Accept-Encoding")
        status, hdr, body = self.request("/api/report",headers={"If-None-Match":tag})
        self.assertEqual((status, hdr["ETag"], body), (304,tag,b""))
        self.assertSecurity(hdr)
        status, hdr, body = self.request("/api/report",headers={"Accept-Encoding":"deflate, gzip"})
        self.assertEqual((status, hdr["Content-Encoding"], gzip.decompress(body)), (200,"gzip",raw))
        self.assertNotIn("Content-Encoding", self.request("/api/report",headers={"Accept-Encoding":"gzip;q=0"})[1])
        for state in ("running","waiting"):
            run = self.cli("ingest.py","59",payload={"observations":{"study":{"status":state,"observed_at":ledger.now()}},
                                                    "errors":{},"discoveries":[]})
            self.assertEqual(run.returncode,0,run.stderr)
            status, hdr, raw = self.request("/api/report",headers={"If-None-Match":tag})
            self.assertEqual(status,200)
            self.assertNotEqual(hdr["ETag"],tag)
            self.assertEqual(json.loads(raw)["batches"][0]["summary"]["status"],state)
            tag = hdr["ETag"]
        for name, contents in (("coverage.json",{"manual":["test"]}),
                               ("research_catalog.json",{"batches":{"study":{"title":"new"}}})):
            (self.root / name).write_text(json.dumps(contents))
            status, hdr, _ = self.request("/api/report",headers={"If-None-Match":tag})
            self.assertEqual(status,200)
            self.assertNotEqual(hdr["ETag"],tag)
            tag = hdr["ETag"]

    def test_post_origin_and_optimistic_concurrency(self):
        for route in ("review", "disposition"):
            for headers in ({}, {"Origin":"http://elsewhere","Content-Type":"application/json"},
                            {"Origin":"http://127.0.0.1","Content-Type":"text/plain"},
                            {"Host":"elsewhere","Origin":"http://elsewhere","Content-Type":"application/json"}):
                self.assertError(self.request("/api/"+route,"POST",{},headers),403)
            self.assertError(self.post(route,b"{invalid"),400)
            self.assertError(self.post(route,{"id":"missing"}),404)
        self.assertError(self.post("unknown",{}),404)
        review = dict(id="study",pinned=True,next_action="",note="reviewed",revision=0)
        disposition = dict(id="study",action="resolve",reason="validated",revision=0)
        for path, payload in (("review",review),("disposition",disposition)):
            with ThreadPoolExecutor(2) as pool:
                replies = list(pool.map(lambda _:self.post(path,payload),range(2)))
            self.assertEqual(sorted(r[0] for r in replies),[200,409])
            self.assertError(next(r for r in replies if r[0]==409),409)
        self.assertEqual(len(self.query("select * from disposition_events")),1)
        self.assertEqual(len(self.query("select * from review_events")),1)

    def test_task_disposition_and_attention_acknowledgement(self):
        self.register("campaign", research={"tasks":[{"id":"task","title":"analysis","issue":"needs review"}]})
        disposition = dict(id="campaign",scope="task",revision=0,action="resolve",reason="verified")
        status, _, body = self.post("disposition",disposition)
        self.assertEqual(status,200,body)
        self.assertTrue(json.loads(body)["disposition"]["resolved"])
        self.assertError(self.post("disposition",disposition),409)
        self.assertError(self.post("disposition",dict(disposition,scope="missing")),404)
        tag = self.request("/api/report")[1]["ETag"]
        ack = dict(id="study",pinned=True,revision=0,ack="seen",note="",next_action="",signature="wrong")
        self.assertError(self.post("review",ack),409)
        self.assertEqual(self.post("review",dict(ack,signature="failed:59"))[0],200)
        status, _, body = self.request("/api/report", headers={"If-None-Match":tag})
        self.assertEqual(status,200)
        items = {b["id"]:b for b in json.loads(body)["batches"]}
        self.assertFalse(items["study"]["attention"]["open"])
        self.assertFalse(items["campaign"]["disposition"]["resolved"])
        self.assertTrue(items["campaign"]["research"]["tasks"][0]["disposition"]["resolved"])

    def test_archive_and_resolve_cascade_skip_live_and_closed_children(self):
        for action in ("archive", "resolve"):
            with self.subTest(action=action):
                self.register(action)
                for kind in ("stale", "live", "closed", "trash", "archived", "waiting"):
                    child = action + "-" + kind
                    self.register(child, campaign_id=action, task_id="task", task_title="trial")
                    if kind in ("closed", "trash", "archived"):
                        prior = {"closed":"resolve","trash":"trash","archived":"archive"}[kind]
                        self.assertEqual(self.post("disposition", dict(id=child, revision=0, action=prior, reason="earlier"))[0], 200)
                    elif kind != "waiting":
                        self.observe(child, observed_at=ledger.now() if kind == "live" else "2020-01-01")
                payload = dict(id=action, revision=0, action=action, reason="cleanup", cascade_children=True)
                if action == "resolve":
                    payload.update(successor="study", resolution_type="superseded")
                self.assertError(self.post("disposition", dict(payload, revision=1)), 409)
                self.assertEqual(self.post("disposition", payload)[0], 200)
                self.assertError(self.post("disposition", payload), 409)
                affected = self.query("select batch,revision from disposition_events where reason='cleanup'")
                self.assertEqual({r["batch"] for r in affected if r["batch"].startswith(action)},
                                 {action, action+"-stale", action+"-waiting"})
                child = self.report(action+"-stale")["batches"][0]["disposition"]
                if action == "resolve":
                    self.assertEqual((child["resolved"], child["successor"], child["resolution_type"]), (True,"study","superseded"))
                else:
                    self.assertEqual(child["visibility"], "archived")
                self.assertEqual(self.report(action+"-live")["batches"][0]["liveness"], "live")

    def test_cascade_validation_atomic_rollback_and_opt_in(self):
        self.register("child", campaign_id="study", task_id="task", task_title="trial")
        payload = dict(id="study", revision=0, action="archive", cascade_children=True)
        for invalid in (dict(scope="task"), dict(cascade_children="yes"), dict(action="trash")):
            self.assertError(self.post("disposition", dict(payload, **invalid)), 400)
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("""create trigger reject_child before insert on disposition_events
                            when new.batch='child' begin select raise(abort, 'test failure'); end""")
        self.assertError(self.post("disposition", payload), 500)
        self.assertEqual(self.query("select * from disposition_events"), [])
        self.assertEqual(self.query("select * from dispositions"), [])
        self.assertEqual(self.post("disposition", dict(payload, cascade_children=False))[0], 200)
        self.assertEqual(self.query("select batch from dispositions"), [{"batch":"study"}])

    def test_fresh_child_heartbeat_racing_with_cascade(self):
        self.register("child", campaign_id="study", task_id="task", task_title="trial")
        self.observe("child", observed_at="2020-01-01")
        original = ledger.report
        def report_then_heartbeat(*args):
            result = original(*args)
            self.observe("child")
            return result
        payload = dict(id="study", revision=0, action="archive", cascade_children=True)
        with patch.object(ledger, "report", side_effect=report_then_heartbeat):
            self.assertError(self.post("disposition", payload), 409)
        self.assertEqual(self.query("select * from disposition_events"), [])
        self.assertEqual(self.post("disposition", payload)[0], 200)
        self.assertEqual(self.query("select batch from dispositions"), [{"batch":"study"}])

    def test_report_computation_does_not_hold_writer_lock(self):
        original = ledger.report
        entered, release = threading.Event(), threading.Event()

        def slow(*args):
            result = original(*args)
            entered.set()
            if not release.wait(5):
                raise RuntimeError("timed out waiting for writer")
            return result

        with ThreadPoolExecutor(1) as pool, patch.object(ledger, "report",side_effect=slow):
            future = pool.submit(self.post, "review", dict(id="study", revision=0, ack="seen",
                signature="failed:59", pinned=False, next_action="", note=""))
            try:
                self.assertTrue(entered.wait(3))
                with closing(sqlite3.connect(self.db,timeout=0.3)) as writer, writer:
                    writer.execute("begin immediate")
                    writer.execute("update batches set created=? where id='study'", ("2020-01-01",))
            finally:
                release.set()
            self.assertError(future.result(),409)
        with patch.object(ledger, "report",side_effect=AssertionError("unexpected full report")):
            self.assertEqual(self.post("disposition",dict(id="study",revision=0,action="archive"))[0],200)
            self.assertEqual(self.post("review",dict(id="study",revision=0,pinned=True,next_action="",note=""))[0],200)
