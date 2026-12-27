"""Rootless bubblewrap (`bwrap --overlay-src ... --overlay`) CoW Backend for shared GPU clusters."""

from __future__ import annotations

import shutil
import subprocess
import time
import uuid
from pathlib import Path

from ..config import NodeLiteConfig
from ..models import ExecResult, NodeKind, ProfilePlan
from ..resource_graph import ResourceGraph
from .base import SandboxBackend, SandboxHandle
from .overlay_priv import _apply_patch, _copy_reflink, _ensure_git_and_exclude, build_sandbox_env


class RootlessBwrapBackend(SandboxBackend):
    """Unprivileged CoW backend using bubblewrap's native multi-layer `--overlay-src` / `--overlay`."""

    def __init__(self, cfg: NodeLiteConfig, rg: ResourceGraph) -> None:
        super().__init__(cfg, rg)
        self.rollouts_root = cfg.store_root / "rollouts"
        self.rollouts_root.mkdir(parents=True, exist_ok=True)
        self.extra_layers_dir = cfg.store_root / "layers_extra"

    def start(self, plan: ProfilePlan, bug_patch: str = "", sandbox_id: str = "") -> SandboxHandle:
        t0 = time.perf_counter()
        sid = sandbox_id or f"bwrap-{uuid.uuid4().hex[:12]}"
        rdir = self.rollouts_root / sid
        ws = rdir / "ws"
        home = rdir / "home"
        ov_state = rdir / "ov"
        rdir.mkdir(parents=True, exist_ok=True)
        home.mkdir(parents=True, exist_ok=True)

        overlay_specs: list[dict] = []
        if plan.whole_tree:
            ws.mkdir(parents=True, exist_ok=True)
            stack = self.rg.get_mount_stack(plan.ordered_node_ids[0])
            upper = ov_state / "whole/upper"
            work = ov_state / "whole/work"
            upper.mkdir(parents=True, exist_ok=True)
            work.mkdir(parents=True, exist_ok=True)
            overlay_specs.append({"stack": stack, "upper": upper, "work": work, "target": ws})
        else:
            _copy_reflink(plan.source_path, ws)
            for idx, nid in enumerate(plan.ordered_node_ids):
                spec = self.rg.get_spec(nid)
                if spec.kind == NodeKind.DEP_ROOT:
                    stack = self.rg.get_mount_stack(nid)
                    root_dir = ws if spec.dep_root == "." else (ws / spec.dep_root)
                    sub = spec.target_subpath or "node_modules"
                    nm_target = root_dir if sub == "." else (root_dir / sub)
                    nm_target.mkdir(parents=True, exist_ok=True)
                    slug = f"dep_{idx}"
                    upper = ov_state / slug / "upper"
                    work = ov_state / slug / "work"
                    upper.mkdir(parents=True, exist_ok=True)
                    work.mkdir(parents=True, exist_ok=True)
                    overlay_specs.append({"stack": stack, "upper": upper, "work": work, "target": nm_target})
                    extra_dir = self.extra_layers_dir / nid
                    if extra_dir.is_dir():
                        shutil.copytree(extra_dir, ws, symlinks=True, dirs_exist_ok=True)
                elif spec.kind == NodeKind.BUILD_ARTIFACT:
                    node = self.rg.get_node(nid)
                    if node is not None and node.disk_path is not None and node.disk_path.is_dir():
                        shutil.copytree(node.disk_path, ws, symlinks=True, dirs_exist_ok=True)
            _ensure_git_and_exclude(ws)
            if bug_patch:
                _apply_patch(ws, bug_patch)

        attach_ms = (time.perf_counter() - t0) * 1000.0
        return SandboxHandle(
            sandbox_id=sid,
            plan=plan,
            workspace_dir=ws,
            rollout_dir=rdir,
            home_dir=home,
            mounts=[],
            attach_ms=attach_ms,
            extra={"overlay_specs": overlay_specs, "pending_patch": bug_patch if plan.whole_tree else ""},
        )

    def exec(self, handle: SandboxHandle, cmd: str, timeout: int = 120) -> ExecResult:
        t0 = time.perf_counter()
        env = build_sandbox_env(
            handle.plan,
            self.cfg,
            handle.home_dir,
            workspace_dir=handle.workspace_dir,
            effective_ws=handle.workspace_dir,
        )
        argv = [
            "bwrap",
            "--unshare-pid",
            "--die-with-parent",
            "--bind",
            "/",
            "/",
            "--dev",
            "/dev",
            "--proc",
            "/proc",
        ]
        # Note: bwrap takes --overlay-src in bottom-to-top or top-to-bottom order?
        # In bwrap >= 0.9, earlier --overlay-src is UPPER lowerdir (top-most lowerdir first),
        # matching kernel overlayfs `lowerdir=L_top:L_bottom`.
        for ospec in handle.extra.get("overlay_specs", []):
            for layer_path in ospec["stack"]:
                argv.extend(["--overlay-src", str(layer_path)])
            argv.extend(
                [
                    "--overlay",
                    str(ospec["upper"]),
                    str(ospec["work"]),
                    str(ospec["target"]),
                ]
            )
        argv.extend(["--chdir", str(handle.workspace_dir), "sh", "-c", cmd])

        try:
            proc = subprocess.run(
                argv,
                env=env,
                capture_output=True,
                text=True,
                timeout=timeout,
            )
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

    def cleanup(self, handle: SandboxHandle) -> float:
        t0 = time.perf_counter()
        if handle.rollout_dir.exists():
            # Kernel overlayfs inside userns creates 000-mode workdir/work; restore u+rwx before rmtree
            subprocess.run(["chmod", "-R", "u+rwx", str(handle.rollout_dir)], capture_output=True)
            shutil.rmtree(handle.rollout_dir, ignore_errors=True)
        handle.cleanup_ms = (time.perf_counter() - t0) * 1000.0
        return handle.cleanup_ms
