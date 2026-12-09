#!/usr/bin/env python3
"""Register, launch, and inspect tracked research experiments."""
import argparse
import json
from pathlib import Path
import re
import shlex
import subprocess
import sys

SSH = ["ssh", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8"]
CENTRAL = "209"
ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,95}\Z")

RUNNER = '''
import fcntl
import json
import os
import signal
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
if receipt.exists():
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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    registering = commands.add_parser("register", help="register an existing or future batch")
    registering.add_argument("manifest")
    reporting = commands.add_parser("report", help="read the unified report")
    reporting.add_argument("batch", nargs="?")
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
    elif args.command == "register":
        print(json.dumps(register(read_json(args.manifest)), ensure_ascii=False))
    elif args.command == "observe":
        snapshot = read_json(args.snapshot)
        if "observed_at" not in snapshot:
            from datetime import datetime, timezone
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
    except (OSError, KeyError, TypeError, ValueError, subprocess.CalledProcessError) as error:
        sys.exit(str(error))
