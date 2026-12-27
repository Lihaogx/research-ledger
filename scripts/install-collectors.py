#!/usr/bin/env python3
"""Install one complete collector release from stdin on an execution host."""
import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import tempfile

FILES = ("probe.py", "inventory_probe.py", "host_resources.py")


def recognized_release(path):
    if path.is_symlink() or not path.is_dir() or not re.fullmatch("[0-9a-f]{64}", path.name):
        return False
    if {p.name for p in path.iterdir()} - {*FILES, "__pycache__"}:
        return False
    cache = path / "__pycache__"
    if cache.is_symlink() or (cache.exists() and (not cache.is_dir() or any(
            p.is_symlink() or not p.is_file() or p.suffix != ".pyc" for p in cache.iterdir()))):
        return False
    digest = hashlib.sha256()
    for name in FILES:
        file = path / name
        if file.is_symlink() or not file.is_file():
            return False
        digest.update(file.read_bytes() + b"\0")
    return digest.hexdigest() == path.name


def prune_releases(root, installed, keep):
    releases = root / ".collector-releases"
    current = root / ".collector-current"
    protected = {current.resolve(strict=True), installed.resolve(strict=True)}
    candidates = [p for p in releases.iterdir() if recognized_release(p) and p.resolve() not in protected]
    candidates.sort(key=lambda p: p.stat().st_mtime_ns, reverse=True)
    for path in candidates[max(0, keep - len(protected)):]:
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                continue
            if path.resolve() != current.resolve(strict=True) and recognized_release(path):
                shutil.rmtree(path)
        finally:
            os.close(fd)


def install(root, sources, keep_releases=3):
    if keep_releases < 1:
        raise ValueError("keep-releases must be positive")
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
        if release.is_symlink():
            raise ValueError("unexpected release symlink")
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
        prune_releases(root, release, keep_releases)


if __name__ == "__main__":
    import sys
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--keep-releases", type=int, default=3, help="retain at least this many releases (default 3)")
    args = parser.parse_args()
    install(Path.home() / ".local/state/research-ledger", json.load(sys.stdin), args.keep_releases)
