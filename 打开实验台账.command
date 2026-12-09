#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"
url=http://127.0.0.1:18429
healthy() { [[ $(curl --noproxy '*' -fsS --max-time 2 "$url/healthz" 2>/dev/null) == ok ]]; }
if ! healthy; then
  service="gui/$(id -u)/com.yonger.research-ledger-tunnel"
  if launchctl print "$service" >/dev/null 2>&1; then
    launchctl kickstart "$service"
  else
    nohup scripts/tunnel.sh </dev/null >/dev/null 2>&1 &
  fi
  for attempt in {1..15}; do healthy && break; sleep 1; done
fi
healthy || { echo "隧道未就绪。请检查 209 的 SSH 连接与台账服务。" >&2; exit 1; }
open "$url/"
