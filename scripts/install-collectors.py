#!/usr/bin/env python3
"""Install one complete collector release from stdin on an execution host."""
import fcntl
import hashlib
import json
import os
from pathlib import Path
import tempfile

FILES = ("probe.py", "inventory_probe.py", "host_resources.py")


def install(root, sources):
    if set(sources) != set(FILES):
        raise ValueError("expected exactly the three collector modules")
    digest = hashlib.sha256()
    for name in FILES:
        compile(sources[name], name, "exec")
        digest.update(sources[name].encode() + b"\0")
    releases = root / ".collector-releases"
    releases.mkdir(parents=True, exist_ok=True)
    release = releases / digest.hexdigest()
    with (releases / "install.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if not release.is_dir():
            with tempfile.TemporaryDirectory(dir=releases) as tmp:
                staged = Path(tmp) / "release"
                staged.mkdir()
                for name in FILES:
                    (staged / name).write_text(sources[name], encoding="utf-8")
                (staged / "probe.py").chmod(0o700)
                staged.rename(release)
        # The stable probe symlink resolves into a directory containing all of
        # its matching imports. A subsequent release switches one pointer.
        links = [(".collector-current", release.relative_to(root))]
        links.extend((name, Path(".collector-current") / name) for name in FILES)
        with tempfile.TemporaryDirectory(dir=root) as tmp:
            for name, target in links:
                dest = root / name
                if dest.is_symlink() and os.readlink(dest) == str(target):
                    continue
                link = Path(tmp) / name
                link.symlink_to(target)
                os.replace(link, dest)


if __name__ == "__main__":
    import sys
    os.umask(0o077)
    install(Path.home() / ".local/state/research-ledger", json.load(sys.stdin))
