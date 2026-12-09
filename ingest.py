"""Accept one state snapshot from the SSH key assigned to this source."""
import json
import sys
from contextlib import closing
from ledger import database, encode, now, observe

LIMIT = 12_000_000


def ingest(host, packet):
    errors = packet["errors"]
    if not isinstance(errors, dict) or not isinstance(packet["observations"], dict):
        raise ValueError("invalid snapshot")
    if not isinstance(packet["discoveries"], list):
        raise ValueError("invalid discoveries")
    discoveries = packet["discoveries"][:100]
    with closing(database()) as conn, conn:
        conn.execute("begin immediate")
        resources = packet.get("resources")
        if isinstance(resources, dict):
            conn.execute("insert into host_resources values (?,?) on conflict(host) do update set snapshot=excluded.snapshot",
                         (host, encode(resources)))
        for batch, sample in packet["observations"].items():
            try:
                observe(conn, batch, host, sample)
            except (ValueError, TypeError, KeyError, AttributeError) as error:
                errors[batch] = str(error)
        error_summary = "; ".join(f"{batch}: {error}" for batch, error in errors.items())[:2000]
        old = conn.execute("select discoveries from sources where host=?", (host,)).fetchone()
        ages = {(job.get("cwd"), job.get("program"), job.get("pid")): job.get("started_at")
                for job in json.loads(old["discoveries"])} if old else {}
        timestamp = now()
        for job in discoveries:
            key = (job.get("cwd"), job.get("program"), job.get("pid"))
            job["started_at"] = job.get("started_at") or ages.get(key) or timestamp
        conn.execute("insert into sources values (?,?,?,?) on conflict(host) do update "
                     "set checked=excluded.checked, error=excluded.error, discoveries=excluded.discoveries",
                     (host, timestamp, error_summary or None, encode(discoveries)))
    print("accepted" if not errors else error_summary)


if __name__ == "__main__":
    if len(sys.argv) != 2 or sys.argv[1] not in {"209", "58", "59", "60", "247", "248"}:
        sys.exit("invalid source")
    payload = sys.stdin.buffer.read(LIMIT + 1)
    if len(payload) > LIMIT:
        sys.exit("snapshot exceeds size limit")
    try:
        ingest(sys.argv[1], json.loads(payload))
    except (ValueError, TypeError, KeyError, AttributeError) as error:
        sys.exit(str(error))
