---
name: verify
description: Verify research-ledger changes offline with a positive CLI flow and an intentional rejection before handoff.
---

From the repository root, run both commands. Keep the CLI invocations inside the temporary environment created by the script.

```bash
bash scripts/check.sh
bash scripts/check.sh --verify
```

Run the real ledger CLI against a new SQLite database. The script registers demo, queries its title with `ledger.py report demo`, rejects a changed manifest with the same ID, and closes it with `ledger.py dispose` using action `resolve`. Require exit 1 and `already has a different manifest` on the collision, then a resolved record with the original title. For changes to observation handling, also check the reported status after a synthetic heartbeat. Never deploy or run collectors.

Cover the changed path with at least one success and one intentional failure. If the built-in smoke misses it, extend the isolated scenario in the `--verify` branch or use a focused offline regression test. Keep the same clean environment and network guard.

Report the exact commands, actual output excerpts, exit codes and skips. Explain any mismatch, correct the cause within scope and rerun both commands. A crash or parser error cannot satisfy the rejection check.
