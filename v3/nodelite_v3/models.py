"""Core data models and exceptions for NodeLite V3 (Rev. 3.1)."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Optional


class BudgetExceededError(RuntimeError):
    """Raised when a single required object exceeds the entire physical cache budget B_max."""


class IncrementalSpaceTightError(RuntimeError):
    """Internal signal that holding a parent pin prevented reserving space; triggers fresh fallback."""


class NodeKind(str, Enum):
    RUNTIME = "runtime"
    DEP_ROOT = "dep_root"
    BUILD_ARTIFACT = "build_artifact"
    INCREMENTAL_DELTA = "incremental_delta"


class NodeState(str, Enum):
    ABSENT = "absent"
    BUILDING = "building"
    READY = "ready"
    EVICTED = "evicted"


@dataclass(frozen=True)
class ResourceSpec:
    node_id: str                       # kind prefix + SHA-256[:24]
    kind: NodeKind
    repo_family: str                   # e.g. "advplyr/audiobookshelf"
    dep_root: str                      # e.g. ".", "client"
    runtime_key: str                   # includes lang, exact ver, os, arch, libc, abi, pm, pm_ver
    input_fingerprint: str             # full normalized input closure SHA-256
    pm_configs_hash: str               # .npmrc / .yarnrc.yml / etc.
    lifecycle_scripts_hash: str        # preinstall/install/postinstall/prepare + referenced script blobs
    local_deps_hash: str               # workspace / file: / link: local deps
    lockfile_packages: frozenset[str]  # (pkg@ver) set for candidate parent similarity screening
    install_cmd: tuple[str, ...]
    supports_incremental: bool         # conservatively False by default
    required_parent_ids: tuple[str, ...] = ()
    pm_name: str = "npm"
    pm_version: str = ""
    node_version: str = "18"
    language: str = "javascript"
    has_build_step: bool = False
    target_subpath: str = "node_modules"   # mount target relative to dep_root (or "." for whole_tree / artifact)
    is_whole_tree: bool = False
    commit: str = ""
    source_path: Optional[Path] = None
    extra_lockfile_path: Optional[Path] = None
    expected_lockfile_name: Optional[str] = None
    metadata: dict[str, Any] = field(default_factory=dict, hash=False, compare=False)


@dataclass
class ResourceNode:
    spec: ResourceSpec
    state: NodeState = NodeState.ABSENT
    physical_parent_id: Optional[str] = None
    overlay_depth: int = 0             # 0 = flat layer, 1..max_overlay_depth = delta stack
    disk_path: Optional[Path] = None
    logical_bytes: int = 0             # Apparent size (diagnostic ONLY; never for budget/eviction)
    allocated_bytes: int = 0           # Real physical block allocation (st_blocks * 512)
    active_pins: int = 0               # >0 prevents eviction
    prefetch_pin_until: float = 0.0    # Monotonic timestamp; cleared immediately on first consumption
    last_access_ts: float = 0.0        # Monotonic timestamp
    access_count: int = 0
    children_physical: set[str] = field(default_factory=set)
    # GDSF bookkeeping (H-value)
    gdsf_priority: float = 0.0
    last_build_ms: float = 0.0


@dataclass(frozen=True)
class ProfilePlan:
    profile_id: str
    repo_family: str
    commit: str
    source_path: Path
    ordered_node_ids: tuple[str, ...]  # Topologically ordered required nodes
    node_version: str = "18"
    language: str = "javascript"
    python_version: str = "3.10"
    package_manager: str = "npm"
    package_manager_version: str = ""
    test_runner: str = "mocha"
    whole_tree: bool = False
    extra_lockfiles: tuple[tuple[str, Path], ...] = ()


@dataclass(frozen=True)
class TaskRequest:
    task_id: str
    plan: ProfilePlan
    release_ts: float = 0.0            # Monotonic arrival/release offset (s)
    bug_patch: str = ""
    test_cmd: str = ""
    test_files: tuple[str, ...] = ()
    metadata: dict[str, Any] = field(default_factory=dict, hash=False, compare=False)


@dataclass
class ExecResult:
    rc: int
    stdout: str
    stderr: str
    wall_ms: float
    timed_out: bool = False


@dataclass
class BuildOutcome:
    node_id: str
    disk_path: Path
    allocated_bytes: int
    logical_bytes: int
    build_ms: float
    was_incremental: bool = False
    was_compacted: bool = False
    fell_back_to_fresh: bool = False
    physical_parent_id: Optional[str] = None
    overlay_depth: int = 0
    copyup_ratio: float = 0.0
    action_kind: str = "warm_cache_build"
    cache_hit: bool = False
