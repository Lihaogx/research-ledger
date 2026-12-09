"""Operational triage, historical comparisons and personal batch annotations."""
from datetime import datetime, timedelta, timezone
import json

TERMINAL = {"computed", "verified", "delivered"}
EXECUTING = {"running", "submitted"}
EMPTY_REVIEW = {"revision": 0, "pinned": False, "next_action": "", "note": "", "acknowledged": ""}


def initialize(conn):
    conn.executescript("""
        create index if not exists history_compare on history(batch, source, at desc, seq desc);
        create index if not exists history_activity on history(at desc, seq desc);
        create table if not exists batch_reviews (
            batch text primary key, revision integer not null, document text not null, updated text not null
        );
        create table if not exists review_events (
            batch text not null, revision integer not null, summary text not null, at text not null,
            primary key(batch, revision)
        );
    """)


def instant(value):
    if not isinstance(value, str):
        return None
    try:
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def age(now, value):
    stamp = instant(value)
    return max(0, int((now - stamp).total_seconds() / 60)) if stamp else None


def review_document(row):
    if not row:
        return EMPTY_REVIEW.copy()
    return dict(json.loads(row["document"]), revision=row["revision"], updated=row["updated"])


def assess(item, sources, now):
    status = item["summary"]["status"]
    reasons = []
    if item["liveness"] == "stalled":
        hosts = {p["host"] for p in item["parts"] if p["stale_running"]}
        for task in item["research"]["tasks"]:
            if task["disposition"]["resolved"] or task["disposition"]["visibility"] != "visible":
                continue
            for attempt in task.get("attempts", []):
                if attempt["liveness"] == "stalled":
                    hosts.update(attempt["host"])
        reasons.append(dict(code="stalled", level=2, label="疑似已停（长时间无心跳）", hosts=sorted(hosts)))
    if item.get("summary_source") == "children" or item.get("archived") or status in TERMINAL:
        return reasons
    parts = {part["host"]: part for part in item["parts"]}
    failures = sorted(host for host, part in parts.items() if part.get("status") == "failed")
    blocked = sorted(host for host, part in parts.items() if part.get("status") == "blocked")
    unknown = sorted(host for host, part in parts.items() if part.get("status") == "unknown")
    stale = sorted(host for host, part in parts.items() if part["collection_issue"])

    def add(code, level, label, hosts):
        if hosts:
            reasons.append(dict(code=code, level=level, label=label, hosts=hosts))

    add("failed", 3, "有失败项", failures)
    add("blocked", 3, "有阻塞项", blocked)
    add("unknown", 2, "执行状态待确认", unknown)
    add("source", 2, "采集异常或中断", stale)
    no_report = []
    for host in item.get("status_hosts", item["hosts"]):
        part = parts.get(host)
        if part and part.get("status") not in {"registered", "submitted"}:
            continue
        since = age(now, (part or {}).get("observed_at") or (part or {}).get("change_at") or item["created"])
        if since is not None and since >= 30:
            no_report.append(host)
    add("feedback", 2, "登记或提交后缺少执行回报", sorted(set(no_report) - set(stale)))
    wait = item.get("review_after_minutes", 180)
    if type(wait) is not int or not 15 <= wait <= 2880:
        wait = 180
    last_age = age(now, item["last_change"])
    quiet = [host for host, part in parts.items()
             if part.get("status") == "running" and not part["stale_running"] and host in sources and not part["collection_issue"]]
    if status == "running" and last_age is not None and last_age >= wait:
        add("quiet", 1, "采集在线，长时间无可见进展", sorted(quiet))
    return reasons


def progress_change(baselines, item):
    summary = item["summary"]
    if item.get("archived") or any(type(summary.get(k)) is not int for k in ("done", "total")):
        return {"kind": "unavailable"}
    total_delta = 0
    for part in item["parts"]:
        before = baselines.get((item["id"], part["host"]))
        if before is None:
            return {"kind": "unavailable"}
        if before.get("stage") != part.get("stage") or before.get("total") != part.get("total"):
            return {"kind": "scope"}
        if type(before.get("done")) is not int or type(part.get("done")) is not int:
            return {"kind": "unavailable"}
        total_delta += part["done"] - before["done"]
    if total_delta < 0:
        return {"kind": "scope"}
    return {"kind": "delta", "value": total_delta}


def enrich(conn, batches, sources, now):
    limits = {name:(now - timedelta(hours=hours)).isoformat(timespec="seconds")
              for name, hours in (("hour", 1), ("day", 24))}
    baselines = {}
    for name, cutoff in limits.items():
        rows = conn.execute("""
            select o.batch, o.source, h.summary from observations o join history h
            on h.seq = (select seq from history where batch=o.batch and source=o.source and at<=?
                        order by at desc,seq desc limit 1)
        """, (cutoff,))
        baselines[name] = {(row["batch"], row["source"]): json.loads(row["summary"]) for row in rows}
    annotations = {row["batch"]:review_document(row) for row in conn.execute("select * from batch_reviews")}
    for item in batches:
        item["review"] = annotations.get(item["id"], EMPTY_REVIEW.copy())
        reasons = assess(item, sources, now)
        signature = "|".join(f"{reason['code']}:" + ",".join(reason["hosts"]) for reason in reasons)
        acknowledged = bool(signature and signature == item["review"]["acknowledged"])
        item["attention"] = {"reasons": reasons, "signature": signature, "acknowledged": acknowledged,
                             "open": bool(reasons) and not acknowledged}
        item["velocity"] = {name:progress_change(values, item) for name, values in baselines.items()}

    unhealthy = sum(source["freshness"] != "live" for source in sources.values())
    rank = {"live":0, "waiting":1, "stalled":2, "ended":3}
    batches.sort(key=lambda item: item["last_change"], reverse=True)
    batches.sort(key=lambda item: rank[item["liveness"]])
    names = {item["id"]: item["title"] for item in batches}
    events = []
    for event in conn.execute(
        "select batch,source,at,summary from history "
        "where seq in (select max(seq) from history where at>=? group by batch) "
        "order by at desc,seq desc", (limits["day"],)
    ):
        if event["batch"] in names:
            value = json.loads(event["summary"])
            events.append(dict(id=event["batch"], title=names[event["batch"]], at=event["at"], host=event["source"],
                               state=value.get("status"), stage=value.get("stage"), done=value.get("done"),
                               total=value.get("total")))
    return events, unhealthy


class Conflict(ValueError):
    pass


def save_review(conn, item, payload, timestamp):
    if type(payload.get("revision")) is not int or type(payload.get("pinned")) is not bool:
        raise ValueError("请刷新批次详情后编辑。")
    previous = item["review"]
    if payload["revision"] != previous["revision"]:
        raise Conflict("备注已在别处更新。请刷新详情后重试。")
    for field, limit in (("next_action", 240), ("note", 1800)):
        if not isinstance(payload.get(field), str) or len(payload[field]) > limit:
            raise ValueError("备注或下一步超出长度限制。")
    if payload.get("ack") not in (None, "seen", "reopen"):
        raise ValueError("无效的确认操作。")
    signature = previous["acknowledged"]
    if payload.get("ack") == "seen":
        if payload.get("signature") != item["attention"]["signature"]:
            raise Conflict("关注原因已变化。请刷新详情后确认。")
        signature = item["attention"]["signature"]
    if payload.get("ack") == "reopen":
        signature = ""
    update = dict(pinned=payload["pinned"], next_action=payload["next_action"].strip(),
                  note=payload["note"].strip(), acknowledged=signature)
    revision = previous["revision"] + 1
    labels = {"pinned":"关注", "next_action":"下一步", "note":"备注", "acknowledged":"已读状态"}
    changed = [label for key, label in labels.items() if update[key] != previous.get(key)]
    if not changed:
        return previous
    conn.execute("insert into batch_reviews values(?,?,?,?) on conflict(batch) do update "
                 "set revision=excluded.revision,document=excluded.document,updated=excluded.updated",
                 (item["id"], revision, json.dumps(update,ensure_ascii=False), timestamp))
    conn.execute("insert into review_events values(?,?,?,?)",
                 (item["id"], revision, "更新" + "、".join(changed), timestamp))
    return dict(update,revision=revision,updated=timestamp)
