"""Physical storage accounting for NodeLite V3 (Rev. 3.1).

Strictly distinguishes:
  - logical_bytes:   apparent file byte sum (st_size) — diagnostic only
  - allocated_bytes: true filesystem block allocation (unique inode st_blocks * 512)
  - statvfs_free:    actual filesystem free bytes for drift verification

NEVER uses `du -sb` (apparent size) for cache budgets or F11-E denominators.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class DirUsage:
    allocated_bytes: int
    logical_bytes: int
    n_files: int
    n_unique_inodes: int


def measure_dir_usage(path: Path) -> DirUsage:
    """Walk directory tree and compute true physical block allocation (st_blocks * 512).

    Deduplicates hardlinks by (st_dev, st_ino) just like `du --block-size=1 -s`.
    Does not follow symlinks; counts symlink's own lstat blocks/size.
    """
    path = Path(path)
    if not path.exists() and not path.is_symlink():
        return DirUsage(0, 0, 0, 0)

    seen_inodes: set[tuple[int, int]] = set()
    allocated = 0
    logical = 0
    n_files = 0

    def _account(st: os.stat_result) -> None:
        nonlocal allocated, logical, n_files
        key = (st.st_dev, st.st_ino)
        if key in seen_inodes:
            return
        seen_inodes.add(key)
        # POSIX guarantees st_blocks is always measured in 512-byte units
        allocated += int(st.st_blocks) * 512
        logical += int(st.st_size)
        n_files += 1

    try:
        root_st = os.lstat(path)
    except OSError:
        return DirUsage(0, 0, 0, 0)

    _account(root_st)
    if not os.path.isdir(path) or os.path.islink(path):
        return DirUsage(allocated, logical, n_files, len(seen_inodes))

    stack = [str(path)]
    while stack:
        cur = stack.pop()
        try:
            with os.scandir(cur) as it:
                for entry in it:
                    try:
                        st = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    _account(st)
                    if entry.is_dir(follow_symlinks=False):
                        stack.append(entry.path)
        except OSError:
            continue

    return DirUsage(
        allocated_bytes=allocated,
        logical_bytes=logical,
        n_files=n_files,
        n_unique_inodes=len(seen_inodes),
    )


def measure_paths_usage(paths: list[Path] | tuple[Path, ...]) -> DirUsage:
    """Walk multiple paths with ONE shared (st_dev, st_ino) deduplication set.

    Essential for measuring `layers + layers_extra + staging` without double-counting
    hardlinks across directories, while strictly excluding `rollouts/`, `pm_cache/`,
    and `costdb.sqlite`.
    """
    seen_inodes: set[tuple[int, int]] = set()
    allocated = 0
    logical = 0
    n_files = 0

    def _account(st: os.stat_result) -> None:
        nonlocal allocated, logical, n_files
        key = (st.st_dev, st.st_ino)
        if key in seen_inodes:
            return
        seen_inodes.add(key)
        allocated += int(st.st_blocks) * 512
        logical += int(st.st_size)
        n_files += 1

    for raw in paths:
        path = Path(raw)
        if not path.exists() and not path.is_symlink():
            continue
        try:
            root_st = os.lstat(path)
        except OSError:
            continue
        _account(root_st)
        if not os.path.isdir(path) or os.path.islink(path):
            continue
        stack = [str(path)]
        while stack:
            cur = stack.pop()
            try:
                with os.scandir(cur) as it:
                    for entry in it:
                        try:
                            st = entry.stat(follow_symlinks=False)
                        except OSError:
                            continue
                        _account(st)
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(entry.path)
            except OSError:
                continue

    return DirUsage(
        allocated_bytes=allocated,
        logical_bytes=logical,
        n_files=n_files,
        n_unique_inodes=len(seen_inodes),
    )


def statvfs_free_bytes(path: Path) -> int:
    """Return actual available bytes on the filesystem containing `path`."""
    p = Path(path)
    while not p.exists() and p != p.parent:
        p = p.parent
    st = os.statvfs(p)
    return int(st.f_bavail) * int(st.f_frsize)


def statvfs_used_bytes(path: Path) -> int:
    """Return actual used bytes on the filesystem containing `path`."""
    p = Path(path)
    while not p.exists() and p != p.parent:
        p = p.parent
    st = os.statvfs(p)
    return int(st.f_blocks - st.f_bfree) * int(st.f_frsize)
