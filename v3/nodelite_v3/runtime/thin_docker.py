"""Thin-Docker Fallback CoW Backend (P2 optional strong-isolation compatibility)."""

from __future__ import annotations

import subprocess
import time

from ..config import NodeLiteConfig
from ..models import ExecResult, ProfilePlan
from ..resource_graph import ResourceGraph
from .base import SandboxHandle
from .overlay_priv import PrivilegedOverlayBackend


class ThinDockerBackend(PrivilegedOverlayBackend):
    """Pre-assembles CoW OverlayFS workspace on host, then bind-mounts into a thin base container."""

    def __init__(self, cfg: NodeLiteConfig, rg: ResourceGraph, base_image: str = "node:18-slim") -> None:
        super().__init__(cfg, rg)
        self.base_image = base_image

    def exec(self, handle: SandboxHandle, cmd: str, timeout: int = 120) -> ExecResult:
        t0 = time.perf_counter()
        image = f"node:{handle.plan.node_version}-slim" if handle.plan.node_version else self.base_image
        argv = [
            "docker",
            "run",
            "--rm",
            "-e",
            "TZ=UTC",
            "-e",
            "LC_ALL=C.UTF-8",
            "-e",
            "CI=1",
            "-e",
            "NO_COLOR=1",
            "-v",
            f"{handle.workspace_dir}:/testbed",
            "-w",
            "/testbed",
            image,
            "sh",
            "-c",
            cmd,
        ]
        try:
            proc = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
            return ExecResult(
                rc=proc.returncode,
                stdout=proc.stdout,
                stderr=proc.stderr,
                wall_ms=(time.perf_counter() - t0) * 1000.0,
                timed_out=False,
            )
        except subprocess.TimeoutExpired as exc:
            out = exc.stdout.decode("utf-8", errors="replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
            err = exc.stderr.decode("utf-8", errors="replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
            return ExecResult(
                rc=124,
                stdout=out,
                stderr=err,
                wall_ms=(time.perf_counter() - t0) * 1000.0,
                timed_out=True,
            )
