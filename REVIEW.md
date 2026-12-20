# Independent review of research-ledger

## Always Important
- A write corrupts the active ledger or replaces a campaign under a duplicate ID.
- A retry or out-of-order observation drops terminal status or a heartbeat.
- A local action affects a running remote job, its files, or its collector.

## Review contract
- Review the diff independently of the implementation summary.
- Trace registration, observation and reporting across retries and transaction boundaries.
- Cite `file:line` as evidence for every claim about behavior.
- Describe the trigger, observable impact and smallest useful regression case.
- If a bug forms a pattern, identify the pattern and all affected sites.
- Skip lockfiles, generated files and checks already enforced by `scripts/check.sh`.
- Label style and naming suggestions `Nit`. Report at most 5 Nits.
- Lead with actionable failures. If none are supported, say so and note untested risks.
