#!/usr/bin/env python3
"""Register, launch, and inspect tracked research experiments."""
import argparse
from contextlib import closing
from datetime import datetime, timedelta, timezone
import fcntl
import json
import os
from pathlib import Path
import re
import shlex
import sqlite3
import subprocess
import sys
import tempfile

SSH = ["ssh", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8"]
CENTRAL = "209"
ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,95}\Z")

RUNNER = '''
import fcntl
import json
import os
import signal
import sqlite3
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

args = json.load(sys.stdin)
batch = args["id"]
attempt = args["attempt"]
root = Path.home() / ".local/state/research-ledger"
os.umask(0o077)
reports = root / "reports"
receipts = root / "attempts" / batch
reports.mkdir(parents=True, exist_ok=True)
receipts.mkdir(parents=True, exist_ok=True)
path = reports / (batch + ".json")
receipt = receipts / (attempt + ".json")

def now():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")

def atomic_write_json(path, contents):
    f = tempfile.NamedTemporaryFile(mode="w", dir=path.parent, prefix=".ledger-", delete=False)
    try:
        with f:
            json.dump(contents, f, ensure_ascii=False, allow_nan=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(f.name, path)
    finally:
        Path(f.name).unlink(missing_ok=True)

def sample(state, stage, detail):
    return {"status": state, "stage": stage, "detail": detail, "observed_at": now(),
            "runner_pid": os.getpid(), "resources": {"运行目录": str(cwd)},
            "attempt": attempt}

cwd = Path(args["cwd"]).expanduser().resolve(strict=True)
if not cwd.is_dir():
    sys.exit("working directory must be a directory")
lock = (receipts / "launch.lock").open("a")
try:
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
except BlockingIOError:
    sys.exit("an attempt for this batch is being launched on this host")
# Archival may have unlinked this inode after open but before flock.
if not (receipts / "launch.lock").exists() or not os.path.samestat(
        os.fstat(lock.fileno()), (receipts / "launch.lock").stat()):
    sys.exit("launch lock changed during receipt archival; retry")
archive = root / "receipts_archive.sqlite3"
def archived_attempt():
    try:
        archive.lstat()
    except FileNotFoundError:
        return False
    if archive.is_symlink():
        sys.exit("unexpected archive symlink")
    db = sqlite3.connect(archive.as_uri() + "?mode=ro", uri=True)
    try:
        return db.execute("select 1 from receipts where batch_id=? and attempt=?",
                          (batch, attempt)).fetchone() is not None
    finally:
        db.close()

if receipt.exists() or archived_attempt():
    sys.exit("this attempt already started; inspect its receipt before selecting a new attempt")
atomic_write_json(receipt, {"id": batch, "attempt": attempt, "started_at": now(), "argv": args["argv"],
                "cwd": str(cwd), "mode": args["mode"]})
initial = sample("running", "启动命令", "启动包装器已在执行机器上写入回执。")
atomic_write_json(path, initial)
env = os.environ.copy()
env.update(RESEARCH_LEDGER_BATCH=batch, RESEARCH_LEDGER_ATTEMPT=attempt, RESEARCH_LEDGER_REPORT=str(path))

try:
    child = subprocess.Popen(args["argv"], cwd=cwd, env=env, stdin=subprocess.DEVNULL)
    def stop(signum, frame):
        child.send_signal(signum)
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGHUP, stop)
    code = child.wait()
    if code == 0:
        final = (sample("submitted", "已提交队列", "提交命令已返回，等待队列发布实际进度。")
                 if args["mode"] == "submit" else sample("computed", "进程结束", "前台进程退出码为 0。"))
    else:
        final = sample("failed", "命令退出", f"退出码 {code}。")
except OSError as error:
    code = 126
    final = sample("failed", "启动失败", str(error))
record = json.loads(receipt.read_text())
atomic_write_json(receipt, dict(record, ended_at=now(), exit_code=code))
if args["mode"] == "submit" and code == 0:
    try:
        current = json.loads(path.read_text())
    except (OSError, ValueError):
        current = initial
    if current == initial:
        atomic_write_json(path, final)
else:
    atomic_write_json(path, final)
sys.exit(code if code >= 0 else 128 - code)
'''


def identifier(value):
    if not ID.fullmatch(value):
        raise ValueError("use a short alphanumeric ID with optional dot, dash or underscore")
    return value


def central(*args, input=None):
    command = shlex.join(["python3", "research-ledger/ledger.py", *args])
    return subprocess.run([*SSH, CENTRAL, command], input=input, text=True,
                          stdout=subprocess.PIPE, check=True).stdout


def register(manifest):
    batch = identifier(manifest["id"])
    reply = json.loads(central("register", input=json.dumps(manifest, ensure_ascii=False)))
    if reply.get("id") != batch or not reply.get("registered_at"):
        raise ValueError("209 did not return a valid registration receipt")
    return reply


def read_json(filename):
    if filename == "-":
        return json.load(sys.stdin)
    return json.loads(Path(filename).read_text())


def receipt_root():
    return Path.home() / ".local/state/research-ledger"


def terminal_batch(item, host):
    # A resolved disposition can mask a live host. A failed host can also
    # outrank a running one in the aggregate. Require all hosts to be done.
    disposition = item["disposition"]
    allowed = {"computed", "verified", "delivered"}
    if disposition.get("resolved") is True or disposition.get("visibility") == "archived" or item.get("archived") is True:
        allowed.update(("failed", "paused"))
    parts = {part["host"]: part for part in item["parts"]}
    if (item.get("liveness") != "ended" or item.get("active_execution") or item.get("primary_attempt")
            or host not in parts or set(parts) != set(item["hosts"]) or len(parts) != len(item["parts"])):
        return False
    for sample in [item["summary"], *item["parts"]]:
        if sample["status"] not in allowed or any(sample.get(k) for k in ("running", "waiting", "pending", "live")):
            return False
    return True


def collected_report(item, host, report):
    # Do not remove an uncollected terminal update or a retry heartbeat.
    part = next(p for p in item["parts"] if p["host"] == host)
    if (not isinstance(report, dict) or not report.get("observed_at") or report.get("status") != part["status"]
            or any(part.get(k) != v for k, v in report.items() if k != "tasks")):
        return False
    if any(task.get("status") in ("running", "submitted", "pending", "waiting") for task in report.get("tasks", [])):
        return False
    pid = report.get("runner_pid")
    if pid is not None:
        if type(pid) is not int or pid < 1:
            return False
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            pass
        except PermissionError:
            return False
        else:
            return False
    return True


def initialize_archive(archive):
    # Never expose an empty or half-initialized database to concurrent launchers.
    with tempfile.TemporaryDirectory(dir=archive.parent) as staging:
        staged = Path(staging) / archive.name
        staged.touch(mode=0o600)
        with closing(sqlite3.connect(staged)) as db, db:
            db.execute("""create table receipts(
                batch_id text not null, attempt text not null, receipt_json text not null,
                report_json text not null, archived_at text not null, primary key(batch_id, attempt))""")
        try:
            os.link(staged, archive)
        except FileExistsError:
            pass  # Another batch initialized the archive first.


def store_receipts(archive, batch, receipts, report):
    if not archive.exists():
        initialize_archive(archive)
    if archive.is_symlink():
        raise ValueError("unexpected archive symlink")
    now = datetime.now(timezone.utc).isoformat()

    def verify(db):
        for key, data in receipts.items():
            row = db.execute("select receipt_json,report_json from receipts where batch_id=? and attempt=?",
                             (batch, key)).fetchone()
            if row != (data, report):
                raise ValueError(f"archive conflict for {batch}/{key}")

    with closing(sqlite3.connect(archive.as_uri() + "?mode=rw", uri=True)) as db:
        with db:
            db.execute("begin immediate")
            db.executemany("insert into receipts values (?,?,?,?,?) on conflict(batch_id,attempt) do nothing",
                           ((batch, key, data, report, now) for key, data in receipts.items()))
            verify(db)
        verify(db)  # Re-read committed bytes before removing the originals.


def archive_receipts(root, item, host, older_than_days=30, apply=False):
    """Archive one complete, collected batch on its execution host."""
    if older_than_days < 0:
        raise ValueError("older-than-days must be non-negative")
    if not terminal_batch(item, host):
        return 0
    cutoff = datetime.now(timezone.utc) - timedelta(days=older_than_days)
    batch = identifier(item["id"])
    folder = root / "attempts" / batch
    lock_path = folder / "launch.lock"
    report_path = root / "reports" / (batch + ".json")
    if any(p.is_symlink() for p in (folder.parent, folder, lock_path, report_path.parent, report_path)):
        raise ValueError("unexpected symlink in receipt paths")
    if not lock_path.is_file() or not report_path.is_file():
        return 0
    with lock_path.open("rb") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return 0
        if not os.path.samestat(os.fstat(lock.fileno()), lock_path.stat()):
            return 0
        paths = sorted(p for p in folder.iterdir() if p != lock_path)
        if not paths or any(p.is_symlink() or not p.is_file() or p.suffix != ".json" for p in paths):
            return 0
        if any(p.stat().st_mtime >= cutoff.timestamp() for p in [report_path, *paths]):
            return 0
        report_text = report_path.read_bytes().decode("utf-8")
        report = json.loads(report_text)
        if not collected_report(item, host, report):
            return 0
        observed = datetime.fromisoformat(report["observed_at"].replace("Z", "+00:00"))
        if observed >= cutoff:
            return 0
        receipts = {}
        submissions = []
        for path in paths:
            key = identifier(path.stem)
            data = path.read_bytes().decode("utf-8")
            record = json.loads(data)
            if (not isinstance(record, dict) or record.get("id") != batch or record.get("attempt") != key
                    or not record.get("ended_at") or type(record.get("exit_code")) is not int):
                return 0
            ended = datetime.fromisoformat(record["ended_at"].replace("Z", "+00:00"))
            if ended >= cutoff or ended > observed + timedelta(seconds=1):
                return 0
            if record.get("mode") == "submit" and record["exit_code"] == 0:
                submissions.append(key)
            receipts[key] = data
        # A submit wrapper can exit while its workload is still running.
        # One batch report cannot establish completion of overlapping submits.
        if len(submissions) > 1 or (submissions and report.get("attempt", submissions[0]) != submissions[0]):
            return 0
        if apply:
            store_receipts(root / "receipts_archive.sqlite3", batch, receipts, report_text)
            if (any(p.read_bytes() != receipts[p.stem].encode() for p in paths)
                    or not collected_report(item, host, report) or report_path.read_bytes() != report_text.encode()):
                raise ValueError("receipt or report changed during archival")
            for path in paths:
                path.unlink()
            if report_path.read_bytes() != report_text.encode():
                raise ValueError("new report during cleanup, preserved report and lock")
            report_path.unlink()
            lock_path.unlink()
        return len(receipts)


def archived_receipt(root, batch, attempt):
    archive = root / "receipts_archive.sqlite3"
    with closing(sqlite3.connect(archive.as_uri() + "?mode=ro", uri=True)) as db:
        row = db.execute("select receipt_json,report_json,archived_at from receipts where batch_id=? and attempt=?",
                         (identifier(batch), identifier(attempt))).fetchone()
    if not row:
        raise ValueError("archived receipt not found")
    return dict(receipt=json.loads(row[0]), report=json.loads(row[1]), archived_at=row[2])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    registering = commands.add_parser("register", help="register an existing or future batch")
    registering.add_argument("manifest")
    reporting = commands.add_parser("report", help="read the unified report")
    reporting.add_argument("batch", nargs="?")
    retention = commands.add_parser("archive-receipts", help="preview or archive old receipts on this execution host")
    retention.add_argument("batch", nargs="*")
    retention.add_argument("--host", required=True, help="this host's registered ledger ID")
    retention.add_argument("--older-than-days", type=int, default=30)
    mode = retention.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true")
    mode.add_argument("--apply", action="store_true")
    lookup = commands.add_parser("archived-receipt", help="read an archived attempt and its batch report locally")
    lookup.add_argument("batch")
    lookup.add_argument("attempt")
    observation = commands.add_parser("observe", help="attach a manual observation or evidence link")
    observation.add_argument("batch")
    observation.add_argument("host")
    observation.add_argument("snapshot")
    closing = commands.add_parser("close", help="mark a stopped or finished batch as resolved and cascade non-live attempts")
    closing.add_argument("batch")
    closing.add_argument("--reason", default="通过 CLI 确认已停止或完成，移出进行中")
    closing.add_argument("--type", dest="resolution_type", choices=("confirmed", "fixed", "dismissed"), default="confirmed")
    closing.add_argument("--scope", default="")
    closing.add_argument("--no-cascade", action="store_true")
    archiving = commands.add_parser("archive", help="archive a batch out of the active view and cascade non-live attempts")
    archiving.add_argument("batch")
    archiving.add_argument("--reason", default="")
    archiving.add_argument("--no-cascade", action="store_true")
    superseding = commands.add_parser("supersede", help="mark an older batch as superseded by a newer registered batch")
    superseding.add_argument("batch")
    superseding.add_argument("successor")
    superseding.add_argument("--reason", default="")
    superseding.add_argument("--no-cascade", action="store_true")
    launch = commands.add_parser("launch", help="register and run a command on a research host")
    launch.add_argument("manifest")
    launch.add_argument("--host", required=True)
    launch.add_argument("--cwd", required=True)
    launch.add_argument("--attempt", default="initial")
    launch.add_argument("--mode", choices=("foreground", "submit"), required=True)
    before, separator, argv = sys.argv[1:], "", []
    if before and before[0] == "launch" and "--" in before:
        index = before.index("--")
        before, separator, argv = before[:index], before[index], before[index+1:]
    args = parser.parse_args(before)
    if args.command == "report":
        stdout = central("report", *([identifier(args.batch)] if args.batch else []))
        print(json.dumps(json.loads(stdout), ensure_ascii=False, indent=2))
    elif args.command == "archive-receipts":
        host = identifier(args.host)
        root = receipt_root()
        batches = set(map(identifier, args.batch))
        if args.older_than_days < 0:
            parser.error("--older-than-days must be non-negative")
        counts = {}
        for item in json.loads(central("report"))["batches"]:
            if (not batches or item["id"] in batches) and host in item["hosts"]:
                counts[item["id"]] = archive_receipts(root, item, host, args.older_than_days, args.apply)
        print(json.dumps(dict(applied=args.apply, receipts=counts)))
    elif args.command == "archived-receipt":
        print(json.dumps(archived_receipt(receipt_root(), args.batch, args.attempt), ensure_ascii=False))
    elif args.command == "register":
        print(json.dumps(register(read_json(args.manifest)), ensure_ascii=False))
    elif args.command == "observe":
        snapshot = read_json(args.snapshot)
        if "observed_at" not in snapshot:
            snapshot["observed_at"] = datetime.now(timezone.utc).isoformat(timespec="microseconds")
        central("observe", identifier(args.batch), identifier(args.host),
                input=json.dumps(snapshot, ensure_ascii=False))
    elif args.command in ("close", "archive", "supersede"):
        batch = identifier(args.batch)
        if args.command == "close":
            scope = identifier(args.scope) if args.scope else ""
            payload = dict(id=batch, scope=scope, action="resolve", resolution_type=args.resolution_type,
                           reason=args.reason, cascade_children=(not args.no_cascade and not scope))
        elif args.command == "archive":
            payload = dict(id=batch, scope="", action="archive", reason=args.reason,
                           cascade_children=not args.no_cascade)
        else:
            successor = identifier(args.successor)
            payload = dict(id=batch, scope="", action="resolve", resolution_type="superseded",
                           successor=successor, reason=args.reason or f"已被 {successor} 替代",
                           cascade_children=not args.no_cascade)
        stdout = central("dispose", input=json.dumps(payload, ensure_ascii=False))
        print(json.dumps(json.loads(stdout), ensure_ascii=False))
    else:
        if not separator or not argv:
            parser.error("launch requires -- followed by an executable and its arguments")
        manifest = read_json(args.manifest)
        host = identifier(args.host)
        attempt = identifier(args.attempt)
        if host not in manifest["hosts"]:
            raise ValueError(f"{host} is not listed in the batch manifest")
        reply = register(manifest)
        print(f"登记成功 {reply['id']} · {host} · {attempt}", flush=True)
        remote = shlex.join(["python3", "-c", RUNNER])
        plan = dict(id=reply["id"], cwd=args.cwd, attempt=attempt, mode=args.mode, argv=argv)
        try:
            subprocess.run([*SSH, host, remote], input=json.dumps(plan, ensure_ascii=False), text=True, check=True)
        except subprocess.CalledProcessError as error:
            if error.returncode == 255:
                sys.exit("SSH 连接中断；先在执行端核对该批次的回执，再决定是否重试。")
            sys.exit(error.returncode)


if __name__ == "__main__":
    try:
        main()
    except (OSError, KeyError, TypeError, ValueError, sqlite3.Error, subprocess.CalledProcessError) as error:
        sys.exit(str(error))
