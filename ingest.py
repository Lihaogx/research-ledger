"""Accept one state snapshot from the SSH key assigned to this source."""
from contextlib import closing
import json
import math
import sqlite3
import sys

import ledger
from ledger import database, encode, now, observe

LIMIT = 12_000_000
DEFAULT_HOSTS = {"209", "58", "59", "60", "247", "248"}


def allowed_hosts():
    try:
        hosts = json.loads((ledger.ROOT / "allowed_hosts.json").read_text())
    except FileNotFoundError:
        return DEFAULT_HOSTS
    if not isinstance(hosts, list):
        raise ValueError("allowed_hosts.json must contain an array of source IDs")
    return {ledger.require_id(host) for host in hosts}


def bounded_text(value, limit=4096):
    return isinstance(value, str) and len(value) <= limit


def numeric(value):
    if type(value) is int:
        return value.bit_length() <= 1023
    return type(value) is float and math.isfinite(value)


def numeric_fields(record, fields):
    if not isinstance(record, dict) or any(record.get(k) is not None and not numeric(record[k]) for k in fields):
        raise ValueError("invalid resource metrics")


def validate_resources(resources):
    if not isinstance(resources, dict) or not bounded_text(resources.get("observed_at"), 128):
        raise ValueError("invalid resource snapshot")
    errors = resources.get("errors", [])
    if not isinstance(errors, list) or not all(bounded_text(e) for e in errors):
        raise ValueError("invalid resource errors")
    if "cpu" in resources:
        cpu = resources["cpu"]
        numeric_fields(cpu, ("percent", "cores"))
        load = cpu.get("load")
        if not isinstance(load, list) or len(load) != 3 or not all(numeric(v) for v in load):
            raise ValueError("invalid CPU load")
    if "memory" in resources:
        numeric_fields(resources["memory"], ("total_bytes", "used_bytes", "available_bytes", "percent"))
    gpus = resources.get("gpus")
    if gpus is None:
        return
    if not isinstance(gpus, list):
        raise ValueError("invalid GPU list")
    for gpu in gpus:
        numeric_fields(gpu, ("used_mib", "total_mib", "temperature", "percent"))
        if not (type(gpu.get("index")) is int or bounded_text(gpu.get("index"), 32)) or not bounded_text(gpu.get("name")):
            raise ValueError("invalid GPU identity")
        processes = gpu.get("processes")
        if processes is None:
            continue
        if not isinstance(processes, list):
            raise ValueError("invalid GPU processes")
        for proc in processes:
            numeric_fields(proc, ("used_mib",))
            if (type(proc.get("pid")) is not int or not bounded_text(proc.get("program")) or
                    any(proc.get(k) is not None and not bounded_text(proc[k]) for k in ("owner_status", "user"))):
                raise ValueError("invalid GPU process")


def valid_job(job):
    return (isinstance(job, dict) and type(job.get("pid")) is int and job["pid"] > 0
            and bounded_text(job.get("cwd")) and bounded_text(job.get("program"))
            and bounded_text(job.get("started_at", ""), 128)
            and type(job.get("processes", 1)) is int and job.get("processes", 1) > 0
            and all(bounded_text(v) for v in job.values() if isinstance(v, str)))


def ingest(host, packet):
    if host not in allowed_hosts():
        raise ValueError("invalid source")
    if not isinstance(packet, dict) or not isinstance(packet.get("observations"), dict):
        raise ValueError("invalid snapshot")
    errors = packet.get("errors")
    if not isinstance(errors, dict) or not all(bounded_text(v) for v in errors.values()):
        raise ValueError("invalid errors")
    errors = errors.copy()
    jobs = packet.get("discoveries")
    if not isinstance(jobs, list) or not all(valid_job(job) for job in jobs):
        raise ValueError("invalid discoveries")
    discoveries = [job.copy() for job in jobs[:100]]
    if "resources" in packet:
        validate_resources(packet["resources"])
    with closing(database()) as conn, conn:
        conn.execute("begin immediate")
        if "resources" in packet:
            conn.execute("insert into host_resources values (?,?) on conflict(host) do update set snapshot=excluded.snapshot",
                         (host, encode(packet["resources"])))
        unregistered = []
        for batch, sample in packet["observations"].items():
            try:
                observe(conn, batch, host, sample)
            except ledger.UnregisteredBatch:
                if len(unregistered) < 50:
                    unregistered.append(batch)
            except (ValueError, TypeError) as error:
                errors[batch] = str(error)
        error_summary = "; ".join(f"{batch}: {error}" for batch, error in errors.items())[:2000]
        old = conn.execute("select discoveries from sources where host=?", (host,)).fetchone()
        ages = {(j["cwd"], j["program"], j["pid"]): j.get("started_at")
                for j in json.loads(old["discoveries"]) if valid_job(j)} if old else {}
        timestamp = now()
        conn.execute("delete from unregistered_reports where host=?", (host,))
        conn.executemany("insert into unregistered_reports values (?,?,?)",
                         ((host, batch, timestamp) for batch in unregistered))
        for job in discoveries:
            key = job["cwd"], job["program"], job["pid"]
            job["started_at"] = job.get("started_at") or ages.get(key) or timestamp
        conn.execute("insert into sources values (?,?,?,?) on conflict(host) do update "
                     "set checked=excluded.checked, error=excluded.error, discoveries=excluded.discoveries",
                     (host, timestamp, error_summary or None, encode(discoveries)))
    print("accepted" if not errors else error_summary)


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit("invalid source")
    payload = sys.stdin.buffer.read(LIMIT + 1)
    if len(payload) > LIMIT:
        sys.exit("snapshot exceeds size limit")
    try:
        ingest(sys.argv[1], json.loads(payload))
    except (ValueError, TypeError, OSError, sqlite3.Error, RecursionError, OverflowError) as error:
        sys.exit(str(error))
