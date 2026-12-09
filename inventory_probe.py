"""Read experiment-specific local progress and artifact inventories."""
from collections import deque
from datetime import datetime, timezone
import json
import os
import re
import subprocess
from pathlib import Path

HOME = Path.home()
CONGRESS = HOME / "congress-cognition-118/runs/lora1-v22-20261129/formal"
RETURN = HOME / "Topo_Graph_JEPA/experiment/runs/token-ten-seed/20261110/fleet"

SPATIAL = HOME / "autoresearch/he-xuefeng-spatial"
DEM_BOUNDS = ((31, 37, 109, 117), (30, 36, 116, 123), (28, 34, 107, 117))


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
    try:
        service = subprocess.run(
            ["systemctl", "--user", "show", "token-ten-seed-return-20261110.service",
             "-p", "LoadState", "-p", "ActiveState", "-p", "SubState", "-p", "MainPID"],
            capture_output=True, text=True, timeout=5)
        service_state = dict(line.split("=", 1) for line in service.stdout.splitlines() if "=" in line)
        stopped = (service.returncode == 0 and service_state.get("LoadState") in {"loaded", "not-found"}
                   and service_state.get("ActiveState") == "inactive" and service_state.get("MainPID") == "0")
    except (subprocess.SubprocessError, OSError):
        stopped = False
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


def acquisition_processes(root):
    active = set()
    for proc in Path("/proc").iterdir():
        if not proc.name.isdecimal():
            continue
        try:
            if proc.stat().st_uid != os.getuid():
                continue
            args = (proc / "cmdline").read_bytes().decode(errors="replace").split("\0")
            if not any(Path(arg).name == "acquire.py" for arg in args):
                continue
            cwd = (proc / "cwd").resolve()
            if root not in cwd.parents and cwd != root and not any(
                    str(root) in arg for arg in args):
                continue
            for name in ("clcd", "viirs", "dem"):
                if any(name in arg.lower() for arg in args):
                    active.add(name)
        except OSError:
            continue
    return active


def spatial_acquisition():
    """Count completed downloads and in-flight bytes for each acquisition job on 59."""
    if not SPATIAL.is_dir():
        raise FileNotFoundError(SPATIAL)
    tiles = {f"N{lat:02}E{lng:03}.hgt.gz"
             for south, north, west, east in DEM_BOUNDS
             for lat in range(south, north) for lng in range(west, east)}
    expected = {"clcd": 15, "viirs": 12, "dem": len(tiles)}
    patterns = {
        "clcd": re.compile(r"CLCD_v01_(2009|201[0-9]|202[0-3])_albert\.tif"),
        "viirs": re.compile(r"nightlights\.average_viirs\.v21_m_500m_s_(201[2-9]|202[0-3])0101_[0-9]{8}_go_epsg4326_v20250904\.tif"),
    }
    live_layers = acquisition_processes(SPATIAL)
    total_done, failed, latest = 0, 0, 0
    signals, tasks, resources = [], [], {}
    for name, total in expected.items():
        folder = SPATIAL / "inputs" / name
        log = SPATIAL / "logs" / f"{name}.log"
        files = list(folder.iterdir()) if folder.is_dir() else []
        completed = {file.name for file in files if file.is_file() and
                     (file.name in tiles if name == "dem" else patterns[name].fullmatch(file.name))}
        in_progress = [file for file in files if file.name.endswith(".part")]
        partial = 0
        for file in in_progress:
            try:
                partial += file.stat().st_size
            except FileNotFoundError:
                continue
        layer_failures = set()
        if log.is_file():
            with log.open(errors="replace") as file:
                for line in file:
                    if line.startswith(name + " FAILED "):
                        layer_failures.add(Path(line.strip().split(maxsplit=2)[-1]).name)
            latest = max(latest, log.stat().st_mtime)
        failed_here = len(layer_failures - completed)
        failed += failed_here
        done = len(completed)
        total_done += done
        signal = f"{name.upper()} · {done}/{total} 文件"
        if partial:
            signal += f" · 正在下载约 {partial // 1048576} MiB"
        if failed_here:
            signal += f" · {failed_here} 个文件报告失败"
        signals.append(signal)
        label = "done" if done == total else "failed" if failed_here else "running" if name in live_layers else "planned"
        tasks.append(dict(id=name, label=signal, status=label))
        resources[name.upper() + " 日志"] = str(log)
    total = sum(expected.values())
    state = "computed" if total_done == total else "failed" if failed else "running" if live_layers else "unknown"
    return dict(status=state, stage="数据准备", done=total_done, total=total, failed=failed, running=len(live_layers),
                detail="以已写到正式文件名的栅格为准。P3/P5 全样本分析另有执行口径。",
                signals=signals, resources=resources, tasks=tasks,
                observed_at=iso(latest or SPATIAL.stat().st_mtime))
