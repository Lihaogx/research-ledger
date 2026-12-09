#!/usr/bin/env bash
set -euo pipefail
[[ $(uname -s) == Darwin ]] || { echo "需要 macOS 用户会话。" >&2; exit 1; }
label=com.yonger.research-ledger-tunnel
domain=gui/$(id -u)
plist="$HOME/Library/LaunchAgents/$label.plist"
unload() {
  if launchctl print "$domain/$label" >/dev/null 2>&1; then
    launchctl bootout "$domain/$label"
  fi
}
case "${1:-}" in
  --uninstall) unload; rm -f "$plist"; exit 0 ;;
  '') ;;
  *) echo 'Usage: scripts/install-mac-tunnel.sh [--uninstall]' >&2; exit 2 ;;
esac
umask 077
mkdir -p "$(dirname "$plist")"
staging=$(mktemp "${plist}.XXXXXXXX")
trap 'rm -f "$staging"' EXIT
python3 - "$staging" "$label" "$(cd "$(dirname "$0")" && pwd)/tunnel.sh" <<'PY'
import plistlib
import sys
path, label, tunnel = sys.argv[1:]
with open(path, "wb") as f:
    plistlib.dump(dict(Label=label, ProgramArguments=[tunnel], KeepAlive=True,
                       RunAtLoad=True, ThrottleInterval=10), f)
PY
plutil -lint "$staging" >/dev/null
if ! cmp -s "$staging" "$plist"; then
  unload
  mv -f "$staging" "$plist"
fi
if ! launchctl print "$domain/$label" >/dev/null 2>&1; then
  launchctl bootstrap "$domain" "$plist"
fi
