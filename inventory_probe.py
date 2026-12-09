"""Read the 209 formal LoRA run and the Topo Graph JEPA return queue."""
from collections import deque
from datetime import datetime, timezone
import json
import os
import subprocess
from pathlib import Path

HOME = Path.home()
CONGRESS = HOME / "congress-cognition-118/runs/lora1-v22-20261129/formal"
RETURN = HOME / "Topo_Graph_JEPA/experiment/runs/token-ten-seed/20261110/fleet"


def iso(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat(timespec="seconds")


def read(path):
    return json.loads(path.read_text())


def live_congress():
    for process in Path("/proc").iterdir():
        if not process.name.isdecimal():
            continue
        try:
            if process.stat().st_uid != os.getuid():
                continue
            args = (process / "cmdline").read_bytes()
        except OSError:
            continue
        if b"train_lora1_followup.py" in args and b"/lora1-v22-20261129/formal" in args:
            return True
    return False


def congress():
    progress = CONGRESS / "progress.json"
    manifest = CONGRESS / "manifest.json"
    summary = CONGRESS / "summary.json"
    done_file = CONGRESS / "DONE"
    planned = read(manifest)["updates"]
    current = read(progress)
    done, total = current.get("step"), current.get("total", planned)
    if done is None:
        with (CONGRESS / "progress.jsonl").open() as file:
            tail = deque(file, maxlen=40)
        for line in reversed(tail):
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if row.get("state") == "train" and "step" in row:
                done = row["step"]
                break
    verified = done_file.is_file() and summary.is_file()
    state = "computed" if verified else "running" if live_congress() else "unknown"
    if verified:
        stage = "正式运行完成"
        done = planned
    elif current.get("state") == "validating":
        stage = "验证"
    else:
        stage = "训练"
    signals = []
    if done is not None:
        signals.append(f"训练 {done:,} / {total:,} 步")
    if current.get("state") == "validating" and not verified:
        signals.append(f"当前验证视图 {current.get('view','—')} · 计划评估 {current.get('rows','—')} 张验证票")
    resources = {"正式清单":str(manifest),"进度日志":str(CONGRESS / "progress.jsonl")}
    if summary.exists():
        resources["正式汇总"] = str(summary)
    observed = done_file.stat().st_mtime if verified else current.get("epoch_time", progress.stat().st_mtime)
    return dict(status=state, stage=stage, done=done, total=total, observed_at=iso(observed),
                detail="进度分母为训练步数，验证阶段依据实际阶段记录和运行进程。", signals=signals,
                resources=resources)


def topograph_return():
    plan = read(RETURN / "plans.json")
    result = read(RETURN / "return-status.json")
    recent = {row.get("ticket"):row for row in result.get("results", [])}
    tasks, errors, done = [], 0, 0
    for item in plan:
        ticket = item["ticket"]
        last = recent.get(ticket)
        error = last.get("error", "") if last else ""
        if error:
            errors += 1
            label = "SSH 认证未通过" if "Permission denied" in error else "回收程序报告错误"
            state = "failed"
        elif last:
            label = "有回收记录"
            done += 1
            state = "done"
        else:
            label = "等待回收记录"
            state = "planned"
        tasks.append(dict(id=ticket, label=f"{ticket} · {item['host']} · {label}",status=state))
    complete = result.get("complete", False)
    service = subprocess.run(
        ["systemctl", "--user", "show", "token-ten-seed-return-20261110.service",
         "-p", "LoadState", "-p", "ActiveState", "-p", "SubState", "-p", "MainPID"],
        capture_output=True, text=True, timeout=5)
    service_state = dict(line.split("=", 1) for line in service.stdout.splitlines() if "=" in line)
    stopped = (service.returncode == 0 and service_state.get("LoadState") in {"loaded", "not-found"}
               and service_state.get("ActiveState") == "inactive" and service_state.get("MainPID") == "0")
    if stopped and not complete:
        return dict(status="unknown", stage="回收服务已停止", done=done, total=len(plan),
                    running=0, detail="服务 inactive，MainPID=0；票据是停止前的历史结果，未代表当前仍在重试。",
                    progress_summary="回收服务已停止；历史票据保留，回收未完成。",
                    next_step="已停止的任务按处置记录归档。",
                    observed_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
                    tasks=tasks, resources={"票据计划":str(RETURN / "plans.json"),
                                           "回收状态":str(RETURN / "return-status.json")})
    state = "computed" if complete else "blocked" if errors else "waiting"
    return dict(status=state, stage="结果回收", done=done, total=len(plan), failed=errors,
                detail="统计当前回收程序的票据。执行机上的训练与评估需另查其产物。",
                signals=[f"{errors} 个回收票据报告错误"] if errors else [],
                observed_at=iso(result["updated"]), tasks=tasks,
                resources={"票据计划":str(RETURN / "plans.json"),"回收状态":str(RETURN / "return-status.json")})
