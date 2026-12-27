#!/usr/bin/env python3
import argparse
from collections import defaultdict
from contextlib import closing
from datetime import datetime, timedelta, timezone
import gzip
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import threading
import time
from urllib.parse import parse_qs, urlsplit
from http.server import BaseHTTPRequestHandler
from socketserver import ThreadingUnixStreamServer

import insights
import portfolio

ROOT = Path(__file__).resolve().parent
DB = Path(os.environ.get("RESEARCH_LEDGER_DB", ROOT / "ledger.sqlite3"))
ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,95}\Z")
STATES = {"paused", "registered", "submitted", "running", "waiting", "blocked", "failed",
          "computed", "verified", "delivered", "unknown"}
STALE_RUNNING_MINUTES = 120


class UnregisteredBatch(ValueError):
    pass


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def require_id(value):
    if not isinstance(value, str) or not ID.fullmatch(value):
        raise ValueError("invalid batch or source ID")
    return value


# File creation permissions are process-wide. Set them before starting any threads.
os.umask(0o077)
_schema_lock = threading.Lock()
_initialized = set()


def database(*, shared=False):
    path = DB.resolve()
    with _schema_lock:
        first = path not in _initialized
        if first:
            # SQLite can copy the main file's mode to a new WAL. Also protect
            # sidecars left behind by an older service before opening the DB.
            for filename in (path, Path(str(path) + "-wal"), Path(str(path) + "-shm")):
                try:
                    if filename.stat().st_mode & 0o077:
                        filename.chmod(0o600)
                except FileNotFoundError:
                    pass
        conn = sqlite3.connect(path, timeout=15, check_same_thread=not shared)
        try:
            conn.row_factory = sqlite3.Row
            # synchronous is connection-local, unlike journal_mode.
            conn.execute("pragma synchronous = normal")
            if first:
                initialize(conn)
                _initialized.add(path)
            return conn
        except BaseException:
            conn.close()
            raise


def initialize(conn):
    conn.execute("pragma journal_mode = wal")
    conn.executescript("""
        create table if not exists batches (
            id text primary key, manifest text not null, created text not null
        );
        create table if not exists observations (
            batch text not null, source text not null, sample text not null,
            seen text not null, change_at text not null, primary key(batch, source)
        );
        create table if not exists history (
            seq integer primary key, batch text not null, source text not null,
            at text not null, summary text not null
        );
        create index if not exists history_batch on history(batch, seq desc);
        create table if not exists host_resources (host text primary key, snapshot text not null);
        create table if not exists sources (
            host text primary key, checked text not null, error text, discoveries text not null
        );
        create table if not exists unregistered_reports (
            host text not null, batch text not null, seen text not null, primary key(host, batch)
        );
    """)
    insights.initialize(conn)
    portfolio.initialize(conn)


def register(conn, manifest):
    if not isinstance(manifest, dict):
        raise ValueError("manifest must be an object")
    batch = require_id(manifest.get("id"))
    for key in ("project", "title", "purpose"):
        if not isinstance(manifest.get(key), str) or not manifest[key].strip():
            raise ValueError("missing or invalid " + key)
    hosts = manifest.get("hosts")
    if not isinstance(hosts, list) or not hosts or not all(isinstance(h, str) for h in hosts) or len(hosts) != len(set(hosts)):
        raise ValueError("hosts must be a non-empty list of unique SSH aliases")
    for host in hosts:
        require_id(host)
    if not isinstance(manifest.get("task_plan"), str) or not manifest["task_plan"].strip():
        raise ValueError("task_plan must describe the planned work or point to its manifest")
    now_at = now()
    conn.execute("begin immediate")
    existing = conn.execute("select manifest, created from batches where id=?", (batch,)).fetchone()
    if existing:
        old = json.loads(existing["manifest"])
        if old != manifest:
            raise ValueError(f"batch {batch} already has a different manifest")
        return {"id": batch, "registered_at": existing["created"]}
    portfolio.bind(conn, manifest, batch)
    conn.execute("insert into batches values (?,?,?)", (batch, encode(manifest), now_at))
    return {"id": batch, "registered_at": now_at}


STRUCTURAL = ("status", "stage", "done", "total", "failed", "running", "waiting",
              "progress_summary", "next_step")


def summarize(value, fields=STRUCTURAL + ("detail", "signals", "summary")):
    return {key: value[key] for key in fields if key in value}


def validate_sample(value):
    if not isinstance(value, dict):
        raise ValueError("sample must be an object")
    if not isinstance(value.get("observed_at"), str) or not value["observed_at"].strip():
        raise ValueError("observed_at must be a non-empty string")
    if not isinstance(value.get("status"), str) or value["status"] not in STATES:
        raise ValueError("invalid execution state")
    for field in ("stage", "detail", "summary", "progress_summary", "next_step"):
        if field in value and not isinstance(value[field], str):
            raise ValueError("invalid " + field)
    signals = value.get("signals", [])
    if not isinstance(signals, list) or not all(isinstance(s, str) for s in signals):
        raise ValueError("invalid signals")
    tasks = value.get("tasks", [])
    if not isinstance(tasks, list) or not all(isinstance(t, dict) and
            all(isinstance(t[k], str) for k in ("id", "label", "status") if k in t) for t in tasks):
        raise ValueError("invalid tasks")
    resources = value.get("resources", {})
    if not isinstance(resources, dict) or not all(isinstance(v, str) for v in resources.values()):
        raise ValueError("invalid resources")
    for key in ("done", "total", "failed", "running", "waiting"):
        number = value.get(key)
        if number is not None and (type(number) is not int or number < 0):
            raise ValueError("invalid count " + key)
    if value.get("done") is not None and value.get("total") is not None and value["done"] > value["total"]:
        raise ValueError("done exceeds total")
    serialized = encode(value)
    if len(serialized.encode()) > 2_000_000:
        raise ValueError("sample exceeds size limit")
    return serialized


def older(left, right):
    first, second = insights.instant(left), insights.instant(right)
    if first is not None and second is not None:
        return first < second
    return isinstance(right, str) and left < right


def observe(conn, batch, source, value):
    require_id(batch)
    require_id(source)
    record = conn.execute("select manifest from batches where id=?", (batch,)).fetchone()
    if not record:
        validate_sample(value)
        raise UnregisteredBatch(f"unregistered batch {batch}")
    if source not in json.loads(record["manifest"])["hosts"]:
        raise ValueError(f"{source} is not registered for {batch}")
    serialized = validate_sample(value)
    old = conn.execute("select sample, change_at from observations where batch=? and source=?",
                       (batch, source)).fetchone()
    timestamp = now()
    previous = json.loads(old["sample"]) if old else {}
    if old and older(value["observed_at"], previous.get("observed_at")):
        return
    structural = not old or summarize(previous, STRUCTURAL) != summarize(value, STRUCTURAL)
    summary = summarize(value)
    changed = structural or summary != summarize(previous)
    change_at = timestamp if changed else old["change_at"]
    conn.execute("insert into observations values (?,?,?,?,?) on conflict(batch,source) do update "
                 "set sample=excluded.sample, seen=excluded.seen, change_at=excluded.change_at",
                 (batch, source, serialized, timestamp, change_at))
    record_change = structural
    if not structural:
        last = conn.execute("select at,summary from history where batch=? and source=? "
                            "order by at desc,seq desc limit 1", (batch, source)).fetchone()
        record_change = (not last or (summary != json.loads(last["summary"]) and
                         datetime.fromisoformat(timestamp) - datetime.fromisoformat(last["at"]) >= timedelta(minutes=5)))
    if record_change:
        conn.execute("insert into history(batch,source,at,summary) values (?,?,?,?)",
                     (batch, source, timestamp, encode(summary)))


def prune_history(conn, keep_days, keep_per_batch):
    if keep_days < 1 or keep_per_batch < 1:
        raise ValueError("retention limits must be positive")
    cutoff = (datetime.now(timezone.utc) - timedelta(days=keep_days)).isoformat(timespec="seconds")
    conn.execute("begin immediate")
    # Keep each source's first/last record and both sides of stage, status,
    # scope and failure transitions. Recent records are protected independently.
    previous = {}
    milestones = set()
    for event in conn.execute("select seq,batch,source,summary from history order by seq"):
        key = event["batch"], event["source"]
        value = json.loads(event["summary"])
        state = tuple(value.get(k) for k in ("stage", "status", "total", "failed"))
        prior = previous.get(key)
        if not prior or state != prior[0]:
            milestones.add(event["seq"])
            if prior:
                milestones.add(prior[1])
        previous[key] = state, event["seq"]
    milestones.update(seq for _, seq in previous.values())
    counts = defaultdict(int)
    remove = []
    for row in conn.execute("select seq,batch,at from history order by seq desc"):
        counts[row["batch"]] += 1
        if counts[row["batch"]] > keep_per_batch and row["at"] < cutoff and row["seq"] not in milestones:
            remove.append((row["seq"],))
    conn.executemany("delete from history where seq=?", remove)
    return len(remove)


def aggregate(parts, manifest):
    by_host = {item["host"]: item for item in parts}
    states = [by_host.get(host, {}).get("status", "registered") for host in manifest["hosts"]]
    if not parts:
        return {"status": "registered", "stage": "已登记"}
    priority = ("failed", "blocked", "unknown", "running", "submitted", "waiting", "registered", "paused",
                "computed", "verified", "delivered")
    status = next(value for value in priority if value in states)
    stages = list(dict.fromkeys(item.get("stage") for item in parts if item.get("stage")))
    result = {"status": status, "stage": " / ".join(stages)}
    for key in ("done", "total", "failed", "running", "waiting"):
        values = [item.get(key) for item in parts]
        if len(values) == len(states) and all(type(value) is int for value in values):
            result[key] = sum(values)
    if manifest.get("archived_totals"):
        result.update(manifest["archived_totals"])
    return result


def report(conn, batch_id=None):
    if batch_id is not None:
        require_id(batch_id)
    checked_at = datetime.now(timezone.utc)
    catalog = portfolio.read_catalog(ROOT)
    primary = catalog.get("batches",{}).get(batch_id,{}).get("primary_attempt")
    detailed = {batch_id, primary}
    sources = {}
    for row in conn.execute("select * from sources order by host"):
        source_age = insights.age(checked_at, row["checked"])
        freshness = "error" if row["error"] else "stale" if source_age is None or source_age >= 5 else "live"
        sources[row["host"]] = {"host": row["host"], "checked": row["checked"], "error": row["error"],
                                "age_minutes": source_age, "freshness": freshness,
                                "discoveries": json.loads(row["discoveries"]), "unregistered": []}
    for row in conn.execute("select host,batch from unregistered_reports order by host,batch"):
        if row["host"] in sources:
            sources[row["host"]]["unregistered"].append(row["batch"])
    for resource in conn.execute("select host,snapshot from host_resources"):
        if resource["host"] in sources:
            sources[resource["host"]]["resources"] = json.loads(resource["snapshot"])
    observations = defaultdict(list)
    for obs in conn.execute("select batch,source,sample,seen,change_at from observations order by batch,source"):
        observations[obs["batch"]].append(obs)
    batches = []
    for row in conn.execute("select * from batches order by created desc, id"):
        manifest = json.loads(row["manifest"])
        threshold = manifest.get("stale_after_minutes", STALE_RUNNING_MINUTES)
        threshold = max(15, min(10080, threshold)) if type(threshold) is int else STALE_RUNNING_MINUTES
        parts = []
        for obs in observations[row["id"]]:
            sample = json.loads(obs["sample"])
            if row["id"] not in detailed:
                sample.pop("tasks", None)
            source_status = sources.get(obs["source"], {})
            heartbeat_age = insights.age(checked_at, sample.get("observed_at") or obs["change_at"])
            terminal = sample.get("status") in insights.TERMINAL
            historic = manifest.get("archived", False)
            parts.append(dict(sample, host=obs["source"], collected_at=obs["seen"], change_at=obs["change_at"],
                              heartbeat_age_minutes=heartbeat_age,
                              stale_running=(sample["status"] in insights.EXECUTING and heartbeat_age is not None
                                             and heartbeat_age >= threshold),
                              collection_issue=not terminal and not historic and source_status.get("freshness") != "live"))
        item = dict(manifest, created=row["created"], parts=parts, summary=aggregate(parts, manifest),
                    last_change=manifest.get("completed_on") or (
                    max((part.get("observed_at") or part["change_at"] for part in parts), default=row["created"])
                    if manifest.get("archived") else max(
                        (part["change_at"] for part in parts), default=row["created"])))
        if row["id"] in detailed:
            item["history"] = [
                dict(at=event["at"], host=event["source"], **json.loads(event["summary"]))
                for event in conn.execute("select * from history where batch=? order by seq desc limit 80", (row["id"],))
            ]
        batches.append(item)
    portfolio.prepare(conn, batches, catalog)
    activity, unhealthy = insights.enrich(conn, batches, sources, checked_at)
    by_id = portfolio.enrich(batches)
    recent = {}
    for event in activity:
        item = by_id[event["id"]]
        owner = item.get("execution_of", {}).get("campaign")
        event_key = item["id"]
        label = item["title"]
        if owner:
            parent = by_id[owner]
            label = parent["title"]
            if parent.get("primary_attempt") == item["id"]:
                event_key = owner
            else:
                label += " · " + (item.get("task_title") or item["execution_of"].get("title") or item["id"])
            item = parent
        if item["disposition"]["visibility"] == "visible":
            recent.setdefault(event_key, dict(event, id=item["id"], title=label))
            if len(recent) == 12:
                break
    activity = list(recent.values())
    counts = portfolio.counts(batches)
    if batch_id is not None:
        if batch_id not in by_id:
            raise LookupError("batch not found")
        item = by_id[batch_id]
        item["review_history"] = [dict(event) for event in conn.execute(
            "select revision,summary,at from review_events where batch=? order by revision desc limit 30",
            (batch_id,))]
        item["disposition_history"] = [dict(event) for event in conn.execute(
            "select scope,action,reason,at from disposition_events where batch=? order by at desc,revision desc limit 50",
            (batch_id,))]
        batches = [item]
    coverage = ROOT / "coverage.json"
    counts.update(unhealthy_sources=unhealthy,
                  discovered=sum(len(s["discoveries"]) for s in sources.values()))
    return {"generated_at": now(), "batches": batches, "sources": list(sources.values()),
            "coverage": json.loads(coverage.read_text()) if coverage.is_file() else {},
            "activity": activity, "counts": counts}


def config_stamp(name):
    try:
        info = (ROOT / name).stat()
    except FileNotFoundError:
        return None
    return info.st_ino, info.st_mtime_ns, info.st_size


class ReportCache:
    """One reader per serving process. data_version is relative to that connection."""

    def __init__(self):
        self.lock = threading.Lock()
        self.conn = None
        self.path = self.key = self.response = None
        self.expires = 0

    def get(self):
        with self.lock:
            path = DB.resolve()
            if path != self.path:
                if self.conn:
                    self.conn.close()
                self.conn = database(shared=True)
                self.path, self.key = path, None
            version = self.conn.execute("pragma data_version").fetchone()[0]
            key = path, version, config_stamp("research_catalog.json"), config_stamp("coverage.json")
            moment = time.monotonic()
            if self.key != key or moment >= self.expires:
                with self.conn:
                    self.conn.execute("begin")
                    data = report(self.conn)
                raw = encode(data).encode()
                # The weak validator covers both content encodings.
                etag = 'W/"' + hashlib.sha256(raw).hexdigest() + '"'
                self.response = raw, gzip.compress(raw, compresslevel=4, mtime=0), etag
                # Time-based alerts and the activity window also age without writes.
                self.key, self.expires = key, moment + 60
            return self.response


def accepts_gzip(header):
    qualities = {}
    for token in header.lower().split(","):
        encoding, _, params = token.strip().partition(";")
        try:
            qualities[encoding.strip()] = float(params.strip()[2:]) if params else 1
        except ValueError:
            continue
    return qualities.get("gzip", qualities.get("*", 0)) > 0


CACHE = ReportCache()
JSON_TYPE = "application/json; charset=utf-8"


class InvalidRequest(ValueError):
    pass


class Web(BaseHTTPRequestHandler):
    def handle_one_request(self):
        try:
            super().handle_one_request()
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as error:
            self.close_connection = True
            self.log_error("request failed (%s)", type(error).__name__)
            self.send_error(500, "台账数据暂不可用。")

    def address_string(self):
        return "local"

    def send_body(self, status, body, content_type, headers=None):
        self.send_response(status)
        if status not in (204, 304):
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "private, no-cache" if headers else "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'self'; img-src 'self' data:; "
                         "base-uri 'none'; frame-ancestors 'none'; object-src 'none'")
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        if body and self.command != "HEAD":
            self.wfile.write(body)

    def send_error(self, code, message=None, explain=None):
        if code == 501:
            code, message = 405, "请求方法不受支持。"
        message = message or self.responses.get(code, ("请求失败。",))[0]
        self.send_body(code, encode({"error": message}).encode(), JSON_TYPE)

    def local_host(self):
        return re.fullmatch(r"(?:localhost|127[.]0[.]0[.]1)(?::[0-9]{1,5})?", self.headers.get("Host", ""))

    def do_POST(self):
        try:
            size = int(self.headers.get("Content-Length", ""))
        except ValueError:
            size = 0
        # Consume a bounded request body before replying. Closing the Unix
        # socket with unread client data can discard an otherwise valid 403.
        body = self.rfile.read(size) if 0 < size <= 12000 else b""
        if (not self.local_host() or self.headers.get("Origin") != "http://" + self.headers["Host"]
                or self.headers.get_content_type() != "application/json"):
            return self.send_error(403)
        if self.path not in ("/api/review", "/api/disposition"):
            return self.send_error(405 if self.path in ("/api/report", "/healthz", "/") else 404)
        try:
            payload = json.loads(body)
            if not isinstance(payload, dict):
                raise ValueError("无效的请求。")
            batch_id = require_id(payload.get("id"))
        except (ValueError, RecursionError):
            return self.send_error(400, "请求长度、JSON 或批次 ID 无效。")
        try:
            with closing(database()) as conn, conn:
                batch = {"id": batch_id}
                # Read graph-dependent edits from one snapshot and recheck it under the write lock.
                derived = payload.get("ack") == "seen" or (self.path == "/api/disposition" and
                          (payload.get("scope") or payload.get("cascade_children") is True))
                if derived:
                    version = conn.execute("pragma data_version").fetchone()[0]
                    conn.execute("begin")
                    batch = report(conn, batch_id)["batches"][0]
                    conn.commit()
                conn.execute("begin immediate")
                if derived and version != conn.execute("pragma data_version").fetchone()[0]:
                    raise insights.Conflict("批次状态已有更新，请刷新后重试。")
                if not conn.execute("select 1 from batches where id=?", (batch_id,)).fetchone():
                    raise LookupError("批次不存在。")
                if self.path == "/api/review":
                    row = conn.execute("select * from batch_reviews where batch=?", (batch_id,)).fetchone()
                    batch["review"] = insights.review_document(row)
                else:
                    row = conn.execute("select * from dispositions where batch=? and scope=''", (batch_id,)).fetchone()
                    batch["disposition"] = portfolio.disposition(row)
                try:
                    if self.path == "/api/review":
                        result = {"review": insights.save_review(conn, batch, payload, now())}
                    else:
                        result = {"disposition": portfolio.change(conn, batch, payload, now(), insights.Conflict)}
                except insights.Conflict:
                    raise
                except (ValueError, TypeError) as error:
                    raise InvalidRequest(str(error)) from error
        except insights.Conflict as error:
            return self.send_error(409, str(error))
        except (json.JSONDecodeError, OSError, sqlite3.Error, KeyError, IndexError, RecursionError):
            return self.send_error(500, "台账数据暂不可用。")
        except LookupError as error:
            return self.send_error(404, str(error))
        except InvalidRequest as error:
            return self.send_error(400, str(error))
        self.send_body(200, encode(result).encode(), JSON_TYPE)

    def do_GET(self):
        if not self.local_host():
            return self.send_error(403)
        try:
            path = urlsplit(self.path)
            if path.path == "/api/report":
                batch = parse_qs(path.query, keep_blank_values=True).get("batch", [None])[0]
                if batch is None:
                    raw, compressed, etag = CACHE.get()
                    headers = {"ETag": etag, "Vary": "Accept-Encoding"}
                    tags = {tag.strip() for tag in self.headers.get("If-None-Match", "").split(",")}
                    if tags.intersection({"*", etag, etag[2:]}):
                        return self.send_body(304, b"", JSON_TYPE, headers)
                    if accepts_gzip(self.headers.get("Accept-Encoding", "")):
                        headers["Content-Encoding"] = "gzip"
                        raw = compressed
                    return self.send_body(200, raw, JSON_TYPE, headers)
                if not ID.fullmatch(batch):
                    return self.send_error(400, "批次 ID 无效。")
                with closing(database()) as conn, conn:
                    conn.execute("begin")
                    data = report(conn, batch)
                return self.send_body(200, encode(data).encode(), JSON_TYPE)
            if path.path == "/healthz":
                with closing(database()) as conn:
                    conn.execute("select 1 from batches limit 1").fetchone()
                return self.send_body(200, b"ok\n", "text/plain; charset=utf-8")
            if path.path in ("/api/review", "/api/disposition"):
                return self.send_error(405)
            if path.path == "/favicon.ico":
                return self.send_body(204, b"", "")
            assets = {"/": ("index.html", "text/html"), "/app.js": ("app.js", "text/javascript"),
                      "/style.css": ("style.css", "text/css")}
            if path.path not in assets:
                return self.send_error(404)
            file, mime = assets[path.path]
            self.send_body(200, (ROOT / file).read_bytes(), mime + "; charset=utf-8")
        except (BrokenPipeError, ConnectionResetError):
            pass
        except (ValueError, TypeError, OSError, sqlite3.Error, KeyError, IndexError, AttributeError):
            self.send_error(500, "台账数据暂不可用。")
        except LookupError as error:
            self.send_error(404, str(error))


def dispose_cli(conn, payload):
    if not isinstance(payload, dict):
        raise ValueError("disposition payload must be an object")
    batch_id = require_id(payload.get("id"))
    scope = payload.get("scope", "")
    cascade = payload.get("cascade_children", False)
    if type(cascade) is not bool or not isinstance(scope, str):
        raise ValueError("无效的处置请求。")
    for _ in range(3):
        derived = bool(scope or cascade)
        batch = {"id": batch_id}
        if derived:
            version = conn.execute("pragma data_version").fetchone()[0]
            conn.execute("begin")
            batch = report(conn, batch_id)["batches"][0]
            conn.commit()
        conn.execute("begin immediate")
        if derived and version != conn.execute("pragma data_version").fetchone()[0]:
            conn.rollback()
            continue
        if not conn.execute("select 1 from batches where id=?", (batch_id,)).fetchone():
            raise LookupError("批次不存在。")
        row = conn.execute("select * from dispositions where batch=? and scope=''", (batch_id,)).fetchone()
        batch["disposition"] = portfolio.disposition(row)
        target = batch["disposition"]
        if scope:
            task = next((t for t in batch["research"]["tasks"] if t["id"] == scope), None)
            if task is None:
                raise LookupError("任务不存在。")
            target = task["disposition"]
        request = dict(payload)
        request.setdefault("revision", target["revision"])
        return portfolio.change(conn, batch, request, now(), insights.Conflict)
    raise insights.Conflict("批次状态正在并发更新，请重试。")


def main():
    parser = argparse.ArgumentParser(description="Research experiment ledger")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("register", help="register a JSON manifest from stdin")
    observation = commands.add_parser("observe", help="record a JSON observation from stdin")
    observation.add_argument("batch")
    observation.add_argument("source")
    commands.add_parser("dispose", help="apply a JSON disposition (archive/resolve/reopen/trash/restore) from stdin")
    reporting = commands.add_parser("report", help="read the unified JSON analysis report")
    reporting.add_argument("batch", nargs="?")
    prune = commands.add_parser("prune-history", help="compact old history, preserving milestones")
    prune.add_argument("--keep-days", type=int, default=30, help="protect the last %(default)s days by default")
    prune.add_argument("--keep-per-batch", type=int, default=200, help="also protect each batch's newest records (default %(default)s)")
    server = commands.add_parser("serve")
    server.add_argument("--socket", type=Path, default=ROOT / "ledger.sock")
    args = parser.parse_args()
    if args.command == "serve":
        args.socket.unlink(missing_ok=True)
        with ThreadingUnixStreamServer(str(args.socket), Web) as service:
            args.socket.chmod(0o600)
            service.serve_forever()
        return
    with closing(database()) as conn, conn:
        if args.command == "register":
            print(encode(register(conn, json.load(sys.stdin))))
        elif args.command == "observe":
            conn.execute("begin immediate")
            observe(conn, args.batch, args.source, json.load(sys.stdin))
        elif args.command == "dispose":
            print(encode(dispose_cli(conn, json.load(sys.stdin))))
        elif args.command == "prune-history":
            print(encode({"removed": prune_history(conn, args.keep_days, args.keep_per_batch)}))
        elif args.command == "report":
            conn.execute("begin")
            print(encode(report(conn, args.batch)))


if __name__ == "__main__":
    try:
        main()
    except (KeyError, TypeError, ValueError, LookupError) as error:
        sys.exit(str(error))
