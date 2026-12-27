"""Top-level NodeLiteEngine tying together ResourceGraph, CostDB, P2Pipeline & CoW SandboxRuntime."""

from __future__ import annotations

import concurrent.futures
import shutil
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Optional

from .config import NodeLiteConfig
from .costdb import CostDB
from .models import ExecResult, ProfilePlan, TaskRequest
from .pipeline_p2 import CustomBuilderFn, P2Pipeline
from .resource_graph import ResourceGraph
from .runtime.base import SandboxBackend, SandboxHandle
from .runtime.overlay_bwrap import RootlessBwrapBackend
from .runtime.overlay_priv import PrivilegedOverlayBackend, _apply_patch, _copy_reflink, _ensure_git_and_exclude
from .runtime.thin_docker import ThinDockerBackend


class _MockSandboxBackend(SandboxBackend):
    """Lightweight in-memory/directory backend for unit & concurrency tests on non-root hosts."""

    def __init__(self, cfg: NodeLiteConfig, rg: ResourceGraph) -> None:
        super().__init__(cfg, rg)
        self.rollouts_root = cfg.store_root / "rollouts"
        self.rollouts_root.mkdir(parents=True, exist_ok=True)

    def start(self, plan: ProfilePlan, bug_patch: str = "", sandbox_id: str = "") -> SandboxHandle:
        t0 = time.perf_counter()
        sid = sandbox_id or f"mock-{uuid.uuid4().hex[:10]}"
        rdir = self.rollouts_root / sid
        ws = rdir / "ws"
        home = rdir / "home"
        home.mkdir(parents=True, exist_ok=True)
        if plan.source_path.is_dir():
            _copy_reflink(plan.source_path, ws)
        else:
            ws.mkdir(parents=True, exist_ok=True)
        for nid in plan.ordered_node_ids:
            stack = self.rg.get_mount_stack(nid)
            spec = self.rg.get_spec(nid)
            sub = spec.target_subpath or "node_modules"
            base_dir = ws if (spec.is_whole_tree or spec.dep_root == ".") else (ws / spec.dep_root)
            target = ws if (spec.is_whole_tree or sub == ".") else (base_dir / sub)
            target.mkdir(parents=True, exist_ok=True)
            for layer in reversed(stack):
                if layer.is_dir():
                    shutil.copytree(layer, target, symlinks=True, dirs_exist_ok=True)
        _ensure_git_and_exclude(ws)
        if bug_patch:
            _apply_patch(ws, bug_patch)
        return SandboxHandle(
            sandbox_id=sid,
            plan=plan,
            workspace_dir=ws,
            rollout_dir=rdir,
            home_dir=home,
            attach_ms=(time.perf_counter() - t0) * 1000.0,
        )

    def exec(self, handle: SandboxHandle, cmd: str, timeout: int = 120) -> ExecResult:
        import os, subprocess
        t0 = time.perf_counter()
        env = dict(os.environ)
        env.update({"TZ": "UTC", "LC_ALL": "C.UTF-8", "CI": "1", "NO_COLOR": "1", "HOME": str(handle.home_dir)})
        proc = subprocess.run(
            ["sh", "-c", cmd],
            cwd=str(handle.workspace_dir),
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
        )

    def cleanup(self, handle: SandboxHandle) -> float:
        t0 = time.perf_counter()
        shutil.rmtree(handle.rollout_dir, ignore_errors=True)
        handle.cleanup_ms = (time.perf_counter() - t0) * 1000.0
        return handle.cleanup_ms


class NodeLiteEngine:
    """Unified NodeLite V3 engine orchestrating RG, CostDB, P2 and SandboxBackend."""

    def __init__(
        self,
        cfg: NodeLiteConfig,
        custom_builder: Optional[CustomBuilderFn] = None,
        backend: Optional[SandboxBackend] = None,
    ) -> None:
        self.cfg = cfg
        self.cfg.store_root.mkdir(parents=True, exist_ok=True)
        self.rg = ResourceGraph(cfg)
        self.costdb = CostDB(cfg)
        self.p2 = P2Pipeline(cfg, self.rg, self.costdb, custom_builder=custom_builder)
        if backend is not None:
            self.backend = backend
        elif cfg.backend_mode == "overlay_priv":
            self.backend = PrivilegedOverlayBackend(cfg, self.rg)
        elif cfg.backend_mode == "overlay_bwrap":
            self.backend = RootlessBwrapBackend(cfg, self.rg)
        elif cfg.backend_mode == "thin_docker":
            self.backend = ThinDockerBackend(cfg, self.rg)
        else:
            self.backend = _MockSandboxBackend(cfg, self.rg)

        self._lock = threading.RLock()
        self._active_sandboxes: dict[str, SandboxHandle] = {}

    def close(self) -> None:
        # Clean up any active sandboxes before shutting down background workers
        with self._lock:
            sids = list(self._active_sandboxes.keys())
        for sid in sids:
            self.release_sandbox(sid)
        self.p2.close()

    def resolve_profile(
        self,
        profile: dict[str, Any],
        source_dir: Path,
        extra_locks: dict[str, Path] | None = None,
    ) -> ProfilePlan:
        return self.rg.resolve_profile(profile, source_dir, extra_locks=extra_locks)

    def register_window(
        self,
        tasks: list[TaskRequest],
        fg_slots_free: list[float] | None = None,
    ) -> None:
        self.p2.set_visible_window(tasks, fg_slots_free=fg_slots_free)

    def acquire_sandbox(self, plan: ProfilePlan, bug_patch: str = "") -> tuple[SandboxHandle, bool, float]:
        """Ensure all nodes are READY & pinned, start isolated CoW sandbox; returns (handle, cache_hit, wait_ms)."""
        cache_hit, wait_ms = self.p2.ensure_ready_and_pin(plan)
        try:
            handle = self.backend.start(plan, bug_patch=bug_patch)
        except Exception:
            self.p2.release_plan_pins(plan)
            raise
        self.costdb.observe(plan.repo_family, ".", "attach", plan.package_manager, handle.attach_ms)
        with self._lock:
            self._active_sandboxes[handle.sandbox_id] = handle
        return handle, cache_hit, wait_ms

    def exec_in_sandbox(self, handle: SandboxHandle, cmd: str, timeout: int = 120) -> ExecResult:
        res = self.backend.exec(handle, cmd, timeout=timeout)
        self.costdb.observe(handle.plan.repo_family, ".", "test", handle.plan.package_manager, res.wall_ms)
        return res

    def release_sandbox(self, sandbox_id: str) -> float:
        with self._lock:
            handle = self._active_sandboxes.pop(sandbox_id, None)
        if handle is None:
            return 0.0
        try:
            cleanup_ms = self.backend.cleanup(handle)
            self.costdb.observe(handle.plan.repo_family, ".", "cleanup", handle.plan.package_manager, cleanup_ms)
            return cleanup_ms
        finally:
            self.p2.release_plan_pins(handle.plan)

    def run_task_stream(
        self,
        tasks: list[TaskRequest],
        exec_fn: Optional[Callable[[SandboxHandle, TaskRequest], dict[str, Any]]] = None,
        window_size: int = 16,
    ) -> dict[str, Any]:
        """Run a stream of tasks with F = cfg.fg_concurrency foreground slots and P2 visible window."""
        t0 = time.monotonic()
        records: list[dict[str, Any]] = []
        rec_lock = threading.Lock()
        n = len(tasks)
        next_idx = 0
        idx_lock = threading.Lock()

        # Register initial visible window
        if tasks:
            self.register_window(tasks[:window_size])

        def _update_window(cur_i: int) -> None:
            end_i = min(n, cur_i + window_size)
            self.register_window(tasks[cur_i:end_i])

        def _run_one(i: int, task: TaskRequest) -> dict[str, Any]:
            # Wait for arrival release_ts if specified
            if task.release_ts > 0.0:
                target_t = t0 + task.release_ts
                rem = target_t - time.monotonic()
                if rem > 0:
                    time.sleep(rem)

            task_t0 = time.monotonic()
            handle, cache_hit, wait_ms = self.acquire_sandbox(task.plan, bug_patch=task.bug_patch)
            exec_start_s = time.monotonic() - t0
            try:
                if exec_fn is not None:
                    exec_out = exec_fn(handle, task)
                    exec_ms = float(exec_out.get("exec_ms", 0.0))
                elif task.test_cmd:
                    er = self.exec_in_sandbox(handle, task.test_cmd, timeout=240)
                    exec_ms = er.wall_ms
                    exec_out = {"rc": er.rc, "exec_ms": er.wall_ms, "stdout_tail": er.stdout[-300:], "stderr_tail": er.stderr[-300:]}
                else:
                    exec_ms = 0.0
                    exec_out = {"rc": 0, "exec_ms": 0.0}
            finally:
                cleanup_ms = self.release_sandbox(handle.sandbox_id)

            return {
                "idx": i,
                "task_id": task.task_id,
                "profile_id": task.plan.profile_id,
                "repo_family": task.plan.repo_family,
                "commit": task.plan.commit,
                "cache_hit": cache_hit,
                "wait_ms": round(wait_ms, 2),
                "attach_ms": round(handle.attach_ms, 2),
                "exec_ms": round(exec_ms, 2),
                "cleanup_ms": round(cleanup_ms, 2),
                "exec_start_s": round(exec_start_s, 3),
                "total_task_ms": round((time.monotonic() - task_t0) * 1000.0, 2),
                "exec_out": exec_out,
            }

        if self.cfg.fg_concurrency <= 1:
            for i, task in enumerate(tasks):
                _update_window(i)
                rec = _run_one(i, task)
                records.append(rec)
            _update_window(n)
        else:
            def _worker() -> None:
                nonlocal next_idx
                while True:
                    with idx_lock:
                        if next_idx >= n:
                            return
                        i = next_idx
                        next_idx += 1
                        _update_window(i)
                    rec = _run_one(i, tasks[i])
                    with rec_lock:
                        records.append(rec)

            with concurrent.futures.ThreadPoolExecutor(max_workers=self.cfg.fg_concurrency) as pool:
                futs = [pool.submit(_worker) for _ in range(min(self.cfg.fg_concurrency, max(1, n)))]
                for f in futs:
                    f.result()
            records.sort(key=lambda r: r["idx"])

        # Wait briefly for any stray background builds to settle? No — report true foreground wall_s!
        full_wall_s = time.monotonic() - t0
        ttfe_s = min((r["exec_start_s"] for r in records), default=0.0)
        fg_wait_s = sum(r["wait_ms"] for r in records) / 1000.0
        attach_s = sum(r["attach_ms"] for r in records) / 1000.0
        exec_s = sum(r["exec_ms"] for r in records) / 1000.0
        cleanup_s = sum(r["cleanup_ms"] for r in records) / 1000.0

        return {
            "full_wall_s": round(full_wall_s, 3),
            "ttfe_s": round(ttfe_s, 3),
            "fg_wait_s": round(fg_wait_s, 3),
            "attach_s": round(attach_s, 3),
            "exec_s": round(exec_s, 3),
            "cleanup_s": round(cleanup_s, 3),
            "n_tasks": len(records),
            "cache_hits": sum(1 for r in records if r["cache_hit"]),
            "total_builds": self.p2.metrics["total_builds"],
            "incremental_builds": self.p2.metrics["incremental_builds"],
            "compacted_builds": self.p2.metrics["compacted_builds"],
            "fresh_fallbacks": self.p2.metrics["fresh_fallbacks"],
            "single_flight_joins": self.p2.metrics["single_flight_joins"],
            "bg_dispatches": self.p2.metrics["bg_dispatches"],
            "evictions": self.p2.ledger.eviction_count,
            "evicted_bytes_total": self.p2.ledger.evicted_bytes_total,
            "peak_committed_bytes": self.p2.ledger.peak_committed_bytes,
            "final_allocated_bytes": self.rg.total_allocated_bytes(),
            "final_active_pins": self.rg.total_active_pins(),
            "final_reserved_bytes": self.p2.ledger.total_reserved_bytes(),
            "deadlock_breaks_prefetch_cancel": self.p2.ledger.deadlock_breaks_prefetch_cancel,
            "deadlock_breaks_parent_release": self.p2.ledger.deadlock_breaks_parent_release,
            "records": records,
        }
