#!/usr/bin/env python3
"""Read only configured experiment sources and local ledger reports."""
from collections import Counter
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time

# Python resolves the script symlink for sys.path[0]. Pin that release through
# the last lazy import, even if the installer switches .collector-current.
if __name__ == "__main__" and Path(sys.path[0]).parent.name == ".collector-releases":
    release_fd = os.open(sys.path[0], os.O_RDONLY | os.O_DIRECTORY)
    fcntl.flock(release_fd, fcntl.LOCK_SH)

import inventory_probe as inventory

HOME = Path.home()
PH = HOME / "autoresearch/ph-pace-20261128/tmlr-full-20261129"
KG = HOME / "Jianlin-Knowledge-Graph/checks/tri-regime-20261126"
JEPA = HOME / "Graph-JEPA/experiment/runs"
REPORTS = HOME / ".local/state/research-ledger/reports"
ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,95}\Z")


def iso(timestamp):
    return datetime.fromtimestamp(timestamp, timezone.utc).isoformat(timespec="seconds")


def read(path):
    return json.loads(path.read_text())


def alive(pid):
    if not isinstance(pid, int) or pid < 2:
        return False
    try:
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] != "Z"
    except OSError:
        return False


def count_group(tasks):
    counts, done = Counter(), Counter()
    for task in tasks:
        counts[task["group"]] += 1
        if task["status"] == "done":
            done[task["group"]] += 1
    return [f"{key} {done[key]}/{total}" for key, total in counts.items()]


def ph():
    plan = [tuple(line.split()[:3]) for line in (PH / "units").read_text().splitlines() if line.strip()]
    dispatch = PH / "dispatch.log"
    latest = {}
    for line in dispatch.read_text().splitlines():
        fields = line.split()
        if len(fields) >= 7 and fields[2] in {"start", "exit"}:
            latest[tuple(fields[4:7])] = (fields[2], int(fields[3]))
    tasks = []
    live = 0
    for group, dataset, frames in dict.fromkeys(plan):
        key = (group, dataset, frames)
        job, code = latest.get(key, ("", 0))
        if (PH / "outputs" / f"{group}-{dataset}-{frames}.json").is_file() and (job != "exit" or code == 0):
            status = "done"
        elif job == "start":
            status = "running" if alive(code) else "unknown"
        elif job == "exit":
            status = "failed" if code else "unknown"
        else:
            status = "planned"
        live += status == "running"
        tasks.append({"id":"-".join(key), "label":f"{group} · {dataset} · {frames} 帧", "group":group, "status":status})
    states = Counter(task["status"] for task in tasks)
    controller = int((PH / "dispatch.pid").read_text().strip())
    state = ("failed" if states["failed"] else "computed" if states["done"] == len(tasks)
             else "running" if live else "waiting" if alive(controller) else "unknown")
    signals = count_group(tasks)
    for key in ("ct1-facebook-raw", "ct2-facebook-raw"):
        target = PH / "outputs/pair-times" / key
        if target.is_dir():
            signals.append(f"{key} · {sum(1 for file in target.rglob('*.npy') if file.is_file())} 份计时文件")
    detail = "按正式清单与结果产出计数。完整科学核验由实验审计脚本记录。"
    return dict(status=state, stage="正式配置", done=states["done"], total=len(tasks), running=live,
                failed=states["failed"], waiting=states["planned"], observed_at=iso(dispatch.stat().st_mtime),
                detail=detail, signals=signals, tasks=tasks, resources={"调度日志":str(dispatch),
                "结果目录":str(PH / "outputs"),"核验脚本":str(PH / "audit_results.py")})


def kg():
    queue = KG / "matrix-queue/status.json"
    status = read(queue)
    plan = read(KG / "manifest.json")
    tasks = []
    for row in plan["logical"]:
        dataset, backbone, seed, source, fusion = (row[key] for key in ("dataset","backbone","seed","source","fusion"))
        suffix = Path(dataset) / backbone / f"seed-{seed}"
        if fusion is not None:
            target = KG / "fusions" / suffix / row["config"] / "complete.json"
        elif source == "BASE":
            target = KG / "backbones" / suffix / "export-valid_sel-complete.json"
        else:
            target = KG / "heads" / suffix / source / "complete.json"
        task_id = "/".join((dataset, backbone, str(seed), row["config"]))
        tasks.append(dict(id=task_id, label=task_id, group=dataset,
                          status="done" if target.is_file() else "planned"))
    done = sum(task["status"] == "done" for task in tasks)
    failed = status["failed"]
    failures = len(failed) if isinstance(failed, (dict, list)) else int(failed)
    running = len(status["running"]) + len(status.get("external_running", []))
    controller = alive(status.get("controller_pid"))
    gate = "训练与选模全部完成后核对统一测试解锁与测试产出。"
    state = ("failed" if failures else "blocked" if done == len(tasks) else "unknown" if not controller
             else "running" if running else "waiting")
    return dict(status=state, stage="训练与选模", done=done, total=len(tasks), failed=failures, running=running,
                waiting=status["waiting"], observed_at=iso(queue.stat().st_mtime), detail=gate,
                signals=count_group(tasks)+[f"队列节点 · {status['finished']}/{status['planned']} 结束"],
                tasks=tasks, resources={"队列状态":str(queue),"实验协议":str(KG / "protocol.md"),
                                      "输出目录":str(KG)})


def jepa_failures(folder, failures):
    counts = Counter()
    examples = []
    for task_id in sorted(failures):
        try:
            record = read(folder / (task_id + ".json"))
        except (OSError, ValueError):
            continue
        if not isinstance(record, dict):
            continue
        reason = str(record.get("reason") or record.get("error") or record.get("status") or "")
        message = reason.lower().replace("_", " ").replace("-", " ")
        if "前置任务失败" in reason or ("fail" in message and any(k in message for k in ("depend", "prereq", "upstream"))):
            category = "前置任务失败"
        elif "前置产物缺失" in reason or ("missing" in message and any(k in message for k in
                ("artifact", "depend", "prereq", "input", "require", "checkpoint", "product", "upstream"))):
            category = "前置产物缺失"
        else:
            category = "直接失败"
            if len(examples) < 5:
                examples.append(task_id + (" · " + reason[:160] if reason else ""))
        counts[category] += 1
    breakdown = " · ".join(f"{key} {counts[key]}" for key in ("前置任务失败", "前置产物缺失", "直接失败"))
    return breakdown, examples


def jepa(host):
    base = JEPA / "c011-20261130"
    state_dir = base / f"queue-state-{host}"
    sample = read(state_dir / "status.json")
    queue = base / f"queue-{host}.jsonl"
    ids = {kind: {file.stem for file in (state_dir / folder).glob("*.json")}
           for folder, kind in (("done","done"),("live","running"),("failed","failed"))}
    tasks = {}
    with queue.open() as file:
        for line in file:
            if not line.strip():
                continue
            try:
                entry = json.loads(line)
            except ValueError:
                if not line.endswith("\n"):
                    continue
                raise
            task_id = entry["id"]
            task_status = next((kind for kind in ("done","running","failed") if task_id in ids[kind]), "planned")
            tasks[task_id] = dict(id=task_id, label=f"{task_id} · {entry.get('family', '队列任务')}", status=task_status)
    live, failed = sample["live"], sample["failed"]
    state = ("failed" if failed else "computed" if sample["done"] == sample["total"]
             else "unknown" if time.time() - sample["time"] > 420 else "running" if live else "waiting")
    reasons = " · ".join(f"{name} {number}" for name, number in sorted(sample.get("waiting", {}).items()))
    progress = f"已完成 {sample['done']}/{sample['total']} · 失败 {failed}"
    signals = [f"{live} 个运行中 · {sample['pending']} 个待调度"]
    if reasons:
        signals.append(reasons)
    if failed:
        active_failures = (ids["failed"] & set(tasks)) - ids["done"]
        breakdown, examples = jepa_failures(state_dir / "failed", active_failures)
        progress += " · " + breakdown
        signals.extend([breakdown, *examples])
    return dict(status=state, stage="队列执行", done=sample["done"], total=sample["total"], running=live,
                failed=failed, waiting=sample["pending"], observed_at=iso(sample["time"]),
                detail=f"队列快照作为数量依据。当前清单含 {len(tasks)} 个唯一任务。",
                progress_summary=progress, signals=signals,
                tasks=list(tasks.values()), resources={"实际队列":str(queue),"运行状态":str(state_dir)})


def process_program(args):
    if args and re.fullmatch(r"python(?:[0-9.]+)?", Path(args[0]).name) and "-m" in args:
        module = args.index("-m") + 1
        if module < len(args):
            return args[module]
    return next((Path(arg).name for arg in args[1:] if arg.endswith((".py", ".sh", ".R", ".jl"))), "")


def discover(roots, known):
    found = {}
    boot = next(float(line.split()[1]) for line in Path("/proc/stat").read_text().splitlines()
                if line.startswith("btime "))
    ticks = os.sysconf("SC_CLK_TCK")
    for item in Path("/proc").iterdir():
        if not item.name.isdecimal():
            continue
        try:
            if item.stat().st_uid != os.getuid():
                continue
            cwd = str((item / "cwd").resolve(strict=True))
            args = (item / "cmdline").read_bytes().decode(errors="replace").split("\0")
            run_roots = set()
            for value in [cwd, *args]:
                if not value.startswith(str(HOME) + "/"):
                    continue
                match = re.search(r"/(?:runs|checks)/([^/\s]+)", value)
                if match:
                    run_roots.add(value[:match.end()])
            if not run_roots and not any(
                cwd.startswith(root) or any(root in arg for arg in args) for root in roots
            ):
                continue
            if any(cwd.startswith(root) or any(root in arg for arg in args) for root in known):
                continue
            environment = (item / "environ").read_bytes().split(b"\0")
            if any(entry.startswith(b"RESEARCH_LEDGER_BATCH=") for entry in environment):
                continue
            program = process_program(args)
            if not program or program in {"probe.py", "runner.py", "resource_scheduler.py", "return-completed.py"}:
                continue
            proc = (item / "stat").read_text().rsplit(")", 1)[1].split()
            if proc[0] == "Z":
                continue
            if cwd == str(Path("/data/lh/Nomos")):
                if program == "launch_post_bridge.sh":
                    continue
                if program == "__main__.py" or "-m" in args:
                    parent = Path("/proc") / proc[1]
                    training = False
                    for _ in range(5):
                        if parent.name == "1":
                            break
                        command = (parent / "cmdline").read_bytes()
                        if b"train_lora1_followup.py" in command and b"/lora1-v22-20261129/formal" in command:
                            training = True
                            break
                        parent = Path("/proc") / (parent / "stat").read_text().rsplit(")", 1)[1].split()[1]
                    if training:
                        continue
            location = min(run_roots, key=len) if run_roots else cwd
            found.setdefault((location, program), dict(pid=int(item.name), cwd=location, program=program,
                                                   started_at=iso(boot + int(proc[19]) / ticks), processes=0))
            found[(location, program)]["processes"] += 1
        except (OSError, ValueError, IndexError):
            continue
    return list(found.values())[:100]


# Each binding is evaluated on its assigned host. The same registry excludes
# these experiment-specific sources from the generic reports directory.
CANDIDATES = {
    "ph-tmlr-20261129": ({"59"}, lambda host: ph()),
    "kg-tri-regime-20261126": ({"60"}, lambda host: kg()),
    "graph-jepa-c011": ({"247", "248"}, lambda host: jepa(host)),
    "congress-lora1-v22-20261129": ({"209"}, lambda host: inventory.congress()),
    "topograph-fleet-return-20261110": ({"247"}, lambda host: inventory.topograph_return()),
    "he-xuefeng-p3p5-spatial-20261130": ({"59"}, lambda host: inventory.spatial_acquisition()),
}
predefined_batch_ids = set(CANDIDATES) | {"graph-jepa-c010"}


def main(host):
    observations, errors = {}, {}
    for batch, (hosts, collect) in CANDIDATES.items():
        if host not in hosts:
            continue
        try:
            observations[batch] = collect(host)
        except (OSError, ValueError, KeyError, TypeError, IndexError, AttributeError, subprocess.SubprocessError) as error:
            errors[batch] = str(error)
    for file in REPORTS.glob("*.json"):
        if not ID.fullmatch(file.stem) or file.stem in predefined_batch_ids:
            continue
        try:
            info = file.stat()
            if info.st_size > 2_000_000:
                continue
            status = read(file)
            if not isinstance(status, dict):
                raise ValueError("report must be an object")
            status.setdefault("observed_at", iso(info.st_mtime))
            if status.get("status") == "running" and status.get("runner_pid") and not alive(status["runner_pid"]):
                status.update(status="unknown", detail="前台包装进程已退出，未记录完成。")
            observations[file.stem] = status
        except (OSError, ValueError, TypeError) as error:
            errors[file.stem] = str(error)
    discovery_paths = {
        "59": ([HOME / "autoresearch"], [PH, inventory.SPATIAL, HOME / "autoresearch/ph-pace-20261128/tmlr/experiments/ph_pace"]),
        "60": ([HOME / "Jianlin-Knowledge-Graph"], [KG, HOME / "Jianlin-Knowledge-Graph-io-release-20261128/tools/tri_regime",
                                                   HOME / "Jianlin-Knowledge-Graph/tools/tri_regime"]),
        "247": ([JEPA], [JEPA / "c010-20261129", JEPA / "c011-20261130"]),
        "248": ([JEPA], [JEPA / "c010-20261129", JEPA / "c011-20261130"]),
        "209": ([HOME / name for name in ("Graph-JEPA-Collapse","GraphTopoJEPA","Jianlin-Graph-JEPA",
                                          "Topo_Graph_JEPA","Morse-TDA","MoJEPA-paper-release")], [])
    }
    roots, known = discovery_paths.get(host, ([], []))
    if host == "209":
        known = [*known, inventory.CONGRESS.parent]
        roots = [*roots, Path("/data/lh/Nomos")]
    if host == "247":
        known = [*known, inventory.RETURN]
    from host_resources import sample
    try:
        discoveries = discover(list(map(str, roots)), list(map(str, known)))
    except (OSError, ValueError, StopIteration) as error:
        discoveries = []
        errors["discovery"] = str(error) or "process inventory unavailable"
    result = {"resources": sample(), "observations": observations, "errors": errors,
              "discoveries": discoveries}
    print(json.dumps(result, ensure_ascii=False, allow_nan=False))



if __name__ == "__main__":
    main(sys.argv[1])
