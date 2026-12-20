#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
umask 077
mode=${1:-check}
case "$mode" in check|--verify) ;; *) echo "Usage: $0 [--verify]" >&2; exit 2 ;; esac
candidates=("$PWD/.venv/bin/python")

py=$(command -v python3)
for candidate in "${candidates[@]}"; do
    if [[ -x "$candidate" ]]; then py=$candidate; break; fi
done

work=$(mktemp -d "$PWD/.harness-XXXXXXXX")
finish() {
    rc=$?
    rm -rf -- "$work"
    if (( rc == 0 )); then echo "research-ledger $mode PASS"
    else echo "research-ledger $mode FAIL ($rc)" >&2; fi
}
trap finish EXIT
mkdir "$work/home"
# Drop inherited credentials, Python startup overrides and user cache paths.
# macOS may accept a nested no-op profile but reject the network restriction.
# Probe both before launching tests. The Python offline guard always runs.
runner=(bash)
profile='(version 1)(allow default)(deny network-outbound (remote ip "*:*"))'
if [[ $(uname) == Darwin ]] &&
    command -v sandbox-exec >/dev/null 2>&1 &&
    sandbox-exec -p '(version 1)(allow default)' /usr/bin/true >/dev/null 2>&1 &&
    sandbox-exec -p "$profile" /usr/bin/true >/dev/null 2>&1; then
    runner=(sandbox-exec -p "$profile" bash)
fi
env -i HOME="$work/home" TMPDIR="$work" PATH="$(dirname "$py"):$PATH" \
    PYTHONDONTWRITEBYTECODE=1 PYTHONNOUSERSITE=1 PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 \
    HF_HUB_OFFLINE=1 LANG=en_US.UTF-8 NO_COLOR=1 \
    "${runner[@]}" -eu -o pipefail -s -- "$py" "$mode" <<'CHECK'
py=$1
mode=$2
# Refuse DNS and Internet traffic even if a test forgets to mock a client.
cat > "$TMPDIR/sitecustomize.py" <<'PY'
import os, socket, sys

def offline(event, args):
    if event in ("socket.getaddrinfo", "socket.gethostbyname", "socket.gethostbyaddr", "socket.getnameinfo") or (
        event in ("socket.connect", "socket.sendto", "socket.sendmsg") and args[0].family != socket.AF_UNIX
    ):
        open(os.path.join(os.path.dirname(__file__), "network-attempt"), "a").close()
        raise PermissionError("offline check")

sys.addaudithook(offline)
PY
export PYTHONPATH="$TMPDIR:$PWD/src"
export RESEARCH_LEDGER_DB="$TMPDIR/ledger.sqlite3"
if [[ $mode == --verify ]]; then
    # Keep optional checkout-local catalogs and host allowlists out of the demo.
    cp ledger.py portfolio.py insights.py ingest.py "$TMPDIR/"
    cd "$TMPDIR"
    manifest='{"id":"demo","project":"fixture","title":"trial","purpose":"verify","task_plan":"local","hosts":["59"]}'
    echo "$manifest" | "$py" ledger.py register
    "$py" ledger.py report demo | "$py" -c 'import json,sys; b=json.load(sys.stdin)["batches"][0]; print(b["id"], b["title"]); assert b["title"]=="trial"'
    rc=0
    echo "${manifest/trial/changed}" | "$py" ledger.py register >"$TMPDIR/rejection" 2>&1 || rc=$?
    grep -F 'already has a different manifest' "$TMPDIR/rejection"
    test "$rc" = 1
    echo '{"id":"demo","action":"resolve","reason":"fixture complete"}' | "$py" ledger.py dispose
    "$py" ledger.py report demo | "$py" -c 'import json,sys; b=json.load(sys.stdin)["batches"][0]; assert b["title"]=="trial" and b["disposition"]["resolved"]; print("resolved", b["id"])'
else
    PYTHONPYCACHEPREFIX="$TMPDIR/cache" "$py" -m py_compile ./*.py scripts/*.py
    "$py" -m unittest discover -s tests -v
fi
if [[ -e "$TMPDIR/network-attempt" ]]; then
    echo "Unexpected network attempt blocked" >&2
    exit 1
fi
CHECK
