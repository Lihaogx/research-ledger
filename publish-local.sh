#!/usr/bin/env bash
set -euo pipefail
cd "$HOME/research-ledger"
/usr/bin/python3 probe.py 209 | /usr/bin/python3 ingest.py 209
