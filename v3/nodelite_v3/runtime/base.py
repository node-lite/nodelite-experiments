"""Abstract base class for pluggable CoW Sandbox Backends (Rev. 3.1 Section 5)."""

from __future__ import annotations

import abc
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..config import NodeLiteConfig
from ..models import ExecResult, ProfilePlan
from ..resource_graph import ResourceGraph


@dataclass
class SandboxHandle:
    sandbox_id: str
    plan: ProfilePlan
    workspace_dir: Path
    rollout_dir: Path
    home_dir: Path
    mounts: list[Path] = field(default_factory=list)
    attach_ms: float = 0.0
    cleanup_ms: float = 0.0
    extra: dict[str, Any] = field(default_factory=dict)


class SandboxBackend(abc.ABC):
    """Unified interface for PrivilegedOverlay, RootlessBwrap, ThinDocker, and Mock backends."""

    def __init__(self, cfg: NodeLiteConfig, rg: ResourceGraph) -> None:
        self.cfg = cfg
        self.rg = rg

    @abc.abstractmethod
    def start(self, plan: ProfilePlan, bug_patch: str = "", sandbox_id: str = "") -> SandboxHandle:
        """Assemble CoW sandbox atop already-pinned READY nodes and return a live handle."""

    @abc.abstractmethod
    def exec(self, handle: SandboxHandle, cmd: str, timeout: int = 120) -> ExecResult:
        """Execute command inside the isolated sandbox with deterministic env."""

    @abc.abstractmethod
    def cleanup(self, handle: SandboxHandle) -> float:
        """Unmount overlays, delete private upperdir/workdir/workspace; return cleanup_ms."""
