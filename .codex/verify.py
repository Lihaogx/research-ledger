"""Codex UserPromptSubmit + Stop. Only fingerprints and bounded results persist."""
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
MAX_REPAIRS = 2


def git(*args):
    return subprocess.check_output(
        ["git", "--no-optional-locks", "-c", "core.fsmonitor=false", *args],
        cwd=ROOT, timeout=12, stderr=subprocess.DEVNULL)


def snapshot():
    # Include HEAD transitions, index, tracked edits and new files. Never read
    # file contents from the hook (drafts and credentials can be present).
    h = hashlib.sha256(git("rev-parse", "--verify", "HEAD"))
    h.update(git("ls-files", "--stage", "-z"))
    paths = git("ls-files", "-z", "--modified", "--others", "--exclude-standard")
    for raw in sorted(set(paths.split(b"\0")) - {b""}):
        if raw.startswith(b".harness-"):
            continue
        h.update(raw + b"\0")
        try:
            st = (ROOT / os.fsdecode(raw)).lstat()
        except FileNotFoundError:
            h.update(b"absent")
        else:
            h.update(str((st.st_mode, st.st_ino, st.st_size, st.st_mtime_ns,
                          st.st_ctime_ns)).encode())
    return h.hexdigest()


def state_file(event):
    # Separate worktrees and sessions. Overwrite the last turn on a new prompt.
    key = hashlib.sha256(event["session_id"].encode()).hexdigest()
    path = Path(os.fsdecode(git("rev-parse", "--absolute-git-dir").strip())) / "codex-verify"
    path.mkdir(mode=0o700, exist_ok=True)
    if path.is_symlink() or path.stat().st_uid != os.getuid():
        raise ValueError("unsafe state directory")
    return path / (key + ".json")


def save(path, state):
    f = tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False)
    try:
        with f:
            json.dump(state, f, sort_keys=True)
        os.replace(f.name, path)
    finally:
        Path(f.name).unlink(missing_ok=True)


def run_checks():
    deadline = time.monotonic() + 205
    for mode in ([], ["--verify"]):
        # A timeout must also stop descendants of the disposable test runner.
        cmd = ["bash", "scripts/check.sh", *mode]
        with tempfile.TemporaryFile() as out:
            proc = subprocess.Popen(cmd, cwd=ROOT, stdin=subprocess.DEVNULL, stdout=out,
                                    stderr=subprocess.STDOUT, start_new_session=True)
            try:
                rc = proc.wait(timeout=max(1, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                proc.wait()
                return " ".join(cmd) + " timed out"
            if rc:
                out.seek(max(0, out.tell() - 32768))
                # Only pass test identifiers, never free-form output or secrets.
                ids = re.findall(rb"(?m)^(?:FAILED?|ERROR):? ([A-Za-z0-9_./:-]+)", out.read())
                label = ", ".join(x[:100].decode() for x in ids[:3])
                return (" ".join(cmd) + " exited " + str(rc) + " " + label).strip()
    return ""


def main(event):
    if not Path(event["cwd"]).resolve().is_relative_to(ROOT):
        return {}
    path = state_file(event)
    turn = event["turn_id"]
    kind = event["hook_event_name"]
    if kind == "UserPromptSubmit":
        save(path, dict(turn=turn, baseline=snapshot(), attempts=0, result="started"))
        return {}
    if kind != "Stop":
        return {}
    state = json.loads(path.read_text()) if path.is_file() and not path.is_symlink() else {}
    if state.get("turn") != turn:
        return {"systemMessage": "Codex verification unavailable: no matching prompt baseline."}
    current = snapshot()
    if state["attempts"] == 0 and current == state["baseline"]:
        return {}
    if state.get("checked") == current:
        if state["result"] == "passed":
            return {}
        return {"systemMessage": "Checks still failed with no changes. Automatic retry stopped."}
    failure = run_checks()
    if not failure and current != snapshot():
        failure = "Working files changed during verification"
    state.update(checked=current, result="failed" if failure else "passed")
    if not failure:
        save(path, state)
        return {"systemMessage": "Codex verification passed: check and --verify."}
    if state.get("failure") == failure or state["attempts"] >= MAX_REPAIRS:
        save(path, state)
        return {"systemMessage": "Verification failed. Repair limit or repeated failure: " + failure}
    state.update(attempts=state["attempts"] + 1, failure=failure)
    save(path, state)
    return {"decision": "block", "reason":
            f"Codex verification failed ({state['attempts']}/{MAX_REPAIRS}): {failure}. "
            "Diagnose the failing check and correct the implementation in scope. "
            "Do not weaken tests, remove validation, or change permissions. "
            "If blocked, report the failure. Verification runs again on Stop."}


if __name__ == "__main__":
    os.umask(0o077)
    try:
        reply = main(json.load(sys.stdin))
    except (OSError, KeyError, TypeError, ValueError, subprocess.SubprocessError) as exc:
        reply = {"systemMessage": "Codex verification unavailable: " + type(exc).__name__}
    print(json.dumps(reply))
