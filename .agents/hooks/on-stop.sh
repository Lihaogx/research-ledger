#!/usr/bin/env bash
set -eu
umask 077
OBSERVE_ONLY="${AGY_STOP_HOOK_OBSERVE_ONLY:-1}"
cd "$(dirname "$0")/../.."
# Keep the event on fd 3. Only the final JSON object goes to stdout.
python3 -ISB - "$OBSERVE_ONLY" 3<&0 <<'PY'
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import time


def check(event):
    root = Path.cwd()
    if event.get("terminationReason") != "NO_TOOL_CALL":
        return {}
    if event.get("cwd") and not Path(event["cwd"]).resolve().is_relative_to(root):
        return {}
    changes = subprocess.check_output(
        ["git", "--no-optional-locks", "status", "--porcelain", "-uall", "--",
         ".", ":(exclude).agents/hooks/**"])
    if not changes:
        return {}

    artifact = event.get("artifactDirectoryPath")
    if artifact:
        scratch = Path(artifact).expanduser() / "scratch"
    else:
        key = str(root) + ":" + event.get("conversationId", "")
        digest = hashlib.sha256(key.encode()).hexdigest()[:20]
        scratch = Path("/tmp") / f"agy-stop-{os.getuid()}-{digest}"
    scratch.mkdir(mode=0o700, parents=True, exist_ok=True)
    if scratch.is_symlink() or scratch.stat().st_uid != os.getuid():
        return {}
    stem = "stop_check_" + root.name
    log = scratch / (stem + ".log")
    tries = scratch / (stem + ".tries")
    if tries.is_symlink() or log.is_symlink():
        return {}
    observe = sys.argv[1] != "0"
    count = 0
    if not observe:
        if event.get("continuationActive") is True and tries.exists():
            count = int(tries.read_text())
        tries.unlink(missing_ok=True)
        if count >= 3:
            return {}

    start = time.monotonic()
    result = subprocess.run(["bash", "scripts/check.sh"], stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    with log.open("ab") as out:
        out.write(result.stdout)
        out.write(f"\n{time.strftime('%FT%T%z')} observe={observe} exit={result.returncode} "
                  f"elapsed={time.monotonic()-start:.2f}s\n".encode())
    if observe or result.returncode == 0:
        return {}
    count += 1
    tries.write_text(str(count))
    tail = b"\n".join(result.stdout.splitlines()[-60:])[-6000:].decode("utf-8", "ignore")
    return {"decision": "continue",
            "reason": f"scripts/check.sh failed (attempt {count}/3):\n{tail}"}


try:
    decision = check(json.load(os.fdopen(3)))
except (OSError, ValueError, TypeError, AttributeError, subprocess.SubprocessError) as exc:
    print(f"Stop hook unavailable: {exc}", file=sys.stderr)
    decision = {}
print(json.dumps(decision))
PY
