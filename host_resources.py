"""Read host-wide CPU, memory and NVIDIA GPU snapshots."""
import csv
from datetime import datetime, timezone
import math
import os
from pathlib import Path
import pwd
import subprocess
import time


def cpu_ticks():
    values = list(map(int, Path("/proc/stat").read_text().splitlines()[0].split()[1:9]))
    return sum(values), values[3] + values[4]


def cpu_snapshot():
    start, idle = cpu_ticks()
    time.sleep(0.25)
    end, idle_end = cpu_ticks()
    percent = None
    if end > start:
        percent = round(max(0, min(100, 100 * (1 - (idle_end - idle) / (end - start)))), 1)
    return {"cores": os.cpu_count(), "load": list(os.getloadavg()), "percent": percent}


def memory_snapshot():
    fields = {line.split(":")[0]: int(line.split()[1]) * 1024
              for line in Path("/proc/meminfo").read_text().splitlines()}
    total, available = fields["MemTotal"], fields["MemAvailable"]
    used = total - available
    return {"total_bytes": total, "used_bytes": used, "available_bytes": available,
            "percent": round(100 * used / total, 1)}


def number(value):
    try:
        result = float(value)
        return result if math.isfinite(result) else None
    except (TypeError, ValueError):
        return None


def nvidia_rows(query, columns):
    result = subprocess.run(["nvidia-smi", "--query-" + query, "--format=csv,noheader,nounits"],
                            capture_output=True, text=True, timeout=8, check=True)
    for row in csv.reader(result.stdout.splitlines()):
        if len(row) == columns:
            yield [value.strip() for value in row]


def process_snapshot(pid, program, memory):
    proc = Path("/proc") / pid
    item = {"pid": int(pid), "user": None, "program": Path(program).name, "used_mib": number(memory)}
    try:
        uid = proc.stat().st_uid
        try:
            item["user"] = pwd.getpwuid(uid).pw_name
        except KeyError:
            item["user"] = "UID " + str(uid)
    except OSError:
        item["owner_status"] = "进程已退出或无权读取"
    try:
        args = (proc / "cmdline").read_bytes().decode(errors="replace").split("\0")
        script = next((Path(arg).name for arg in args[1:] if arg.endswith((".py", ".sh", ".R", ".jl"))), None)
        if script:
            item["program"] = script
        elif "-m" in args and args.index("-m") + 1 < len(args):
            item["program"] = args[args.index("-m") + 1]
    except OSError:
        pass
    return item


def sample():
    result = {"observed_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "errors": []}
    for label, collect in (("CPU", cpu_snapshot), ("Memory", memory_snapshot)):
        try:
            result[label.lower()] = collect()
        except (OSError, ValueError, KeyError, IndexError, ZeroDivisionError) as error:
            result["errors"].append(f"{label}: {error}")
    gpu_query = "gpu=index,name,utilization.gpu,memory.used,memory.total,temperature.gpu,uuid"
    try:
        result["gpus"] = [
            dict(index=index, name=name, uuid=uuid, percent=number(util), used_mib=number(used),
                 total_mib=number(total), temperature=number(temp), processes=None)
            for index, name, util, used, total, temp, uuid in nvidia_rows(gpu_query, 7)]
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        result["gpus"] = None
        result["errors"].append("GPU: " + str(error))
        return result
    processes = {gpu["uuid"]: [] for gpu in result["gpus"]}
    try:
        for uuid, pid, program, memory in nvidia_rows("compute-apps=gpu_uuid,pid,process_name,used_gpu_memory", 4):
            if uuid in processes and pid.isdecimal():
                processes[uuid].append(process_snapshot(pid, program, memory))
        for gpu in result["gpus"]:
            gpu["processes"] = sorted(processes[gpu["uuid"]], key=lambda p: -(p["used_mib"] or 0))
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        result["errors"].append("GPU processes: " + str(error))
    return result
