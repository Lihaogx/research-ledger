#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."

usage() {
  echo 'Usage: scripts/deploy.sh [--dry-run] [--skip-tests] [--server-only | --collectors-only] [--hosts "58 59 60 247 248"] [--sync-mac-skill]'
}
hosts=(58 59 60 247 248)
mode=all
dry=0
test_first=1
sync_skill=0
while (($#)); do
  case "$1" in
    --dry-run) dry=1 ;;
    --skip-tests) test_first=0 ;;
    --server-only|--collectors-only)
      [[ $mode == all ]] || { usage >&2; exit 2; }
      mode=$1 ;;
    --hosts)
      [[ $# -ge 2 && -n $2 && $2 != *$'\n'* ]] || { usage >&2; exit 2; }
      read -r -a hosts <<< "$2"
      ((${#hosts[@]})) || { usage >&2; exit 2; }
      for host in "${hosts[@]}"; do
        case "$host" in 58|59|60|247|248) ;; *) echo "Invalid collector host: $host" >&2; exit 2 ;; esac
      done
      shift ;;
    --sync-mac-skill) sync_skill=1 ;;
    -h|--help) usage; exit 0 ;;
    *) usage >&2; exit 2 ;;
  esac
  shift
done
central=(ledger.py portfolio.py insights.py ingest.py probe.py inventory_probe.py host_resources.py
         client.py index.html app.js style.css publish-local.sh WORKFLOW.md)
collectors=(probe.py inventory_probe.py host_resources.py)
skills=(
  /Users/yongerg/.codex/skills/autoresearch-execution/scripts/research_ledger.py
  /Users/yongerg/.gemini/config/plugins/codex-research-skills/skills/autoresearch-execution/scripts/research_ledger.py
)
if ((test_first)); then python3 -m unittest; fi
if [[ $mode != --collectors-only ]]; then
  echo "209:/home/lh/research-ledger/ <- ${central[*]}"
  if ((!dry)); then
    rsync -pt --checksum --delay-updates -e 'ssh -o BatchMode=yes' "${central[@]}" 209:/home/lh/research-ledger/
  fi
fi
if [[ $mode != --server-only ]]; then
  for host in "${hosts[@]}"; do
    echo "$host:~/.local/state/research-ledger/ <- ${collectors[*]}"
    if ((!dry)); then
      installer=$(python3 -c 'import pathlib, shlex; print(shlex.join(["python3", "-c", pathlib.Path("scripts/install-collectors.py").read_text()]))')
      python3 -c 'import json, pathlib, sys; json.dump({f:pathlib.Path(f).read_text() for f in sys.argv[1:]}, sys.stdout)' "${collectors[@]}" |
        ssh -T -o BatchMode=yes "$host" "$installer"
    fi
  done
fi
if [[ $mode == all || $sync_skill == 1 ]]; then
  echo "Mac CLI <- client.py (Codex + Antigravity skills, if installed)"
  if ((!dry)); then
    staging=
    cleanup_staging() {
      if [[ -n $staging ]]; then unlink "$staging" || true; fi
    }
    trap cleanup_staging EXIT
    trap 'exit 129' HUP
    trap 'exit 130' INT
    trap 'exit 143' TERM
    for skill in "${skills[@]}"; do
      if [[ -f $skill ]] && ! cmp -s client.py "$skill"; then
        staging=$(mktemp "${skill}.XXXXXXXX")
        install -m 700 client.py "$staging"
        mv -f "$staging" "$skill"
        staging=
      fi
    done
    trap - EXIT HUP INT TERM
  fi
fi
if [[ $mode != --collectors-only ]]; then
  echo '209: restart research-ledger.service and verify ledger.sock /healthz'
  if ((!dry)); then
    ssh -T -o BatchMode=yes 209 'systemctl --user restart research-ledger.service && for i in 1 2 3 4 5 6 7 8 9 10; do
      if test "$(curl -fsS --max-time 3 --unix-socket /home/lh/research-ledger/ledger.sock http://localhost/healthz)" = ok; then exit 0; fi
      sleep 1
    done
    exit 1'
  fi
fi
