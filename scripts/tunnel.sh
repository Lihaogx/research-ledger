#!/usr/bin/env bash
set -euo pipefail
exec /usr/bin/ssh -NT -o BatchMode=yes -o ExitOnForwardFailure=yes \
  -o ServerAliveInterval=30 -o ServerAliveCountMax=3 -o StreamLocalBindUnlink=yes \
  -L 127.0.0.1:18429:/home/lh/research-ledger/ledger.sock 209
