"""Read the research structure alongside immutable launch and observation records."""
from collections import defaultdict
from copy import deepcopy
import json
import re

from insights import EXECUTING, TERMINAL

EMPTY = {"revision": 0, "visibility": "visible", "resolved": False, "reason": "", "successor": "", "resolution_type": ""}
KEY = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,95}\Z")


def initialize(conn):
    conn.executescript("""
        create table if not exists dispositions (
          batch text not null, scope text not null, revision integer not null, document text not null,
          updated text not null, primary key(batch, scope)
        );
        create table if not exists disposition_events (
          batch text not null, scope text not null, revision integer not null, action text not null,
          reason text not null, at text not null, primary key(batch, scope, revision)
        );
    """)


def read_catalog(root):
    artifact = root / "research_catalog.json"
    return json.loads(artifact.read_text()) if artifact.is_file() else {}


def title_for(status):
    return {"paused":"已暂停，等待恢复指令", "registered":"等待启动回报", "submitted":"等待执行回报", "running":"正在执行",
            "waiting":"等待资源", "blocked":"等待处理阻塞", "failed":"执行失败待核对",
            "computed":"已有计算产物", "verified":"已完成核验", "delivered":"报告已交付",
            "unknown":"需要核对实际状态"}.get(status, "")


def bind(conn, manifest, batch_id):
    research = manifest.get("research", {})
    if not isinstance(research,dict):
        raise ValueError("research must be an object")
    for key in ("question","progress","next","deliverable","unit","decision"):
        if key in research and (not isinstance(research[key],str) or len(research[key]) > 1200):
            raise ValueError("invalid research field " + key)
    tasks = research.get("tasks",[])
    if not isinstance(tasks,list) or len(tasks) > 100:
        raise ValueError("research.tasks must be a list of up to 100 tasks")
    ids = set()
    for task in tasks:
        if (not isinstance(task,dict) or not isinstance(task.get("id"),str) or not KEY.fullmatch(task["id"])
                or not isinstance(task.get("title"),str) or not task["title"].strip() or task["id"] in ids):
            raise ValueError("research tasks require distinct IDs and plain-language titles")
        if "attempts" in task or "disposition" in task:
            raise ValueError("attempts are attached by campaign_id and task_id")
        ids.add(task["id"])
    parent = manifest.get("campaign_id")
    task = manifest.get("task_id")
    if not parent and not task:
        return
    if not isinstance(parent,str) or not KEY.fullmatch(parent) or parent == batch_id:
        raise ValueError("campaign_id must refer to a separate registered research batch")
    if not isinstance(task,str) or not KEY.fullmatch(task):
        raise ValueError("task_id must identify the campaign's comparison or task")
    if not isinstance(manifest.get("task_title"),str) or not manifest["task_title"].strip():
        raise ValueError("task_title must explain the comparison in ordinary language")
    owner = conn.execute("select manifest from batches where id=?", (parent,)).fetchone()
    if owner is None or json.loads(owner["manifest"]).get("campaign_id"):
        raise ValueError("register the owning campaign before registering an execution entry")


def disposition(row):
    return dict(json.loads(row["document"]), revision=row["revision"], updated=row["updated"]) if row else EMPTY.copy()


def is_current(record):
    return record["visibility"] == "visible" and not record["resolved"]


def graph(batches, catalog, records):
    cards = catalog.get("batches", {})
    attempts = catalog.get("attempts", {})
    by_id = {item["id"]:item for item in batches}
    for item in batches:
        view = {**item.get("research", {}), **cards.get(item["id"], {})}
        def latest_text(key):
            parts = sorted(item["parts"],key=lambda part:part.get("change_at",""),reverse=True)
            return next((part[key] for part in parts if isinstance(part.get(key),str) and part[key].strip()), "")
        item["project"] = view.get("project", item["project"])
        if view.get("title"):
            item["title"] = view["title"]
        item["research"] = dict(question=view.get("question", item["purpose"]),
                                progress=latest_text("progress_summary") or view.get("progress") or title_for(item["summary"]["status"]),
                                next=latest_text("next_step") or view.get("next", ""), deliverable=view.get("deliverable", ""),
                                unit=view.get("unit", ""), decision=view.get("decision",""),
                                scientific_groups=view.get("scientific_groups", False),
                                tasks=[{"state":"按任务清单推进", **task} for task in view.get("tasks", [])])
        binding = attempts.get(item["id"])
        explicit_parent = item.get("campaign_id")
        if explicit_parent and not binding:
            binding = {"campaign":explicit_parent,"task":item.get("task_id"),"title":item.get("task_title")}
        if binding and binding.get("campaign") in by_id:
            item["execution_of"] = binding
    for item in batches:
        primary_id = cards.get(item["id"], {}).get("primary_attempt")
        primary = by_id.get(primary_id)
        binding = primary.get("execution_of", {}) if primary else {}
        aliases = cards.get(item["id"], {}).get("task_aliases", {})
        primary_scope = aliases.get(binding.get("task"), binding.get("task"))
        if (binding.get("campaign") == item["id"] and item["summary"]["status"] not in TERMINAL
                and not primary.get("archived") and is_current(records.get((primary_id, ""), EMPTY))
                and is_current(records.get((item["id"], primary_scope), EMPTY))):
            for key in ("summary","parts","last_change","velocity"):
                if key in primary:
                    item[key] = deepcopy(primary[key])
            if "history" in primary:
                item["history"] = primary["history"]
            item["primary_attempt"] = primary_id
            item["status_hosts"] = primary["hosts"]
            if item["research"]["progress"] in {"等待启动回报", "等待执行回报"}:
                item["research"]["progress"] = primary["research"]["progress"]
        binding = item.get("execution_of")
        if not binding:
            continue
        parent = by_id[binding["campaign"]]
        item["project"] = parent["project"]
        tasks = parent["research"]["tasks"]
        aliases = cards.get(parent["id"], {}).get("task_aliases", {})
        task_id = aliases.get(binding["task"], binding["task"])
        task = next((task for task in tasks if task["id"] == task_id), None)
        if task is None:
            task = {"id":task_id, "title":binding.get("title") or item["title"],
                    "question":item["purpose"], "state":"execution", "progress":"查看执行回合的实时状态"}
            tasks.append(task)
        task.setdefault("attempts", []).append({
            "id":item["id"],"title":item["title"],"status":item["summary"]["status"],
            "stage":item["summary"].get("stage"),"host":item["hosts"],"at":item["last_change"],
            "result":binding.get("result",""),"successor":binding.get("successor",""),
        })



def prepare(conn, batches, catalog):
    """Resolve operational identity before computing alerts or progress changes."""
    records = {(row["batch"], row["scope"]): disposition(row)
               for row in conn.execute("select * from dispositions")}
    graph(batches, catalog, records)
    by_id = {item["id"]: item for item in batches}
    def current(batch, scope=""):
        return is_current(records.get((batch, scope), EMPTY))
    for item in batches:
        if item.get("primary_attempt") or item.get("parts") or item.get("execution_of"):
            continue
        children = []
        missing = 0
        for task in item["research"]["tasks"]:
            if not current(item["id"], task["id"]):
                continue
            candidates = [by_id[a["id"]] for a in task.get("attempts", [])
                          if current(a["id"]) and not by_id[a["id"]].get("archived")]
            if not candidates:
                missing += 1
            children.extend(candidates)
        if not children:
            continue
        states = [c["summary"]["status"] for c in children]
        if missing:
            states.append("waiting")
        priority = ("running", "failed", "blocked", "unknown", "waiting", "submitted",
                    "registered", "paused", "computed", "verified", "delivered")
        state = next(value for value in priority if value in states)
        labels = {"paused":"已暂停", "running":"运行", "waiting":"等待", "submitted":"已提交", "registered":"未回报",
                  "failed":"失败", "blocked":"阻塞", "unknown":"待核对", "computed":"计算完成",
                  "verified":"已核验", "delivered":"已交付"}
        summary = " · ".join(str(states.count(k)) + " 项" + labels[k] for k in priority if k in states)
        item["summary"] = {"status":state, "stage":"子任务汇总"}
        item["summary_source"] = "children"
        item["last_change"] = max(c["last_change"] for c in children)
        item["research"]["progress"] = summary
        if not item["research"]["unit"] and not item["research"]["scientific_groups"]:
            item["research"]["unit"] = "各子任务分别计数"
    classify_liveness(batches, by_id, records)


def classify_liveness(batches, by_id, records):
    # Execution attempts are leaves. Classify them before rolling up their owners.
    for item in sorted(batches, key=lambda b: not b.get("execution_of")):
        item["disposition"] = records.get((item["id"], ""), EMPTY.copy())
        children = []
        for task in item["research"]["tasks"]:
            task["disposition"] = records.get((item["id"], task["id"]), EMPTY.copy())
            for attempt in task.get("attempts", []):
                child = by_id[attempt["id"]]
                attempt["liveness"] = child["liveness"]
                attempt["disposition"] = child["disposition"]
                if is_current(task["disposition"]) and is_current(child["disposition"]) and not child.get("archived"):
                    children.append(child)
        item["live_execution"] = sum(c["liveness"] == "live" for c in children)
        item["stale_execution"] = sum(c["liveness"] == "stalled" for c in children)
        item["active_execution"] = sum(c["liveness"] != "ended" for c in children)
        running = [p for p in item["parts"] if p["status"] in EXECUTING]
        ages = [p["heartbeat_age_minutes"] for p in running]
        ages.extend(c["heartbeat_age_minutes"] for c in children if c["liveness"] in {"live", "stalled"})
        item["heartbeat_age_minutes"] = min((a for a in ages if a is not None), default=None)
        status = item["summary"]["status"]
        if item.get("archived") or not is_current(item["disposition"]):
            state = "ended"
        elif item["live_execution"] or (status not in TERMINAL and any(not p["stale_running"] for p in running)):
            state = "live"
        elif status in EXECUTING or item["stale_execution"]:
            state = "stalled"
        elif status in TERMINAL:
            state = "ended"
        else:
            state = "waiting"
        item["liveness"] = state



def scientific_progress(batches):
    """Summarize research groups from current executions without adding their denominators."""
    by_id = {item["id"]:item for item in batches}
    complete = {"computed", "verified", "delivered"}
    labels = {"paused":"已暂停", "running":"进行中", "waiting":"等待依赖或资源", "registered":"待执行回报",
              "submitted":"已提交", "blocked":"有阻塞", "failed":"有执行异常", "unknown":"状态待核对"}
    for item in batches:
        if not item["research"].get("scientific_groups"):
            continue
        overview = []
        for task in item["research"]["tasks"]:
            attempts = [a for a in task.get("attempts", []) if not a["disposition"]["resolved"]
                        and a["disposition"]["visibility"] == "visible"]
            done = [a for a in attempts if a["status"] in complete]
            active = [a for a in attempts if a["status"] not in complete]
            def description(a):
                child = by_id[a["id"]]
                return child["summary"].get("stage") or title_for(a["status"])
            task["completed"] = "；".join(description(a) for a in done) or "尚无本组完成回报。"
            task["current"] = "；".join(description(a) for a in active) or (task.get("condition") if not attempts else "执行记录已结束，科学验收以项目报告为准。") or "尚未收到执行回报。"
            if active:
                status = next(k for k in ("running","failed","blocked","unknown","waiting","submitted","registered","paused") if any(a["status"]==k for a in active))
                task["state"] = labels[status]
            elif done:
                task["state"] = "已有结果，待科学验收"
            else:
                task["state"] = "条件未触发" if task.get("condition") else "待执行回报"
            overview.append(task.get("short_title",task["title"]) + "：" + task["state"])
        item["research"]["progress"] = "；".join(overview)
        if not item["research"]["unit"]:
            groups = [task["id"] for task in item["research"]["tasks"]]
            item["research"]["unit"] = f"{len(groups)} 组研究分别验收（{'、'.join(groups)}）" if groups else ""


def enrich(batches):
    by_id = {item["id"]:item for item in batches}
    for item in batches:
        d = item["disposition"]
        primary = by_id.get(item.get("primary_attempt"))
        if primary:
            item["velocity"] = primary["velocity"]
        elif item.get("summary_source") == "children":
            item["velocity"] = {"hour":{"kind":"unavailable"}, "day":{"kind":"unavailable"}}
        own_reasons = item["attention"]["reasons"]
        for task in item["research"]["tasks"]:
            unresolved = is_current(task["disposition"])
            if task.get("issue") and unresolved:
                own_reasons.append(dict(code="research:" + task["id"], level=2,
                                        label=task["issue"], hosts=item["hosts"]))
            for attempt in task.get("attempts", []):
                child = by_id[attempt["id"]]
                ongoing = is_current(attempt["disposition"])
                if unresolved and ongoing and child["attention"]["reasons"] and child["id"] != item.get("primary_attempt"):
                    own_reasons.append(dict(code="attempt:" + attempt["id"], level=2,
                                            label="执行回合待核对 · " + task["title"], hosts=attempt["host"]))
        signature = "|".join(f"{r['code']}:" + ",".join(r["hosts"]) for r in own_reasons)
        item["attention"]["signature"] = signature
        item["attention"]["acknowledged"] = bool(signature and signature == item["review"]["acknowledged"])
        item["attention"]["open"] = (bool(own_reasons) and not item["attention"]["acknowledged"]
                                     and not d["resolved"] and d["visibility"] == "visible")
        when = d.get("updated","") if d["resolved"] or d["visibility"] != "visible" else ""
        item["history_time"] = max(when, item["last_change"])
    scientific_progress(batches)
    for item in batches:
        summary = item["summary"]
        if len(item["parts"]) > 1 and all(type(summary.get(k)) is int for k in ("done", "total")):
            hosts = " + ".join(sorted(p["host"] for p in item["parts"]))
            progress = [f"{hosts} 合计 {summary['done']:,} / {summary['total']:,}"]
            for key, label in (("running", "运行中"), ("failed", "失败")):
                if type(summary.get(key)) is int:
                    progress.append(f"{label} {summary[key]:,}")
            item["research"]["progress"] = " · ".join(progress)
    mark_duplicates(batches)
    return by_id


def mark_duplicates(batches):
    groups = defaultdict(list)
    for item in batches:
        if not item.get("execution_of") and not item.get("archived") and is_current(item["disposition"]):
            groups[item["project"], item["title"]].append(item)
    for siblings in groups.values():
        if len(siblings) < 2:
            continue
        primary = max(siblings, key=lambda b: (b["liveness"] == "live", b["summary"].get("done") or 0,
                                                b["last_change"], b["created"], b["id"]))
        for sibling in siblings:
            if sibling is not primary:
                sibling["duplicate_of"] = {key: primary[key] for key in ("id", "title", "created")}


def counts(batches):
    roots = [item for item in batches if not item.get("execution_of")]
    def visible(item):
        return item["disposition"]["visibility"] == "visible"

    return {
        "root_count":len([item for item in roots if item["disposition"]["visibility"] != "trash"]),
        "active":sum(is_current(item["disposition"]) and not item.get("archived") and
                     (item["summary"]["status"] not in TERMINAL or item["live_execution"] > 0) for item in roots),
        "attention":sum(item["attention"]["open"] for item in roots),
        "pinned":sum(item["review"]["pinned"] and visible(item) for item in roots),
        "complete":sum(item["disposition"]["visibility"] != "trash" and
                       (item["summary"]["status"] in TERMINAL or bool(item.get("archived")) or item["disposition"]["resolved"]
                        or item["disposition"]["visibility"] == "archived") for item in roots),
        "resolved":sum(item["disposition"]["resolved"] and item["disposition"]["visibility"] != "trash"
                       for item in batches),
        "trash":sum(item["disposition"]["visibility"] == "trash" for item in batches),
    }


def change(conn, item, payload, when, conflict):
    scope = payload.get("scope", "")
    action = payload.get("action")
    revision = payload.get("revision")
    reason = payload.get("reason", "")
    successor = payload.get("successor", "")
    cascade = payload.get("cascade_children", False)
    if type(cascade) is not bool or (cascade and (scope or action not in ("archive", "resolve"))):
        raise ValueError("仅支持对整个批次归档或结案时一并处置执行回合。")
    if type(revision) is not int or not isinstance(scope,str):
        raise ValueError("无效的处置请求。")
    if not isinstance(reason,str) or len(reason) > 1000 or not isinstance(successor,str):
        raise ValueError("处置说明最长 1,000 字。")
    old = item["disposition"]
    if scope:
        task = next((task for task in item["research"]["tasks"] if task["id"] == scope), None)
        if task is None:
            raise LookupError("任务不存在。")
        old = task["disposition"]
    if old["revision"] != revision:
        raise conflict("处置记录已有更新，请重新打开详情。")
    if successor and (action != "resolve" or not KEY.fullmatch(successor) or successor == item["id"]
                      or not conn.execute("select 1 from batches where id=?", (successor,)).fetchone()):
        raise ValueError("请输入已有的替代批次 ID。")
    entry = {key:value for key,value in old.items() if key not in ("updated","revision")}
    if action == "resolve" and entry["visibility"] != "trash" and not entry["resolved"]:
        if not reason.strip():
            raise ValueError("请填写解决依据或处置结果。")
        resolution_type = payload.get("resolution_type", "confirmed")
        if resolution_type not in {"fixed","superseded","confirmed","dismissed"}:
            raise ValueError("请选择处置分类。")
        entry.update(resolved=True, reason=reason.strip(), successor=successor, resolution_type=resolution_type)
    elif action == "reopen" and entry["visibility"] != "trash" and entry["resolved"]:
        entry.update(resolved=False, reason="", successor="", resolution_type="")
    elif action == "archive" and entry["visibility"] == "visible" and not scope:
        entry["visibility"] = "archived"
    elif action == "trash" and entry["visibility"] != "trash" and not scope:
        entry["before_trash"] = entry["visibility"]
        entry["visibility"] = "trash"
    elif action == "restore" and entry["visibility"] != "visible" and not scope:
        entry["visibility"] = entry.pop("before_trash","visible")
    else:
        raise ValueError("此处置当前不可用。")
    revision += 1
    conn.execute("insert into dispositions values(?,?,?,?,?) on conflict(batch,scope) do update "
                 "set revision=excluded.revision,document=excluded.document,updated=excluded.updated",
                 (item["id"],scope,revision,json.dumps(entry,ensure_ascii=False),when))
    conn.execute("insert into disposition_events values(?,?,?,?,?,?)",
                 (item["id"],scope,revision,action,reason.strip(),when))
    if cascade:
        for task in item["research"]["tasks"]:
            for attempt in task.get("attempts", []):
                child = attempt["disposition"]
                if is_current(child) and attempt["liveness"] != "live" and attempt["id"] != successor:
                    change(conn, attempt, dict(payload, cascade_children=False, revision=child["revision"]), when, conflict)
    return dict(entry,revision=revision,updated=when)
