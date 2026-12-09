#!/usr/bin/env python3
import argparse
from contextlib import closing
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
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


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def require_id(value):
    if not isinstance(value, str) or not ID.fullmatch(value):
        raise ValueError("invalid batch or source ID")
    return value


def database():
    conn = sqlite3.connect(DB, timeout=15)
    conn.row_factory = sqlite3.Row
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
    """)
    insights.initialize(conn)
    portfolio.initialize(conn)
    return conn


def register(conn, manifest):
    batch = require_id(manifest["id"])
    for key in ("project", "title", "purpose"):
        if not isinstance(manifest.get(key), str) or not manifest[key].strip():
            raise ValueError("missing or invalid " + key)
    hosts = manifest.get("hosts")
    if not isinstance(hosts, list) or not hosts or len(hosts) != len(set(hosts)):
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


def summarize(value):
    return {key: value[key] for key in
            ("status", "stage", "done", "total", "failed", "running", "waiting", "detail", "signals",
             "progress_summary", "next_step")
            if key in value}


def observe(conn, batch, source, value):
    require_id(batch)
    require_id(source)
    record = conn.execute("select manifest from batches where id=?", (batch,)).fetchone()
    if not record:
        raise ValueError(f"unregistered batch {batch}")
    if source not in json.loads(record["manifest"])["hosts"]:
        raise ValueError(f"{source} is not registered for {batch}")
    if value.get("status") not in STATES:
        raise ValueError("invalid execution state")
    for key in ("done", "total", "failed", "running", "waiting"):
        number = value.get(key)
        if number is not None and (type(number) is not int or number < 0):
            raise ValueError(f"invalid count {key}")
    if value.get("total") is not None and value.get("done", 0) is not None and value.get("done", 0) > value["total"]:
        raise ValueError("done exceeds total")
    old = conn.execute("select * from observations where batch=? and source=?", (batch, source)).fetchone()
    timestamp = now()
    if old:
        previous = json.loads(old["sample"])
        if value.get("observed_at", "") < previous.get("observed_at", ""):
            return
    changed = not old or summarize(json.loads(old["sample"])) != summarize(value)
    change_at = timestamp if changed else old["change_at"]
    conn.execute("insert into observations values (?,?,?,?,?) on conflict(batch,source) do update "
                 "set sample=excluded.sample, seen=excluded.seen, change_at=excluded.change_at",
                 (batch, source, encode(value), timestamp, change_at))
    if changed:
        conn.execute("insert into history(batch,source,at,summary) values (?,?,?,?)",
                     (batch, source, timestamp, encode(summarize(value))))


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
        sources[row["host"]] = {"host": row["host"], "checked": row["checked"], "error": row["error"],
                                "discoveries": json.loads(row["discoveries"])}
    for resource in conn.execute("select host,snapshot from host_resources"):
        if resource["host"] in sources:
            sources[resource["host"]]["resources"] = json.loads(resource["snapshot"])
    batches = []
    for row in conn.execute("select * from batches order by created desc, id"):
        manifest = json.loads(row["manifest"])
        parts = []
        for obs in conn.execute("select * from observations where batch=? order by source", (row["id"],)):
            sample = json.loads(obs["sample"])
            if row["id"] not in detailed:
                sample.pop("tasks", None)
            source_status = sources.get(obs["source"], {})
            seconds = (checked_at - datetime.fromisoformat(obs["seen"])).total_seconds()
            terminal = sample.get("status") in {"computed", "verified", "delivered"}
            historic = manifest.get("archived", False)
            parts.append(dict(sample, host=obs["source"], collected_at=obs["seen"], change_at=obs["change_at"],
                              collection_issue=(bool(source_status.get("error")) or seconds > 300)
                              if not terminal and not historic else False))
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
    by_id = portfolio.enrich(conn, batches, catalog)
    recent = {}
    for event in activity:
        item = by_id[event["id"]]
        owner = item.get("execution_of", {}).get("campaign")
        if owner:
            parent = by_id[owner]
            if parent.get("primary_attempt") != item["id"]:
                continue
            item = parent
        if item["disposition"]["visibility"] == "visible":
            recent.setdefault(item["id"],dict(event,id=item["id"],title=item["title"]))
    activity = list(recent.values())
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
    counts = portfolio.counts(batches)
    counts.update(unhealthy_sources=unhealthy,
                  discovered=sum(len(s["discoveries"]) for s in sources.values()))
    return {"generated_at": now(), "batches": batches, "sources": list(sources.values()),
            "coverage": json.loads(coverage.read_text()) if coverage.is_file() else {},
            "activity": activity, "counts": counts}


class Web(BaseHTTPRequestHandler):
    def address_string(self):
        return "local"

    def send_body(self, status, body, content_type):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy",
                         "default-src 'self'; base-uri 'none'; frame-ancestors 'none'; object-src 'none'")
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        host = self.headers.get("Host", "")
        if (not re.fullmatch(r"(?:localhost|127[.]0[.]0[.]1)(?::[0-9]{1,5})?", host)
                or self.headers.get("Origin") != "http://" + host
                or self.headers.get_content_type() != "application/json"):
            self.send_error(403)
            return
        if self.path not in ("/api/review", "/api/disposition"):
            self.send_error(404)
            return
        try:
            size = int(self.headers.get("Content-Length", ""))
            if not 0 < size <= 12000:
                raise ValueError("备注请求过大。")
            payload = json.loads(self.rfile.read(size))
            if not isinstance(payload, dict):
                raise ValueError("无效的备注请求。")
            batch_id = require_id(payload.get("id"))
            with closing(database()) as conn, conn:
                conn.execute("begin immediate")
                batch = report(conn, batch_id)["batches"][0]
                if self.path == "/api/review":
                    result = {"review": insights.save_review(conn, batch, payload, now())}
                else:
                    result = {"disposition": portfolio.change(conn, batch, payload, now(), insights.Conflict)}
            status, reply = 200, result
        except insights.Conflict as error:
            status, reply = 409, {"error": str(error)}
        except LookupError:
            status, reply = 404, {"error": "批次不存在。"}
        except (TypeError, ValueError, UnicodeError) as error:
            status, reply = 400, {"error": str(error)}
        self.send_body(status, encode(reply).encode(), "application/json; charset=utf-8")

    def do_GET(self):
        if self.headers.get("Host", "").split(":")[0] not in ("127.0.0.1", "localhost"):
            self.send_error(403)
            return
        path = urlsplit(self.path)
        try:
            if path.path == "/api/report":
                with closing(database()) as conn:
                    data = report(conn, parse_qs(path.query).get("batch", [None])[0])
                self.send_body(200, encode(data).encode(), "application/json; charset=utf-8")
                return
            if path.path == "/healthz":
                with closing(database()) as conn:
                    conn.execute("select 1")
                self.send_body(200, b"ok\n", "text/plain; charset=utf-8")
                return
            assets = {"/": ("index.html", "text/html"), "/app.js": ("app.js", "text/javascript"),
                      "/style.css": ("style.css", "text/css")}
            if path.path not in assets:
                self.send_error(404)
                return
            file, mime = assets[path.path]
            self.send_body(200, (ROOT / file).read_bytes(), mime + "; charset=utf-8")
        except (LookupError, ValueError) as error:
            self.send_body(404, encode({"error": str(error)}).encode(), "application/json; charset=utf-8")
        except BrokenPipeError:
            pass


def main():
    parser = argparse.ArgumentParser(description="Research experiment ledger")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("register", help="register a JSON manifest from stdin")
    observation = commands.add_parser("observe", help="record a JSON observation from stdin")
    observation.add_argument("batch")
    observation.add_argument("source")
    reporting = commands.add_parser("report", help="read the unified JSON analysis report")
    reporting.add_argument("batch", nargs="?")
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
        elif args.command == "report":
            print(encode(report(conn, args.batch)))


if __name__ == "__main__":
    try:
        main()
    except (KeyError, TypeError, ValueError, LookupError) as error:
        sys.exit(str(error))
