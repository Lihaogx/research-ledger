#!/usr/bin/env bash
set -eu
if [[ ${CLAUDE_CODE_REMOTE:-} != true && ${CLAUDE_LOCAL_STOP_HOOK:-} != 1 ]]; then
    exit 0
fi
umask 077
cd "$(dirname "$0")/../.."
# Separate sessions and checkouts. A fresh turn starts a new retry budget.
python3 -ISB - 3<&0 <<'PY'
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

try:
    event = json.load(os.fdopen(3))
except ValueError:
    event = {}
key = str(Path.cwd()) + ":" + event.get("session_id", "local")
digest = hashlib.sha256(key.encode()).hexdigest()[:20]
state = Path(tempfile.gettempdir()) / f"claude-stop-{os.getuid()}-{digest}"
state.mkdir(mode=0o700, exist_ok=True)
if state.is_symlink() or state.stat().st_uid != os.getuid():
    sys.exit(0)
tries = state / "tries"
count = 0
if event.get("stop_hook_active") is not False and tries.is_file():
    count = int(tries.read_text())
tries.unlink(missing_ok=True)
if count >= 3:
    sys.exit(0)
result = subprocess.run(["bash", "scripts/check.sh"], stdin=subprocess.DEVNULL,
                        stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
if result.returncode:
    tries.write_text(str(count + 1))
    print(f"scripts/check.sh failed (attempt {count + 1}/3)", file=sys.stderr)
    print(b"\n".join(result.stdout.splitlines()[-60:])[-6000:].decode(errors="replace"),
          file=sys.stderr)
    print("Checks failed")
    sys.exit(2)
PY
