"""Component 3: P2Pipeline — Atomic SpaceLedger, Deadlock Breaker, Single-Flight & Atomic Publish."""

from __future__ import annotations

import concurrent.futures
import json
import os
import shutil
import subprocess
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

from .config import NodeLiteConfig
from .costdb import CostDB
from .models import (
    BudgetExceededError,
    BuildOutcome,
    IncrementalSpaceTightError,
    NodeKind,
    NodeState,
    ProfilePlan,
    ResourceSpec,
    TaskRequest,
)
from .resource_graph import ResourceGraph
from .storage_meter import measure_dir_usage, statvfs_free_bytes


def _default_toolchain_env(spec: ResourceSpec, cfg: NodeLiteConfig, home_dir: Path) -> dict[str, str]:
    env = dict(os.environ)
    for k in ("YARN_NPM_REGISTRY_SERVER", "NPM_CONFIG_REGISTRY", "npm_config_registry", "NODE_PATH", "PYTHONPATH"):
        env.pop(k, None)

    tc = cfg.toolchain_root
    node_map = {
        "18": tc / "node/node-v18.20.8-linux-x64/bin",
        "20": tc / "node/node-v20.19.5-linux-x64/bin",
        "22": tc / "node/node-v22.14.0-linux-x64/bin",
    }
    pm_map = {
        "yarn-classic": tc / "pm/yarn-classic/node_modules/.bin",
        "yarn-berry-3": tc / "pm/yarn-berry-3/node_modules/.bin",
        "yarn-berry-4": tc / "pm/yarn-berry-4/node_modules/.bin",
        "pnpm-9": tc / "pm/pnpm-9/node_modules/.bin",
        "npm-10": tc / "pm/npm-10/node_modules/.bin",
        "bun": tc / "pm/bun/bin",
    }
    major = str(spec.node_version).lstrip("v").split(".")[0]
    path_parts: list[str] = []
    if spec.pm_name == "yarn" or "yarn" in spec.pm_name:
        if spec.pm_version.startswith("4") and pm_map["yarn-berry-4"].is_dir():
            path_parts.append(str(pm_map["yarn-berry-4"]))
        elif (spec.pm_version.startswith("3") or spec.pm_version.startswith("2")) and pm_map["yarn-berry-3"].is_dir():
            path_parts.append(str(pm_map["yarn-berry-3"]))
        elif pm_map["yarn-classic"].is_dir():
            path_parts.append(str(pm_map["yarn-classic"]))
    elif spec.pm_name == "pnpm" and pm_map["pnpm-9"].is_dir():
        path_parts.append(str(pm_map["pnpm-9"]))
    elif spec.pm_name == "bun" and pm_map["bun"].is_dir():
        path_parts.append(str(pm_map["bun"]))

    nb = node_map.get(major, node_map["18"])
    if nb.is_dir():
        path_parts.append(str(nb))
    path_parts.append("/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin")

    cache_root = cfg.pm_cache_root  # type: ignore[assignment]
    home_dir.mkdir(parents=True, exist_ok=True)
    (home_dir / "tmp").mkdir(parents=True, exist_ok=True)
    cache_root.mkdir(parents=True, exist_ok=True)

    env.update(
        {
            "PATH": ":".join(path_parts),
            "HOME": str(home_dir),
            "XDG_CACHE_HOME": str(home_dir / "xdg-cache"),
            "XDG_DATA_HOME": str(home_dir / "xdg-data"),
            "TMPDIR": str(home_dir / "tmp"),
            "npm_config_cache": str(cache_root / "npm"),
            "npm_config_userconfig": "/dev/null",
            "YARN_CACHE_FOLDER": str(cache_root / "yarn"),
            "YARN_ENABLE_GLOBAL_CACHE": "false",
            "PNPM_HOME": str(cache_root / "pnpm"),
            "pnpm_config_store_dir": str(cache_root / "pnpm-store"),
            "BUN_INSTALL_CACHE_DIR": str(cache_root / "bun"),
            "TZ": "UTC",
            "LC_ALL": "C.UTF-8",
            "CI": "1",
            "NO_COLOR": "1",
            "TERM": "dumb",
        }
    )
    return env


def _copy_tree_independent(src: Path, dst: Path) -> None:
    """Copy a directory tree ensuring physically independent blocks (no cross-layer reflink)."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    res = subprocess.run(
        ["cp", "-a", "--reflink=never", str(src), str(dst)],
        capture_output=True,
        text=True,
    )
    if res.returncode != 0:
        # macOS / non-GNU cp fallback
        shutil.copytree(src, dst, symlinks=True, dirs_exist_ok=True)


def _copy_tree_reflink(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    res = subprocess.run(
        ["cp", "-a", "--reflink=auto", str(src), str(dst)],
        capture_output=True,
        text=True,
    )
    if res.returncode != 0:
        shutil.copytree(src, dst, symlinks=True, dirs_exist_ok=True)


def _parse_pnpm_lock_direct_versions(lock_file: Path) -> dict[str, dict[str, str]]:
    """Parse importer -> {pkg_name: expected_version} from pnpm-lock.yaml (v6/v9 format)."""
    result: dict[str, dict[str, str]] = {}
    if not lock_file.is_file():
        return result
    try:
        lines = lock_file.read_text(encoding="utf-8", errors="replace").splitlines()
    except Exception:
        return result
    in_importers = False
    cur_imp: str | None = None
    in_dep_sec = False
    cur_pkg: str | None = None
    for ln in lines:
        if not ln or ln.lstrip().startswith("#"):
            continue
        indent = len(ln) - len(ln.lstrip(" "))
        stripped = ln.strip()
        if indent == 0:
            in_importers = (stripped == "importers:")
            cur_imp = None
            in_dep_sec = False
            cur_pkg = None
            continue
        if not in_importers:
            continue
        if indent == 2 and stripped.endswith(":"):
            cur_imp = stripped[:-1].strip("'\"")
            result.setdefault(cur_imp, {})
            in_dep_sec = False
            cur_pkg = None
        elif cur_imp is not None and indent == 4 and stripped.endswith(":"):
            sec = stripped[:-1].strip("'\"")
            in_dep_sec = sec in ("dependencies", "devDependencies", "optionalDependencies")
            cur_pkg = None
        elif cur_imp is not None and in_dep_sec:
            if indent == 6 and stripped.endswith(":"):
                cur_pkg = stripped[:-1].strip("'\"")
            elif indent == 6 and ":" in stripped:
                # pnpm v6 inline style: pkg: 1.2.3
                k, v = stripped.split(":", 1)
                k = k.strip("'\" ")
                v = v.strip("'\" ")
                if k and v and not v.startswith(("link:", "workspace:", "file:")):
                    v_clean = v.split("(")[0].strip()
                    if v_clean and v_clean[0].isdigit():
                        result[cur_imp][k] = v_clean
                cur_pkg = None
            elif cur_pkg is not None and indent == 8 and stripped.startswith("version:"):
                v = stripped.split(":", 1)[1].strip().strip("'\"")
                if v and not v.startswith(("link:", "workspace:", "file:")):
                    v_clean = v.split("(")[0].strip()
                    if v_clean and v_clean[0].isdigit():
                        result[cur_imp][cur_pkg] = v_clean
    return result


def _validate_merged_node_modules(
    merged_nm: Path,
    spec: ResourceSpec,
    ws_root_dir: Path | None = None,
) -> tuple[bool, str]:
    """Validate merged node_modules view against target Commit B lockfile (Rev. 3.1 Section 2.4).

    Checks:
      1. node_modules exists and is non-empty (when lockfile has packages).
      2. For package-lock.json v2/v3: exact package versions on disk + zero orphan packages.
      3. For pnpm: .modules.yaml presence, zero broken symlinks in root & workspace node_modules,
         all root & workspace direct dependencies resolve cleanly, and pnpm-lock.yaml importer
         versions match resolved package.json versions on disk.
      4. For yarn/other: all declared direct dependencies in package.json exist cleanly with no broken symlinks.
    """
    if not merged_nm.is_dir():
        return False, "merged_node_modules_missing"

    src_root = spec.source_path
    if src_root is None:
        return True, "ok_no_source"
    root_dir = ws_root_dir if ws_root_dir is not None else (src_root if spec.dep_root == "." else (src_root / spec.dep_root))
    lock_file = spec.extra_lockfile_path if spec.extra_lockfile_path else (root_dir / "package-lock.json")
    if lock_file is not None and lock_file.is_file() and lock_file.name == "package-lock.json":
        try:
            lock_data = json.loads(lock_file.read_text(encoding="utf-8", errors="replace"))
        except Exception as e:
            return False, f"lockfile_parse_error:{e}"
        pkgs = lock_data.get("packages")
        if isinstance(pkgs, dict):
            expected_paths: dict[str, str] = {}
            for k, v in pkgs.items():
                if not k or not k.startswith("node_modules/") or not isinstance(v, dict):
                    continue
                if v.get("optional"):
                    continue
                ver = v.get("version")
                if ver:
                    rel = k[len("node_modules/"):]
                    expected_paths[rel] = str(ver)

            # Check every expected package has exact version on disk
            for rel, exp_ver in expected_paths.items():
                pj = merged_nm / rel / "package.json"
                if not pj.is_file():
                    return False, f"missing_pkg:{rel}@{exp_ver}"
                try:
                    actual_ver = json.loads(pj.read_text(encoding="utf-8", errors="replace")).get("version")
                except Exception:
                    return False, f"corrupt_pkg_json:{rel}"
                if actual_ver != exp_ver:
                    return False, f"version_mismatch:{rel}:expected={exp_ver},actual={actual_ver}"

            # Check no orphan top-level packages remain from parent
            expected_top = {rel.split("/node_modules/")[0] for rel in expected_paths}
            for entry in merged_nm.iterdir():
                name = entry.name
                if name.startswith("."):
                    continue
                if name.startswith("@") and entry.is_dir():
                    for sub in entry.iterdir():
                        scoped = f"{name}/{sub.name}"
                        if scoped not in expected_top and not any(k.startswith(f"node_modules/{scoped}") for k in pkgs):
                            return False, f"orphan_pkg:{scoped}"
                else:
                    if name not in expected_top and f"node_modules/{name}" not in pkgs:
                        return False, f"orphan_pkg:{name}"
            return True, "ok_lockfile_v2_verified"

    def _check_broken_symlinks_in_nm(nm_dir: Path) -> tuple[bool, str]:
        if not nm_dir.is_dir():
            return True, "ok"
        for entry in nm_dir.iterdir():
            name = entry.name
            if name == ".bin":
                if entry.is_dir():
                    for b in entry.iterdir():
                        if b.is_symlink() and not b.exists():
                            return False, f"broken_bin_symlink:{b}"
                continue
            if name.startswith("."):
                continue
            if name.startswith("@") and entry.is_dir() and not entry.is_symlink():
                for sub in entry.iterdir():
                    if sub.is_symlink() and not sub.exists():
                        return False, f"broken_symlink:{nm_dir}/{name}/{sub.name}"
            else:
                if entry.is_symlink() and not entry.exists():
                    return False, f"broken_symlink:{nm_dir}/{name}"
        return True, "ok"

    # Strict pnpm merged-view validation (including workspace sub-packages & pnpm-lock.yaml versions)
    if spec.pm_name == "pnpm":
        if not (merged_nm / ".modules.yaml").is_file():
            return False, "pnpm_modules_yaml_missing"
        ok_sym, sym_reason = _check_broken_symlinks_in_nm(merged_nm)
        if not ok_sym:
            return False, sym_reason

        pnpm_lock = root_dir / "pnpm-lock.yaml"
        imp_versions = _parse_pnpm_lock_direct_versions(pnpm_lock) if pnpm_lock.is_file() else {}

        # Validate root and every workspace importer
        importers_to_check: list[tuple[str, Path, Path]] = [(".", root_dir, merged_nm)]
        for imp_rel in sorted(imp_versions.keys()):
            if imp_rel == ".":
                continue
            imp_dir = root_dir / imp_rel
            if imp_dir.is_dir() and (imp_dir / "package.json").is_file():
                importers_to_check.append((imp_rel, imp_dir, imp_dir / "node_modules"))

        for imp_rel, imp_dir, imp_nm in importers_to_check:
            ok_s, r_s = _check_broken_symlinks_in_nm(imp_nm)
            if not ok_s:
                return False, r_s
            pj_f = imp_dir / "package.json"
            if pj_f.is_file():
                try:
                    pdata = json.loads(pj_f.read_text(encoding="utf-8", errors="replace"))
                    direct = {}
                    for sec in ("dependencies", "devDependencies"):
                        for k, v in (pdata.get(sec) or {}).items():
                            direct[k] = str(v)
                    for pkg, req_spec in direct.items():
                        pkg_dir = imp_nm / pkg
                        if not pkg_dir.exists():
                            # Workspace sub-packages may hoist to root merged_nm
                            if not (merged_nm / pkg).exists():
                                return False, f"pnpm_missing_direct:{imp_rel}:{pkg}"
                            pkg_dir = merged_nm / pkg
                        if pkg_dir.is_symlink() and not pkg_dir.exists():
                            return False, f"pnpm_broken_direct:{imp_rel}:{pkg}"
                        pkg_pj = pkg_dir / "package.json"
                        if not pkg_pj.is_file():
                            return False, f"pnpm_missing_pkg_json:{imp_rel}:{pkg}"
                        exp_v = imp_versions.get(imp_rel, {}).get(pkg)
                        if exp_v and not req_spec.startswith(("workspace:", "link:", "file:")):
                            try:
                                act_v = str(json.loads(pkg_pj.read_text(encoding="utf-8", errors="replace")).get("version", ""))
                            except Exception:
                                return False, f"pnpm_corrupt_pkg_json:{imp_rel}:{pkg}"
                            if act_v != exp_v:
                                return False, f"pnpm_version_mismatch:{imp_rel}:{pkg}:expected={exp_v},actual={act_v}"
                except Exception as e:
                    return False, f"pnpm_manifest_check_error:{imp_rel}:{e}"
        return True, "ok_pnpm_verified"

    # For yarn/other: verify no broken symlinks and all declared direct dependencies in package.json exist cleanly
    ok_sym, sym_reason = _check_broken_symlinks_in_nm(merged_nm)
    if not ok_sym:
        return False, sym_reason
    pj_root = root_dir / "package.json"
    if pj_root.is_file():
        try:
            pdata = json.loads(pj_root.read_text(encoding="utf-8", errors="replace"))
            direct = set((pdata.get("dependencies") or {}).keys()) | set((pdata.get("devDependencies") or {}).keys())
            for pkg in direct:
                if not (merged_nm / pkg).exists():
                    return False, f"missing_direct_dep:{pkg}"
        except Exception as e:
            return False, f"manifest_check_error:{e}"
    return True, "ok_direct_verified"


@dataclass
class _InflightBuild:
    node_id: str
    future: concurrent.futures.Future
    is_foreground: bool
    started_ts: float
    est_ready_ts: float
    cancel_event: threading.Event = field(default_factory=threading.Event)
    tx_id: str = ""


class SpaceLedger:
    """Atomic physical storage budget ledger with 4-step deadlock breaker (Rev. 3.1 Section 4.2)."""

    def __init__(self, cfg: NodeLiteConfig, rg: ResourceGraph, costdb: CostDB) -> None:
        self.cfg = cfg
        self.rg = rg
        self.costdb = costdb
        self.lock = threading.RLock()
        self.cond = threading.Condition(self.lock)
        self.reservations: dict[str, int] = {}
        self.peak_committed_bytes: int = 0
        self.eviction_count: int = 0
        self.evicted_bytes_total: int = 0
        self.deadlock_breaks_prefetch_cancel: int = 0
        self.deadlock_breaks_parent_release: int = 0
        self.lock_wait_s: float = 0.0
        self.statvfs_checks: list[dict] = []

    def total_reserved_bytes(self) -> int:
        with self.lock:
            return sum(self.reservations.values())

    def committed_bytes(self) -> int:
        with self.lock:
            return self.rg.total_allocated_bytes() + sum(self.reservations.values())

    def release_reservation(self, tx_id: str) -> None:
        with self.lock:
            self.reservations.pop(tx_id, None)
            self.cond.notify_all()

    def notify_space_changed(self) -> None:
        with self.lock:
            self.cond.notify_all()

    def _update_peak_locked(self) -> None:
        c = self.rg.total_allocated_bytes() + sum(self.reservations.values())
        if c > self.peak_committed_bytes:
            self.peak_committed_bytes = c

    def reserve_and_evict(
        self,
        tx_id: str,
        est_bytes: int,
        is_foreground: bool,
        has_pinned_parent: bool,
        get_window_fn: Callable[[], list[TaskRequest]],
        get_slots_fn: Callable[[], tuple[list[float], list[float], dict[str, float]]],
        cancel_bg_prefetches_fn: Callable[[], int],
    ) -> None:
        """Atomically evict (if needed) and reserve `est_bytes` without exceeding B_max.

        Implements the exact 4-step deadlock breaker from Rev. 3.1 Section 4.2.
        """
        budget = self.cfg.cache_budget_bytes
        if est_bytes > budget:
            raise BudgetExceededError(
                f"Single build reservation {est_bytes} bytes exceeds cache_budget_bytes={budget}"
            )

        deadline = time.monotonic() + self.cfg.space_wait_timeout_s
        headroom = int(budget * self.cfg.eviction_headroom_frac)
        target_cap = max(est_bytes, budget - headroom)

        while True:
            paths_to_delete: list[Path] = []
            # Snapshot window & slots OUTSIDE ledger.lock to guarantee zero lock-order inversion with P2._lock!
            win_snap = get_window_fn()
            fg_free, bg_free, inflight_ts = get_slots_fn()
            lw_t0 = time.perf_counter()
            with self.lock:
                self.lock_wait_s += time.perf_counter() - lw_t0
                used = self.rg.total_allocated_bytes()
                reserved = sum(self.reservations.values())
                if used + reserved + est_bytes <= budget:
                    self.reservations[tx_id] = int(est_bytes)
                    self._update_peak_locked()
                    return

                # Transactional all-or-nothing feasibility pre-check (can be toggled off for Exp. 3 negative ablation):
                # Never wipe out valuable unpinned cache entries (e.g. 13MB/80s BUILD_ARTIFACTs)
                # for a reservation that STILL cannot fit even if every unpinned candidate were evicted!
                precheck_infeasible = False
                if self.cfg.transactional_evict_precheck:
                    all_cands = self.rg.enumerate_evictable_candidates()
                    max_reclaim_union: set[str] = set()
                    for cs in all_cands:
                        max_reclaim_union.update(cs)
                    max_reclaim_bytes = self.rg.reclaimable_bytes(max_reclaim_union) if max_reclaim_union else 0
                    precheck_infeasible = (used - max_reclaim_bytes) + reserved + est_bytes > budget

                if precheck_infeasible:
                    need_retry = True
                else:
                    # Evict incrementally via CostDB until target_cap / budget is satisfied
                    while used + reserved + est_bytes > target_cap:
                        victim_set = self.costdb.select_eviction_set(
                            rg=self.rg,
                            window_tasks=win_snap,
                            fg_slots_free=fg_free,
                            bg_slots_free=bg_free,
                            inflight_ready_ts=inflight_ts,
                        )
                        if not victim_set:
                            break
                        reclaim = self.rg.reclaimable_bytes(victim_set)
                        deleted = self.rg.mark_evicted(victim_set)
                        paths_to_delete.extend(deleted)
                        self.eviction_count += len(victim_set)
                        self.evicted_bytes_total += reclaim
                        used = self.rg.total_allocated_bytes()
                        reserved = sum(self.reservations.values())
                        if used + reserved + est_bytes <= budget:
                            break

                    if used + reserved + est_bytes <= budget:
                        self.reservations[tx_id] = int(est_bytes)
                        self._update_peak_locked()
                        need_retry = False
                    else:
                        need_retry = True

            # Unlink evicted directories outside the lock (record statvfs calibration)
            if paths_to_delete:
                free_before = statvfs_free_bytes(self.cfg.store_root)
                for p in paths_to_delete:
                    shutil.rmtree(p, ignore_errors=True)
                    extra_p = self.cfg.store_root / "layers_extra" / p.name
                    if extra_p.exists():
                        shutil.rmtree(extra_p, ignore_errors=True)
                free_after = statvfs_free_bytes(self.cfg.store_root)
                with self.lock:
                    self.statvfs_checks.append(
                        {
                            "n_dirs": len(paths_to_delete),
                            "free_delta_bytes": free_after - free_before,
                        }
                    )
                    self.cond.notify_all()

            if not need_retry:
                return

            # --- 4-Step Deadlock Breaker (Rev. 3.1 Section 4.2) ---
            # Step 1: If foreground (or any blocked builder), cancel non-critical background prefetches
            # and clear expired/non-critical prefetch pins
            n_cancelled = 0
            if is_foreground:
                n_cancelled = cancel_bg_prefetches_fn()
                n_cleared = self.rg.clear_all_prefetch_pins()
                if n_cancelled > 0 or n_cleared > 0:
                    with self.lock:
                        self.deadlock_breaks_prefetch_cancel += 1
                    continue

            # Step 2: If holding a parent pin for incremental build, release parent pin and retry fresh!
            if has_pinned_parent:
                with self.lock:
                    self.deadlock_breaks_parent_release += 1
                raise IncrementalSpaceTightError(
                    "Pinned parent prevents fitting incremental build within B_max; falling back fresh"
                )

            # Step 3: Single object > budget already checked above.
            # If this is a background prefetch and no space can be freed right now, don't block foreground!
            if not is_foreground:
                raise IncrementalSpaceTightError("Background prefetch deferred due to tight active pins")

            # Step 4: Wait on condvar with timeout for concurrent active foreground pins/builds to finish
            with self.lock:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    raise TimeoutError(
                        f"SpaceLedger timed out after {self.cfg.space_wait_timeout_s}s waiting for {est_bytes} bytes "
                        f"(used={self.rg.total_allocated_bytes()}, reserved={sum(self.reservations.values())}, budget={budget})"
                    )
                self.cond.wait(timeout=min(0.25, rem))


# Type alias for pluggable node builder (supports real JS/TS execution AND fast test mocks)
CustomBuilderFn = Callable[
    [ResourceSpec, Path, list[Path], bool, threading.Event],
    tuple[Path, bool],  # (artifact_dir_to_publish, validation_passed)
]


class P2Pipeline:
    """Bounded P2 background pipeline with Single-Flight, SpaceLedger, Incremental OverlayFS & Atomic Publish."""

    def __init__(
        self,
        cfg: NodeLiteConfig,
        rg: ResourceGraph,
        costdb: CostDB,
        custom_builder: Optional[CustomBuilderFn] = None,
    ) -> None:
        self.cfg = cfg
        self.rg = rg
        self.costdb = costdb
        self.custom_builder = custom_builder
        self.ledger = SpaceLedger(cfg, rg, costdb)

        self.layers_dir = cfg.store_root / "layers"
        self.extra_layers_dir = cfg.store_root / "layers_extra"
        self.staging_dir = cfg.store_root / "staging"
        self.layers_dir.mkdir(parents=True, exist_ok=True)
        self.extra_layers_dir.mkdir(parents=True, exist_ok=True)
        self.staging_dir.mkdir(parents=True, exist_ok=True)

        self._lock = threading.RLock()
        self._inflight: dict[str, _InflightBuild] = {}
        self._window_tasks: list[TaskRequest] = []
        self._fg_slots_free: list[float] = [time.monotonic()] * max(1, cfg.fg_concurrency)
        self._bg_worker_count = cfg.bg_workers if cfg.enable_p2 else 0
        self._bg_pool: Optional[concurrent.futures.ThreadPoolExecutor] = (
            concurrent.futures.ThreadPoolExecutor(
                max_workers=self._bg_worker_count,
                thread_name_prefix="nodelite-p2-bg",
            )
            if self._bg_worker_count > 0
            else None
        )
        self._bg_active_futures: set[concurrent.futures.Future] = set()
        self._closed = False

        # Metrics
        self.metrics = {
            "total_builds": 0,
            "incremental_builds": 0,
            "compacted_builds": 0,
            "fresh_fallbacks": 0,
            "cache_hits": 0,
            "single_flight_joins": 0,
            "bg_dispatches": 0,
            "build_ms_sum": 0.0,
        }

    def close(self) -> None:
        self._closed = True
        if self._bg_pool is not None:
            self._bg_pool.shutdown(wait=True, cancel_futures=True)

    def set_visible_window(
        self,
        tasks: list[TaskRequest],
        fg_slots_free: list[float] | None = None,
    ) -> None:
        with self._lock:
            self._window_tasks = list(tasks)
            if fg_slots_free is not None:
                self._fg_slots_free = list(fg_slots_free)
        self.maybe_dispatch_background()

    def _get_window(self) -> list[TaskRequest]:
        with self._lock:
            return list(self._window_tasks)

    def _get_slots_and_inflight(self) -> tuple[list[float], list[float], dict[str, float]]:
        now = time.monotonic()
        with self._lock:
            fg = [max(now, x) for x in self._fg_slots_free]
            inflight_ts = {nid: max(now, ib.est_ready_ts) for nid, ib in self._inflight.items()}
            # Approximate bg_slots_free from currently active background inflight builds
            bg_busy = sorted(
                max(now, ib.est_ready_ts)
                for ib in self._inflight.values()
                if not ib.is_foreground
            )
            k = self._bg_worker_count
            if k <= 0:
                bg = []
            elif len(bg_busy) >= k:
                bg = bg_busy[:k]
            else:
                bg = [now] * (k - len(bg_busy)) + bg_busy
            return fg, bg, inflight_ts

    def _cancel_bg_prefetches(self) -> int:
        cancelled = 0
        with self._lock:
            for ib in self._inflight.values():
                if not ib.is_foreground and not ib.cancel_event.is_set():
                    ib.cancel_event.set()
                    cancelled += 1
        return cancelled

    def maybe_dispatch_background(self) -> None:
        """Fill idle background P2 worker slots using CostDB Decision C.

        Strict lock hygiene: NEVER calls ledger.lock while holding self._lock (prevents AB-BA deadlock).
        """
        if self._closed or self._bg_pool is None or not self.cfg.enable_p2:
            return
        while True:
            # Read budget pressure OUTSIDE self._lock!
            used_plus_res = self.rg.total_allocated_bytes() + self.ledger.total_reserved_bytes()
            tight_cache = used_plus_res >= int(0.85 * self.cfg.cache_budget_bytes)

            with self._lock:
                self._bg_active_futures = {f for f in self._bg_active_futures if not f.done()}
                if len(self._bg_active_futures) >= self._bg_worker_count:
                    return
                if tight_cache:
                    now = time.monotonic()
                    prefetched_ahead = sum(
                        1
                        for n in self.rg.nodes.values()
                        if n.state == NodeState.READY and n.prefetch_pin_until > now
                    ) + sum(1 for ib in self._inflight.values() if not ib.is_foreground)
                    if prefetched_ahead >= max(self._bg_worker_count, 2):
                        return
                fg, bg, inflight_ts = self._get_slots_and_inflight()
                win = list(self._window_tasks)

            # Compute CostDB dispatch decision OUTSIDE self._lock (zero contention while simulating!)
            next_nid = self.costdb.select_next_bg_action(
                rg=self.rg,
                window_tasks=win,
                inflight_ready_ts=inflight_ts,
                fg_slots_free=fg,
                bg_slots_free=bg,
                budget_tight=tight_cache,
            )
            if next_nid is None:
                return

            with self._lock:
                self._bg_active_futures = {f for f in self._bg_active_futures if not f.done()}
                if len(self._bg_active_futures) >= self._bg_worker_count:
                    return
                if next_nid in self._inflight:
                    return
                node_chk = self.rg.get_node(next_nid)
                if node_chk is None or node_chk.state == NodeState.READY:
                    continue
                spec = node_chk.spec
                est_s = self.costdb.predict_fresh_ms(spec) / 1000.0
                cancel_ev = threading.Event()
                tx_id = f"bg-{next_nid[:10]}-{uuid.uuid4().hex[:6]}"
                fut = self._bg_pool.submit(
                    self._execute_build_single,
                    next_nid,
                    False,
                    cancel_ev,
                    tx_id,
                )
                ib = _InflightBuild(
                    node_id=next_nid,
                    future=fut,
                    is_foreground=False,
                    started_ts=time.monotonic(),
                    est_ready_ts=time.monotonic() + est_s,
                    cancel_event=cancel_ev,
                    tx_id=tx_id,
                )
                self._inflight[next_nid] = ib
                self._bg_active_futures.add(fut)
                self.metrics["bg_dispatches"] += 1
                fut.add_done_callback(lambda f, nid=next_nid: self._on_bg_done(nid, f))

    def _on_bg_done(self, node_id: str, fut: concurrent.futures.Future) -> None:
        with self._lock:
            self._inflight.pop(node_id, None)
        self.ledger.notify_space_changed()
        # Do NOT spin-loop retry if background prefetch deferred due to tight space;
        # release_plan_pins() will wake background dispatch as soon as pins clear!
        deferred = False
        try:
            exc = fut.exception(timeout=0)
            if isinstance(exc, (IncrementalSpaceTightError, BudgetExceededError)):
                deferred = True
        except Exception:
            deferred = True
        if not self._closed and not deferred:
            self.maybe_dispatch_background()

    def ensure_ready_and_pin(self, plan: ProfilePlan) -> tuple[bool, float]:
        """Atomically ensure all nodes in `plan.ordered_node_ids` are READY and active-pinned.

        Returns (was_full_cache_hit, wait_ms).
        """
        t0 = time.perf_counter()
        nids = list(plan.ordered_node_ids)
        for nid in nids:
            self.costdb.observe_request(self.rg.get_spec(nid))

        # Fast path: atomic check-ready + pin
        ok, missing = self.rg.acquire_or_pin_ready(nids)
        if ok:
            for nid in nids:
                self.costdb.update_gdsf_on_access(self.rg, nid)
            with self._lock:
                self.metrics["cache_hits"] += 1
            return True, (time.perf_counter() - t0) * 1000.0

        # Build or join Single-Flight for missing nodes in topological order;
        # pin each node as soon as it becomes ready so it cannot be evicted while siblings build!
        pinned_so_far: list[str] = []
        try:
            for nid in nids:
                while True:
                    ok_one, _ = self.rg.acquire_or_pin_ready([nid])
                    if ok_one:
                        pinned_so_far.append(nid)
                        self.costdb.update_gdsf_on_access(self.rg, nid)
                        break

                    # Check if already inflight (Single-Flight)
                    fut_to_wait: Optional[concurrent.futures.Future] = None
                    need_run_inline = False
                    cancel_ev = threading.Event()
                    tx_id = f"fg-{nid[:10]}-{uuid.uuid4().hex[:6]}"
                    with self._lock:
                        ib = self._inflight.get(nid)
                        if ib is not None and not ib.future.done():
                            # Promote to foreground priority so deadlock breaker won't cancel it!
                            ib.is_foreground = True
                            fut_to_wait = ib.future
                            self.metrics["single_flight_joins"] += 1
                        else:
                            # Claim Single-Flight slot for foreground inline build
                            fut_inline: concurrent.futures.Future = concurrent.futures.Future()
                            spec = self.rg.get_spec(nid)
                            est_s = self.costdb.predict_fresh_ms(spec) / 1000.0
                            self._inflight[nid] = _InflightBuild(
                                node_id=nid,
                                future=fut_inline,
                                is_foreground=True,
                                started_ts=time.monotonic(),
                                est_ready_ts=time.monotonic() + est_s,
                                cancel_event=cancel_ev,
                                tx_id=tx_id,
                            )
                            need_run_inline = True

                    if fut_to_wait is not None:
                        try:
                            fut_to_wait.result()
                        except IncrementalSpaceTightError:
                            # Background prefetch was cancelled/deferred; loop and retry as foreground
                            continue
                        except Exception:
                            # If cancelled bg prefetch failed, loop and rebuild cleanly as foreground
                            if ib is not None and ib.cancel_event.is_set():
                                continue
                            raise
                    elif need_run_inline:
                        # Trigger P2 background dispatch while foreground builds synchronously (zero global barrier!)
                        self.maybe_dispatch_background()
                        try:
                            outcome = self._execute_build_single(
                                nid,
                                True,
                                cancel_ev,
                                tx_id,
                                caller_pinned_ids=tuple(pinned_so_far),
                            )
                            fut_inline.set_result(outcome)
                        except Exception as exc:
                            fut_inline.set_exception(exc)
                            raise
                        finally:
                            with self._lock:
                                cur_ib = self._inflight.get(nid)
                                if cur_ib is not None and cur_ib.tx_id == tx_id:
                                    self._inflight.pop(nid, None)
                            self.ledger.notify_space_changed()
            return False, (time.perf_counter() - t0) * 1000.0
        except Exception:
            if pinned_so_far:
                self.rg.unpin(pinned_so_far, kind="active")
                self.ledger.notify_space_changed()
            raise

    def release_plan_pins(self, plan: ProfilePlan) -> None:
        self.rg.unpin(plan.ordered_node_ids, kind="active")
        self.ledger.notify_space_changed()
        if not self._closed:
            self.maybe_dispatch_background()

    def _execute_build_single(
        self,
        node_id: str,
        is_foreground: bool,
        cancel_event: threading.Event,
        tx_id: str,
        caller_pinned_ids: tuple[str, ...] = (),
    ) -> BuildOutcome:
        """Build a single ResourceNode with SpaceLedger, optional Incremental OverlayFS, validation, compaction & atomic publish."""
        spec = self.rg.get_spec(node_id)
        # Double-check if already READY (race with prior completion)
        existing = self.rg.get_node(node_id)
        if existing is not None and existing.state == NodeState.READY and existing.disk_path is not None:
            return BuildOutcome(
                node_id=node_id,
                disk_path=existing.disk_path,
                allocated_bytes=existing.allocated_bytes,
                logical_bytes=existing.logical_bytes,
                build_ms=0.0,
                cache_hit=True,
            )

        self.rg.mark_building(node_id)
        t0 = time.perf_counter()

        # Pin required logical parents (e.g., DEP_ROOT for BUILD_ARTIFACT)
        logical_deps = list(spec.required_parent_ids)
        pinned_logical: list[str] = []
        if logical_deps:
            ok_dep, missing_dep = self.rg.acquire_or_pin_ready(logical_deps)
            if not ok_dep:
                self.rg.mark_absent_if_building(node_id)
                raise RuntimeError(f"Logical dependencies not READY for {node_id}: {missing_dep}")
            pinned_logical = logical_deps

        # Decide incremental parent via CostDB Decision B
        parent_id: Optional[str] = None
        parent_jaccard: float = 0.0
        pinned_parent: Optional[str] = None
        parent_stack: list[Path] = []
        parent_alloc: int = 0
        parent_depth: int = 0
        fell_back_to_fresh = False

        try:
            sel = self.costdb.select_build_parent(self.rg, node_id)
            if sel is not None:
                cand_pid, cand_j = sel
                ok_p, _ = self.rg.acquire_or_pin_ready([cand_pid])
                if ok_p:
                    pnode = self.rg.get_node(cand_pid)
                    assert pnode is not None
                    parent_id = cand_pid
                    parent_jaccard = cand_j
                    pinned_parent = cand_pid
                    parent_stack = self.rg.get_mount_stack(cand_pid)
                    parent_alloc = pnode.allocated_bytes
                    parent_depth = pnode.overlay_depth

            # Reserve physical budget via SpaceLedger (with deadlock breaker Step 2 fallback!)
            est_fresh_bytes = self.costdb.predict_alloc_bytes(spec)
            if parent_id is not None:
                est_delta = max(4096, int((1.0 - parent_jaccard + 0.15) * est_fresh_bytes))
                # Peak reservation accounts for potential compaction if delta exceeds compaction_ratio
                est_reserve = min(
                    self.cfg.cache_budget_bytes,
                    max(est_delta, int(1.1 * est_fresh_bytes)),
                )
            else:
                est_reserve = min(self.cfg.cache_budget_bytes, int(1.2 * est_fresh_bytes))

            try:
                self.ledger.reserve_and_evict(
                    tx_id=tx_id,
                    est_bytes=est_reserve,
                    is_foreground=is_foreground,
                    has_pinned_parent=(pinned_parent is not None),
                    get_window_fn=self._get_window,
                    get_slots_fn=self._get_slots_and_inflight,
                    cancel_bg_prefetches_fn=self._cancel_bg_prefetches,
                )
            except IncrementalSpaceTightError:
                if pinned_parent is not None:
                    # Deadlock breaker Step 2: release parent pin and retry fresh!
                    self.rg.unpin([pinned_parent], kind="active")
                    pinned_parent = None
                    parent_id = None
                    parent_stack = []
                    parent_alloc = 0
                    parent_depth = 0
                    fell_back_to_fresh = True
                    self.ledger.notify_space_changed()
                    if not is_foreground:
                        self.rg.mark_absent_if_building(node_id)
                        raise
                    est_reserve = min(self.cfg.cache_budget_bytes, int(1.2 * est_fresh_bytes))
                    self.ledger.reserve_and_evict(
                        tx_id=tx_id,
                        est_bytes=est_reserve,
                        is_foreground=True,
                        has_pinned_parent=False,
                        get_window_fn=self._get_window,
                        get_slots_fn=self._get_slots_and_inflight,
                        cancel_bg_prefetches_fn=self._cancel_bg_prefetches,
                    )
                else:
                    self.rg.mark_absent_if_building(node_id)
                    raise

            # Execute build in isolated staging dir
            stage_work = self.staging_dir / f"{node_id}-{tx_id}"
            stage_work.mkdir(parents=True, exist_ok=True)
            was_incremental = parent_id is not None
            was_compacted = False
            copyup_ratio = 0.0
            final_parent_id: Optional[str] = parent_id
            final_depth = (parent_depth + 1) if parent_id is not None else 0

            try:
                if cancel_event.is_set() and not is_foreground:
                    raise IncrementalSpaceTightError("Background prefetch cancelled before build")

                attempt_t0 = time.perf_counter()
                build_t0 = attempt_t0
                inc_validation_failed = False
                publish_src, valid = self._run_builder(
                    spec=spec,
                    stage_work=stage_work,
                    parent_stack=parent_stack,
                    is_incremental=was_incremental,
                    cancel_event=cancel_event,
                    parent_id=parent_id,
                )

                # If incremental build failed validation, clean staging & fallback to fresh build!
                if was_incremental and not valid:
                    inc_validation_failed = True
                    fell_back_to_fresh = True
                    was_incremental = False
                    final_parent_id = None
                    final_depth = 0
                    if pinned_parent is not None:
                        self.rg.unpin([pinned_parent], kind="active")
                        pinned_parent = None
                    shutil.rmtree(stage_work, ignore_errors=True)
                    stage_work.mkdir(parents=True, exist_ok=True)
                    # Reset build_t0 so warm_cache_build observes true fresh rebuild duration
                    build_t0 = time.perf_counter()
                    publish_src, valid = self._run_builder(
                        spec=spec,
                        stage_work=stage_work,
                        parent_stack=[],
                        is_incremental=False,
                        cancel_event=cancel_event,
                        parent_id=None,
                    )
                    if not valid:
                        raise RuntimeError(f"Fresh fallback build failed validation for {node_id}")

                if not valid:
                    raise RuntimeError(f"Build failed validation for {node_id}")

                if cancel_event.is_set() and not is_foreground:
                    raise IncrementalSpaceTightError("Background prefetch cancelled after build")

                # Measure real physical allocated bytes (including optional layers_extra side-files)
                extra_src = stage_work / "publish_extra"
                usage = measure_dir_usage(publish_src)
                extra_alloc = 0
                extra_logical = 0
                if extra_src.is_dir():
                    eu = measure_dir_usage(extra_src)
                    extra_alloc = eu.allocated_bytes
                    extra_logical = eu.logical_bytes

                if was_incremental and parent_alloc > 0:
                    copyup_ratio = usage.allocated_bytes / float(parent_alloc)
                    # Compaction check (Rev. 3.1 Section 2.4): flatten if delta > compaction_ratio * parent
                    if copyup_ratio > self.cfg.compaction_ratio:
                        compacted_dir = stage_work / "compacted_flat"
                        self._compact_overlay_stack(parent_stack, publish_src, compacted_dir)
                        publish_src = compacted_dir
                        usage = measure_dir_usage(publish_src)
                        was_compacted = True
                        was_incremental = False
                        final_parent_id = None
                        final_depth = 0
                        # Compacted depth=0 layer no longer physically depends on pinned_parent!
                        if pinned_parent is not None:
                            self.rg.unpin([pinned_parent], kind="active")
                            pinned_parent = None
                            self.ledger.notify_space_changed()

                total_alloc = usage.allocated_bytes + extra_alloc
                total_logical = usage.logical_bytes + extra_logical

                # Strictly enforce hard budget B_max BEFORE publishing to layers/!
                # Never publish if ready + other_reservations + total_alloc > B_max.
                self_required_ids = set(caller_pinned_ids) | set(pinned_logical)
                if final_parent_id is not None:
                    self_required_ids.add(final_parent_id)
                self._reconcile_post_build_budget(
                    tx_id=tx_id,
                    actual_bytes=total_alloc,
                    is_foreground=is_foreground,
                    self_required_ids=self_required_ids,
                )

                # Atomic publish via os.replace into store/layers/<node_id>
                target_dir = self.layers_dir / node_id
                if target_dir.exists():
                    old_tmp = self.staging_dir / f"old-{node_id}-{uuid.uuid4().hex[:6]}"
                    try:
                        os.replace(target_dir, old_tmp)
                        shutil.rmtree(old_tmp, ignore_errors=True)
                    except OSError:
                        shutil.rmtree(target_dir, ignore_errors=True)
                os.replace(publish_src, target_dir)

                # Atomic publish optional extra side-files into store/layers_extra/<node_id>
                target_extra = self.extra_layers_dir / node_id
                if target_extra.exists():
                    shutil.rmtree(target_extra, ignore_errors=True)
                if extra_src.is_dir():
                    os.replace(extra_src, target_extra)

                wall_ms = (time.perf_counter() - t0) * 1000.0
                obs_build_ms = (time.perf_counter() - build_t0) * 1000.0
                attempt_total_ms = (time.perf_counter() - attempt_t0) * 1000.0
                # Attribute end-to-end cost to the decision that produced it:
                # - Compacted incremental builds (depth=0) originated from an incremental decision ->
                #   MUST log to "delta_build" so predict_delta_ms() learns true compaction cost
                #   and NEVER pollutes "warm_cache_build" or _node_build_ms!
                action_kind = (
                    "build_artifact"
                    if spec.kind == NodeKind.BUILD_ARTIFACT
                    else (
                        "delta_build"
                        if (was_compacted or final_parent_id is not None)
                        else "warm_cache_build"
                    )
                )

                # Atomically verify hard budget invariant, register READY, release reservation & set prefetch_pin
                with self.ledger.lock, self.rg.lock:
                    other_res = sum(v for k, v in self.ledger.reservations.items() if k != tx_id)
                    if self.rg.total_allocated_bytes() + other_res + total_alloc > self.cfg.cache_budget_bytes:
                        shutil.rmtree(target_dir, ignore_errors=True)
                        if target_extra.exists():
                            shutil.rmtree(target_extra, ignore_errors=True)
                        self.ledger.reservations.pop(tx_id, None)
                        self.ledger.cond.notify_all()
                        raise BudgetExceededError(
                            f"Atomic publish blocked: ready({self.rg.total_allocated_bytes()}) + "
                            f"other_res({other_res}) + actual({total_alloc}) > B_max({self.cfg.cache_budget_bytes})"
                        )
                    self.rg.mark_ready(
                        node_id=node_id,
                        disk_path=target_dir,
                        allocated_bytes=total_alloc,
                        logical_bytes=total_logical,
                        physical_parent_id=final_parent_id,
                        overlay_depth=final_depth,
                        prefetch_pin_s=(5.0 if is_foreground else self.cfg.prefetch_pin_ttl_s),
                        build_ms=obs_build_ms,
                    )
                    self.ledger.reservations.pop(tx_id, None)
                    self.ledger._update_peak_locked()
                    self.ledger.cond.notify_all()

                # Passive telemetry callback to CostDB
                self.costdb.observe(
                    repo_family=spec.repo_family,
                    dep_root=spec.dep_root,
                    action_kind=action_kind,
                    pm_name=spec.pm_name,
                    wall_ms=obs_build_ms,
                    allocated_bytes=total_alloc,
                    copyup_ratio=copyup_ratio,
                    node_id=node_id,
                )
                # If an incremental attempt failed validation and fell back to fresh,
                # ALSO charge the full realized (failed_inc + fresh_fallback) cost to "delta_build"
                # so CostDB learns to avoid failing incremental decisions without corrupting warm_cache_build!
                if inc_validation_failed and spec.kind != NodeKind.BUILD_ARTIFACT:
                    self.costdb.observe(
                        repo_family=spec.repo_family,
                        dep_root=spec.dep_root,
                        action_kind="delta_build",
                        pm_name=spec.pm_name,
                        wall_ms=attempt_total_ms,
                        allocated_bytes=0,
                        copyup_ratio=1.0,
                        node_id=None,
                    )
                self.costdb.update_gdsf_on_access(self.rg, node_id)

                with self._lock:
                    self.metrics["total_builds"] += 1
                    self.metrics["build_ms_sum"] += wall_ms
                    if final_parent_id is not None:
                        self.metrics["incremental_builds"] += 1
                    if was_compacted:
                        self.metrics["compacted_builds"] += 1
                    if fell_back_to_fresh:
                        self.metrics["fresh_fallbacks"] += 1

                return BuildOutcome(
                    node_id=node_id,
                    disk_path=target_dir,
                    allocated_bytes=total_alloc,
                    logical_bytes=total_logical,
                    build_ms=wall_ms,
                    was_incremental=(final_parent_id is not None),
                    was_compacted=was_compacted,
                    fell_back_to_fresh=fell_back_to_fresh,
                    physical_parent_id=final_parent_id,
                    overlay_depth=final_depth,
                    copyup_ratio=copyup_ratio,
                    action_kind=action_kind,
                )
            finally:
                shutil.rmtree(stage_work, ignore_errors=True)
        except Exception:
            self.rg.mark_absent_if_building(node_id)
            raise
        finally:
            self.ledger.release_reservation(tx_id)
            if pinned_parent is not None:
                self.rg.unpin([pinned_parent], kind="active")
            if pinned_logical:
                self.rg.unpin(pinned_logical, kind="active")
            self.ledger.notify_space_changed()

    def _reconcile_post_build_budget(
        self,
        tx_id: str,
        actual_bytes: int,
        is_foreground: bool,
        self_required_ids: set[str] | None = None,
    ) -> None:
        """Strictly ensure actual built allocated_bytes fits within B_max BEFORE publishing.

        Never raises reservations[tx_id] above B_max - (used + other_res).
        If the single task's own required pinned layers + actual_bytes exceed B_max (or no
        space can be reclaimed before timeout), refuses to publish and raises BudgetExceededError
        (or IncrementalSpaceTightError for speculative background prefetches).
        """
        budget = self.cfg.cache_budget_bytes
        if actual_bytes > budget:
            raise BudgetExceededError(
                f"Built artifact {actual_bytes} bytes exceeds cache_budget_bytes={budget}"
            )

        # Compute exact physical bytes pinned by THIS task/build that cannot be evicted concurrently
        req_nodes: set[str] = set()
        with self.rg.lock:
            for nid in (self_required_ids or ()):
                if nid in self.rg.nodes:
                    req_nodes.update(self.rg._physical_ancestors_locked(nid))
            self_req_bytes = sum(
                self.rg.nodes[n].allocated_bytes
                for n in req_nodes
                if self.rg.nodes[n].state == NodeState.READY
            )
        if self_req_bytes + actual_bytes > budget:
            raise BudgetExceededError(
                f"Task infeasible under hard budget: required_pinned({self_req_bytes}) + "
                f"actual({actual_bytes}) > cache_budget_bytes({budget})"
            )

        deadline = time.monotonic() + self.cfg.space_wait_timeout_s
        while True:
            paths_to_delete: list[Path] = []
            # Snapshot outside ledger.lock to maintain strict lock hierarchy!
            win_snap = self._get_window()
            fg_snap, bg_snap, inflight_snap = self._get_slots_and_inflight()
            fitted = False
            other_res = 0
            other_active_pinned = False

            with self.ledger.lock:
                used = self.rg.total_allocated_bytes()
                other_res = sum(v for k, v in self.ledger.reservations.items() if k != tx_id)
                if used + other_res + actual_bytes <= budget:
                    self.ledger.reservations[tx_id] = int(actual_bytes)
                    self.ledger._update_peak_locked()
                    return

                precheck_infeasible = False
                if self.cfg.transactional_evict_precheck:
                    all_cands = self.rg.enumerate_evictable_candidates()
                    max_reclaim_union: set[str] = set()
                    for cs in all_cands:
                        max_reclaim_union.update(cs)
                    max_reclaim_bytes = self.rg.reclaimable_bytes(max_reclaim_union) if max_reclaim_union else 0
                    precheck_infeasible = (used - max_reclaim_bytes) + other_res + actual_bytes > budget

                if not precheck_infeasible:
                    while used + other_res + actual_bytes > budget:
                        victim = self.costdb.select_eviction_set(
                            rg=self.rg,
                            window_tasks=win_snap,
                            fg_slots_free=fg_snap,
                            bg_slots_free=bg_snap,
                            inflight_ready_ts=inflight_snap,
                        )
                        if not victim:
                            break
                        reclaim = self.rg.reclaimable_bytes(victim)
                        paths_to_delete.extend(self.rg.mark_evicted(victim))
                        self.ledger.eviction_count += len(victim)
                        self.ledger.evicted_bytes_total += reclaim
                        used = self.rg.total_allocated_bytes()
                        other_res = sum(v for k, v in self.ledger.reservations.items() if k != tx_id)

                if used + other_res + actual_bytes <= budget:
                    self.ledger.reservations[tx_id] = int(actual_bytes)
                    self.ledger._update_peak_locked()
                    fitted = True
                else:
                    # Check if any node outside self_required_ids currently holds an active pin
                    with self.rg.lock:
                        other_active_pinned = any(
                            n.state == NodeState.READY and n.active_pins > 0 and nid not in req_nodes
                            for nid, n in self.rg.nodes.items()
                        )

            if paths_to_delete:
                free_before = statvfs_free_bytes(self.cfg.store_root)
                for p in paths_to_delete:
                    shutil.rmtree(p, ignore_errors=True)
                    extra_p = self.cfg.store_root / "layers_extra" / p.name
                    if extra_p.exists():
                        shutil.rmtree(extra_p, ignore_errors=True)
                free_after = statvfs_free_bytes(self.cfg.store_root)
                with self.ledger.lock:
                    self.ledger.statvfs_checks.append(
                        {"n_dirs": len(paths_to_delete), "free_delta_bytes": free_after - free_before}
                    )
                    self.ledger.cond.notify_all()

            if fitted:
                return

            if not is_foreground:
                raise IncrementalSpaceTightError(
                    f"Background prefetch actual_bytes={actual_bytes} cannot fit within B_max={budget}"
                )

            # Foreground deadlock breaker Step 1: cancel speculative background prefetches & clear prefetch pins
            n_cancelled = self._cancel_bg_prefetches()
            n_cleared = self.rg.clear_all_prefetch_pins()
            if n_cancelled > 0 or n_cleared > 0:
                with self.ledger.lock:
                    self.ledger.deadlock_breaks_prefetch_cancel += 1
                continue

            # If no other task holds any reservation or active pin, waiting can NEVER free space!
            if other_res == 0 and not other_active_pinned:
                raise BudgetExceededError(
                    f"Post-build infeasible within hard budget {budget}: "
                    f"used={self.rg.total_allocated_bytes()}, actual={actual_bytes}"
                )

            # Otherwise wait for concurrent foreground tasks/reservations to release space
            with self.ledger.lock:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    raise BudgetExceededError(
                        f"Post-build budget wait timed out after {self.cfg.space_wait_timeout_s}s: "
                        f"used={self.rg.total_allocated_bytes()}, other_res={other_res}, "
                        f"actual={actual_bytes}, budget={budget}"
                    )
                self.ledger.cond.wait(timeout=min(0.2, rem))

    def _compact_overlay_stack(self, parent_stack: list[Path], delta_dir: Path, out_dir: Path) -> None:
        """Flatten parent_stack (top-to-bottom) + delta_dir into a standalone depth=0 layer."""
        out_dir.mkdir(parents=True, exist_ok=True)
        # Prefer kernel overlayfs mount + independent copy when privileged on Linux
        if self.cfg.backend_mode == "overlay_priv" and os.geteuid() == 0:
            mnt = out_dir.parent / f"compact_mnt_{uuid.uuid4().hex[:6]}"
            mnt.mkdir(parents=True, exist_ok=True)
            lowers = ":".join(str(p) for p in ([delta_dir] + list(parent_stack)))
            try:
                subprocess.run(
                    ["mount", "-t", "overlay", "overlay", "-o", f"lowerdir={lowers}", str(mnt)],
                    check=True,
                    capture_output=True,
                )
                shutil.rmtree(out_dir, ignore_errors=True)
                _copy_tree_independent(mnt, out_dir)
                return
            finally:
                subprocess.run(["umount", str(mnt)], capture_output=True)
                subprocess.run(["umount", "-l", str(mnt)], capture_output=True)
                shutil.rmtree(mnt, ignore_errors=True)

        # User-space fallback (for mock / rootless tests): apply bottom-to-top honoring whiteouts
        layers_bottom_up = list(reversed(parent_stack)) + [delta_dir]
        for layer in layers_bottom_up:
            for root_str, dirs, files in os.walk(layer):
                root = Path(root_str)
                rel_dir = root.relative_to(layer)
                dst_dir = out_dir / rel_dir
                dst_dir.mkdir(parents=True, exist_ok=True)
                for fn in files:
                    src_f = root / fn
                    # Handle OverlayFS whiteout marker (.wh.<name>)
                    if fn.startswith(".wh."):
                        target_name = fn[4:]
                        t = dst_dir / target_name
                        if t.is_dir() and not t.is_symlink():
                            shutil.rmtree(t, ignore_errors=True)
                        elif t.exists() or t.is_symlink():
                            t.unlink(missing_ok=True)
                        continue
                    dst_f = dst_dir / fn
                    if dst_f.exists() or dst_f.is_symlink():
                        dst_f.unlink(missing_ok=True)
                    if src_f.is_symlink():
                        os.symlink(os.readlink(src_f), dst_f)
                    else:
                        shutil.copy2(src_f, dst_f)

    def _run_builder(
        self,
        spec: ResourceSpec,
        stage_work: Path,
        parent_stack: list[Path],
        is_incremental: bool,
        cancel_event: threading.Event,
        parent_id: Optional[str] = None,
    ) -> tuple[Path, bool]:
        if self.custom_builder is not None:
            return self.custom_builder(spec, stage_work, parent_stack, is_incremental, cancel_event)
        lang = (spec.language or "javascript").lower()
        if lang == "python":
            return self._real_python_builder(spec, stage_work, parent_stack, is_incremental, cancel_event, parent_id=parent_id)
        if lang in ("c", "cpp"):
            return self._real_c_cpp_builder(spec, stage_work, parent_stack, is_incremental, cancel_event, parent_id=parent_id)
        return self._real_js_builder(spec, stage_work, parent_stack, is_incremental, cancel_event, parent_id=parent_id)

    def _run_in_testbed(
        self,
        ws: Path,
        cmd: str,
        env: dict[str, str],
        timeout: int = 600,
        subdir: str = ".",
    ) -> subprocess.CompletedProcess:
        """Run build command inside private /testbed mount namespace on Linux root for 100% path relocatability."""
        use_tb = os.geteuid() == 0 and shutil.which("unshare") is not None
        if use_tb:
            Path("/testbed").mkdir(parents=True, exist_ok=True)
            cd_target = "/testbed" if subdir == "." else f"/testbed/{subdir}"
            script = (
                'mount --make-rprivate / && mount --rbind "$1" /testbed && '
                'cd "$2" && exec sh -c "$3"'
            )
            return subprocess.run(
                ["unshare", "--mount", "--pid", "--fork", "--mount-proc", "sh", "-c", script, "_", str(ws), cd_target, cmd],
                env=env,
                capture_output=True,
                text=True,
                timeout=timeout,
            )
        run_cwd = ws if subdir == "." else (ws / subdir)
        return subprocess.run(
            ["sh", "-c", cmd],
            cwd=str(run_cwd),
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout,
        )

    @staticmethod
    def _make_venv_relocatable(venv_dir: Path) -> None:
        """Rewrite absolute python shebangs in .venv/bin/* to portable #!/usr/bin/env python3."""
        bin_dir = venv_dir / "bin"
        if not bin_dir.is_dir():
            return
        for entry in bin_dir.iterdir():
            if not entry.is_file() or entry.is_symlink():
                continue
            try:
                raw = entry.read_bytes()
                if not raw.startswith(b"#!"):
                    continue
                nl = raw.find(b"\n")
                if nl < 0:
                    continue
                first_line = raw[:nl].decode("utf-8", errors="replace")
                if "python" in first_line and ("/staging/" in first_line or "/.venv/" in first_line or "/testbed/" in first_line):
                    entry.write_bytes(b"#!/usr/bin/env python3" + raw[nl:])
            except OSError:
                pass

    def _python_build_env(self, spec: ResourceSpec, home_dir: Path, ws_effective: Path) -> dict[str, str]:
        env = dict(os.environ)
        for k in ("PYTHONPATH", "VIRTUAL_ENV", "CONDA_PREFIX"):
            env.pop(k, None)
        tc = self.cfg.toolchain_root
        cache_root = self.cfg.pm_cache_root  # type: ignore[assignment]
        home_dir.mkdir(parents=True, exist_ok=True)
        (home_dir / "tmp").mkdir(parents=True, exist_ok=True)
        cache_root.mkdir(parents=True, exist_ok=True)
        venv_bin = ws_effective / ".venv/bin"
        path_parts = [str(venv_bin), "/usr/local/bin", "/data/nodelite/venv/bin", "/usr/bin", "/bin"]
        env.update(
            {
                "PATH": ":".join(path_parts),
                "HOME": str(home_dir),
                "TMPDIR": str(home_dir / "tmp"),
                "XDG_CACHE_HOME": str(home_dir / "xdg-cache"),
                "UV_PYTHON_INSTALL_DIR": str(tc / "python"),
                "UV_CACHE_DIR": str(cache_root / "uv"),
                "PIP_CACHE_DIR": str(cache_root / "pip"),
                "VIRTUAL_ENV": str(ws_effective / ".venv"),
                "TZ": "UTC",
                "LC_ALL": "C.UTF-8",
                "CI": "1",
                "NO_COLOR": "1",
                "TERM": "dumb",
                "PYTHONDONTWRITEBYTECODE": "1",
            }
        )
        if self.cfg.use_ccache and shutil.which("ccache") is not None:
            cc_dir = cache_root / "ccache"
            cc_dir.mkdir(parents=True, exist_ok=True)
            env.update(
                {
                    "CC": "ccache gcc",
                    "CXX": "ccache g++",
                    "CCACHE_DIR": str(cc_dir),
                    "CCACHE_MAXSIZE": self.cfg.ccache_max_size,
                    "CCACHE_BASEDIR": "/testbed",
                    "CCACHE_NOHASHDIR": "1",
                }
            )
        return env

    def _real_python_builder(
        self,
        spec: ResourceSpec,
        stage_work: Path,
        parent_stack: list[Path],
        is_incremental: bool,
        cancel_event: threading.Event,
        parent_id: Optional[str] = None,
    ) -> tuple[Path, bool]:
        """Real Linux Python .venv (DEP_ROOT) and C/Cython native extension (BUILD_ARTIFACT) builder."""
        assert spec.source_path is not None, f"Missing source_path for {spec.node_id}"
        ws = stage_work / "ws"
        home = stage_work / "home"
        _copy_tree_reflink(spec.source_path, ws)
        use_tb = os.geteuid() == 0 and shutil.which("unshare") is not None
        eff_ws = Path("/testbed") if use_tb else ws
        env = self._python_build_env(spec, home, eff_ws)
        py_ver = str(spec.metadata.get("python_version") or spec.node_version or "3.10")

        # Case 1: B7 Whole-Tree View
        if spec.is_whole_tree:
            for r in spec.metadata.get("roots", []):
                dr = r.get("dependency_root", ".")
                venv_cmd = f"uv venv .venv --python {py_ver}"
                proc = self._run_in_testbed(ws, venv_cmd, env, timeout=180, subdir=dr)
                if proc.returncode != 0:
                    raise RuntimeError(f"Python whole-tree uv venv failed: {proc.stderr[-800:]}")
                for cmd in list(r.get("install_commands", [])) + list(r.get("build_commands", [])):
                    proc = self._run_in_testbed(ws, cmd, env, timeout=900, subdir=dr)
                    if proc.returncode != 0:
                        raise RuntimeError(f"Python whole-tree cmd failed ({cmd}): rc={proc.returncode}\n{proc.stderr[-800:]}")
                rd = ws if dr == "." else (ws / dr)
                self._make_venv_relocatable(rd / ".venv")
            out_dir = stage_work / "publish_whole_tree"
            _copy_tree_independent(ws, out_dir)
            return out_dir, True

        root_dir = ws if spec.dep_root == "." else (ws / spec.dep_root)
        sub = spec.target_subpath or ".venv"

        # Case 2: BUILD_ARTIFACT (C/Cython native extensions built atop mounted .venv)
        if spec.kind == NodeKind.BUILD_ARTIFACT:
            dep_nid = spec.metadata["dep_node_id"]
            dep_stack = self.rg.get_mount_stack(dep_nid)
            venv_target = root_dir / ".venv"
            venv_target.mkdir(parents=True, exist_ok=True)
            v_up = stage_work / "py_ba_up"
            v_wk = stage_work / "py_ba_wk"
            v_up.mkdir(parents=True, exist_ok=True)
            v_wk.mkdir(parents=True, exist_ok=True)
            lowers = ":".join(str(p) for p in dep_stack)

            before_files: dict[str, tuple[int, int]] = {}
            for f in root_dir.rglob("*"):
                if any(x in f.parts for x in (".venv", ".git", "__pycache__")):
                    continue
                if f.is_file() and not f.is_symlink():
                    st = f.lstat()
                    before_files[str(f.relative_to(ws))] = (st.st_size, st.st_mtime_ns)

            mounted = False
            try:
                subprocess.run(
                    ["mount", "-t", "overlay", "overlay", "-o", f"lowerdir={lowers},upperdir={v_up},workdir={v_wk}", str(venv_target)],
                    check=True,
                    capture_output=True,
                )
                mounted = True
                for cmd in spec.install_cmd:
                    proc = self._run_in_testbed(ws, cmd, env, timeout=900, subdir=spec.dep_root)
                    if proc.returncode != 0:
                        raise RuntimeError(f"Python BUILD_ARTIFACT failed ({cmd}): rc={proc.returncode}\n{proc.stderr[-800:]}")
            finally:
                if mounted:
                    subprocess.run(["umount", str(venv_target)], capture_output=True)
                    subprocess.run(["umount", "-l", str(venv_target)], capture_output=True)

            out_dir = stage_work / "publish_artifact"
            out_dir.mkdir(parents=True, exist_ok=True)
            # Capture newly created/modified build artifacts (exclude transient build/temp.* and __pycache__)
            for f in root_dir.rglob("*"):
                rel_parts = f.relative_to(root_dir).parts
                if any(x in rel_parts for x in (".venv", ".git", "__pycache__", ".pytest_cache")):
                    continue
                if len(rel_parts) >= 2 and rel_parts[0] == "build" and rel_parts[1].startswith(("temp.", "bdist.")):
                    continue
                if f.is_file() or f.is_symlink():
                    rel = str(f.relative_to(ws))
                    st = f.lstat()
                    prev = before_files.get(rel)
                    if prev is None or prev != (st.st_size, st.st_mtime_ns):
                        dst = out_dir / rel
                        dst.parent.mkdir(parents=True, exist_ok=True)
                        if f.is_symlink():
                            os.symlink(os.readlink(f), dst)
                        else:
                            shutil.copy2(f, dst)
            return out_dir, True

        # Case 3: DEP_ROOT (.venv) — Incremental OverlayFS or Clean Fresh Build
        venv_target = root_dir / sub
        if is_incremental and parent_stack and os.geteuid() == 0:
            venv_target.mkdir(parents=True, exist_ok=True)
            delta_up = stage_work / "delta_upper"
            delta_wk = stage_work / "delta_work"
            delta_up.mkdir(parents=True, exist_ok=True)
            delta_wk.mkdir(parents=True, exist_ok=True)
            lowers = ":".join(str(p) for p in parent_stack)
            mounted = False
            try:
                subprocess.run(
                    ["mount", "-t", "overlay", "overlay", "-o", f"lowerdir={lowers},upperdir={delta_up},workdir={delta_wk}", str(venv_target)],
                    check=True,
                    capture_output=True,
                )
                mounted = True
                for cmd in spec.install_cmd:
                    proc = self._run_in_testbed(ws, cmd, env, timeout=600, subdir=spec.dep_root)
                    if proc.returncode != 0:
                        return delta_up, False
                # Validate merged .venv is functional
                chk = self._run_in_testbed(ws, ".venv/bin/python -c 'import sys; print(sys.version_info[:2])'", env, timeout=30, subdir=spec.dep_root)
                if chk.returncode != 0:
                    return delta_up, False
                self._make_venv_relocatable(venv_target)
            finally:
                if mounted:
                    subprocess.run(["umount", str(venv_target)], capture_output=True)
                    subprocess.run(["umount", "-l", str(venv_target)], capture_output=True)
            out_delta = stage_work / "publish_delta"
            _copy_tree_independent(delta_up, out_delta)
            return out_delta, True

        # Fresh clean .venv build
        proc_v = self._run_in_testbed(ws, f"uv venv {sub} --python {py_ver}", env, timeout=180, subdir=spec.dep_root)
        if proc_v.returncode != 0:
            raise RuntimeError(f"uv venv failed: {proc_v.stderr[-800:]}")
        for cmd in spec.install_cmd:
            proc = self._run_in_testbed(ws, cmd, env, timeout=600, subdir=spec.dep_root)
            if proc.returncode != 0:
                raise RuntimeError(f"Python DEP_ROOT build failed ({cmd}): rc={proc.returncode}\n{proc.stderr[-800:]}")
        self._make_venv_relocatable(venv_target)
        out_venv = stage_work / "publish_dep_root"
        if venv_target.is_dir():
            _copy_tree_independent(venv_target, out_venv)
            shutil.rmtree(venv_target, ignore_errors=True)
        else:
            out_venv.mkdir(parents=True, exist_ok=True)
        return out_venv, True

    def _c_cpp_build_env(self, home_dir: Path) -> dict[str, str]:
        env = dict(os.environ)
        cache_root = self.cfg.pm_cache_root  # type: ignore[assignment]
        home_dir.mkdir(parents=True, exist_ok=True)
        (home_dir / "tmp").mkdir(parents=True, exist_ok=True)
        cache_root.mkdir(parents=True, exist_ok=True)
        env.update(
            {
                "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
                "HOME": str(home_dir),
                "TMPDIR": str(home_dir / "tmp"),
                "TZ": "UTC",
                "LC_ALL": "C.UTF-8",
                "CI": "1",
                "NO_COLOR": "1",
                "TERM": "dumb",
            }
        )
        if self.cfg.use_ccache and shutil.which("ccache") is not None:
            cc_dir = cache_root / "ccache"
            cc_dir.mkdir(parents=True, exist_ok=True)
            env.update(
                {
                    "CC": "ccache gcc",
                    "CXX": "ccache g++",
                    "CCACHE_DIR": str(cc_dir),
                    "CCACHE_MAXSIZE": self.cfg.ccache_max_size,
                    "CCACHE_BASEDIR": "/testbed",
                    "CCACHE_NOHASHDIR": "1",
                }
            )
        else:
            env["CC"] = "gcc"
            env["CXX"] = "g++"
        return env

    @staticmethod
    def _max_dir_mtime(path: Path) -> float:
        max_m = 0.0
        for p in path.rglob("*"):
            try:
                m = p.lstat().st_mtime
                if m > max_m:
                    max_m = m
            except OSError:
                pass
        return max_m if max_m > 0.0 else time.time()

    def _real_c_cpp_builder(
        self,
        spec: ResourceSpec,
        stage_work: Path,
        parent_stack: list[Path],
        is_incremental: bool,
        cancel_event: threading.Event,
        parent_id: Optional[str] = None,
    ) -> tuple[Path, bool]:
        """Real Linux C/C++ CMake/Ninja/Make builder with fair ccache and mtime-exact OverlayFS incremental rebuilds."""
        assert spec.source_path is not None, f"Missing source_path for {spec.node_id}"
        ws = stage_work / "ws"
        home = stage_work / "home"
        _copy_tree_reflink(spec.source_path, ws)
        env = self._c_cpp_build_env(home)

        # Case 1: B7 Whole-Tree View
        if spec.is_whole_tree:
            for r in spec.metadata.get("roots", []):
                dr = r.get("dependency_root", ".")
                for cmd in list(r.get("install_commands", [])) + list(r.get("build_commands", [])):
                    proc = self._run_in_testbed(ws, cmd, env, timeout=900, subdir=dr)
                    if proc.returncode != 0:
                        raise RuntimeError(f"C/C++ whole-tree cmd failed ({cmd}): rc={proc.returncode}\n{proc.stderr[-800:]}")
            out_dir = stage_work / "publish_whole_tree"
            _copy_tree_independent(ws, out_dir)
            return out_dir, True

        root_dir = ws if spec.dep_root == "." else (ws / spec.dep_root)
        sub = spec.target_subpath or "build"

        # Case 2: BUILD_ARTIFACT (optional separate test binaries built atop mounted build/)
        if spec.kind == NodeKind.BUILD_ARTIFACT:
            dep_nid = spec.metadata["dep_node_id"]
            dep_spec = self.rg.get_spec(dep_nid)
            dep_sub = dep_spec.target_subpath or "build"
            dep_stack = self.rg.get_mount_stack(dep_nid)
            b_target = root_dir / dep_sub
            b_target.mkdir(parents=True, exist_ok=True)
            b_up = stage_work / "cc_ba_up"
            b_wk = stage_work / "cc_ba_wk"
            b_up.mkdir(parents=True, exist_ok=True)
            b_wk.mkdir(parents=True, exist_ok=True)
            lowers = ":".join(str(p) for p in dep_stack)
            mounted = False
            try:
                subprocess.run(
                    ["mount", "-t", "overlay", "overlay", "-o", f"lowerdir={lowers},upperdir={b_up},workdir={b_wk}", str(b_target)],
                    check=True,
                    capture_output=True,
                )
                mounted = True
                for cmd in spec.install_cmd:
                    proc = self._run_in_testbed(ws, cmd, env, timeout=900, subdir=spec.dep_root)
                    if proc.returncode != 0:
                        raise RuntimeError(f"C/C++ BUILD_ARTIFACT failed ({cmd}): rc={proc.returncode}\n{proc.stderr[-800:]}")
            finally:
                if mounted:
                    subprocess.run(["umount", str(b_target)], capture_output=True)
                    subprocess.run(["umount", "-l", str(b_target)], capture_output=True)
            out_dir = stage_work / "publish_artifact"
            out_dir.mkdir(parents=True, exist_ok=True)
            # Store newly built files under relative path `<dep_sub>/...` so restore places them cleanly
            dst_sub = out_dir / ("" if spec.dep_root == "." else spec.dep_root) / dep_sub
            _copy_tree_independent(b_up, dst_sub)
            return out_dir, True

        # Case 3: DEP_ROOT (build/) — Incremental OverlayFS with mtime-exact Ninja soundness or Clean Fresh Build
        b_target = root_dir / sub
        if is_incremental and parent_stack and parent_id is not None and os.geteuid() == 0:
            parent_spec = self.rg.get_spec(parent_id)
            p_map = {x.split("@", 1)[0]: x.split("@", 1)[1] for x in parent_spec.lockfile_packages if "@" in x}
            t_map = {x.split("@", 1)[0]: x.split("@", 1)[1] for x in spec.lockfile_packages if "@" in x}
            inc_cmds = list(spec.metadata.get("incremental_commands") or [])
            # If file set changed and no reconfigure command is provided, fall back safely to clean fresh build
            if set(p_map.keys()) != set(t_map.keys()) and not any("cmake -S" in c or "cmake .." in c for c in inc_cmds):
                return stage_work / "empty_fallback", False

            parent_ref_mtime = self._max_dir_mtime(parent_stack[0])
            old_ts = parent_ref_mtime - 10.0
            new_ts = max(time.time(), parent_ref_mtime + 2.0)

            changed_rels = {rel for rel, thash in t_map.items() if p_map.get(rel) != thash}

            # Sound mtime alignment across ENTIRE source tree (including identical CMakeLists.txt/.cmake!):
            # - Since find_candidate_parents guarantees identical pm_configs_hash, lowering unchanged
            #   build-config & source files to old_ts prevents spurious CMake reconfigures in Ninja!
            # - Touching changed_rels to new_ts guarantees Ninja recompiles every changed TU & dependent!
            for fp in root_dir.rglob("*"):
                if ".git" in fp.parts or (fp.is_relative_to(b_target) if b_target.exists() else False):
                    continue
                if not fp.is_file() or fp.is_symlink():
                    continue
                rel = str(fp.relative_to(root_dir))
                try:
                    if rel in changed_rels:
                        os.utime(fp, (new_ts, new_ts))
                    else:
                        if fp.lstat().st_mtime >= old_ts:
                            os.utime(fp, (old_ts, old_ts))
                except OSError:
                    pass

            # Snapshot non-build_out files before restoring parent_extra & running incremental build
            cc_before_snap: dict[str, tuple[int, int]] = {}
            for f in root_dir.rglob("*"):
                if ".git" in f.parts or (f.is_relative_to(b_target) if b_target.exists() else False):
                    continue
                if f.is_file() or f.is_symlink():
                    try:
                        st = f.lstat()
                        cc_before_snap[str(f.relative_to(ws))] = (st.st_size, st.st_mtime_ns)
                    except OSError:
                        pass
            if parent_id is not None:
                p_extra = self.extra_layers_dir / parent_id
                if p_extra.is_dir():
                    shutil.copytree(p_extra, ws, symlinks=True, dirs_exist_ok=True)

            b_target.mkdir(parents=True, exist_ok=True)
            delta_up = stage_work / "delta_upper"
            delta_wk = stage_work / "delta_work"
            delta_up.mkdir(parents=True, exist_ok=True)
            delta_wk.mkdir(parents=True, exist_ok=True)
            lowers = ":".join(str(p) for p in parent_stack)
            mounted = False
            try:
                subprocess.run(
                    ["mount", "-t", "overlay", "overlay", "-o", f"lowerdir={lowers},upperdir={delta_up},workdir={delta_wk}", str(b_target)],
                    check=True,
                    capture_output=True,
                )
                mounted = True
                run_cmds = inc_cmds if inc_cmds else list(spec.install_cmd)
                for cmd in run_cmds:
                    proc = self._run_in_testbed(ws, cmd, env, timeout=900, subdir=spec.dep_root)
                    if proc.returncode != 0:
                        return delta_up, False
            finally:
                if mounted:
                    subprocess.run(["umount", str(b_target)], capture_output=True)
                    subprocess.run(["umount", "-l", str(b_target)], capture_output=True)

            extra_out = stage_work / "publish_extra"
            extra_count = 0
            for f in root_dir.rglob("*"):
                if ".git" in f.parts or (f.is_relative_to(b_target) if b_target.exists() else False):
                    continue
                if f.is_file() or f.is_symlink():
                    rel = str(f.relative_to(ws))
                    try:
                        st = f.lstat()
                    except OSError:
                        continue
                    prev = cc_before_snap.get(rel)
                    if prev is None or prev != (st.st_size, st.st_mtime_ns):
                        dst = extra_out / rel
                        dst.parent.mkdir(parents=True, exist_ok=True)
                        if f.is_symlink():
                            os.symlink(os.readlink(f), dst)
                        else:
                            shutil.copy2(f, dst)
                        extra_count += 1
            if extra_count == 0 and extra_out.exists():
                shutil.rmtree(extra_out, ignore_errors=True)

            out_delta = stage_work / "publish_delta"
            _copy_tree_independent(delta_up, out_delta)
            return out_delta, True

        # Fresh clean C/C++ build (also capture generated/downloaded files outside build_out into publish_extra)
        cc_fresh_before: dict[str, tuple[int, int]] = {}
        for f in root_dir.rglob("*"):
            if ".git" in f.parts or (f.is_relative_to(b_target) if b_target.exists() else False):
                continue
            if f.is_file() or f.is_symlink():
                try:
                    st = f.lstat()
                    cc_fresh_before[str(f.relative_to(ws))] = (st.st_size, st.st_mtime_ns)
                except OSError:
                    pass

        for cmd in spec.install_cmd:
            proc = self._run_in_testbed(ws, cmd, env, timeout=900, subdir=spec.dep_root)
            if proc.returncode != 0:
                raise RuntimeError(f"C/C++ DEP_ROOT build failed ({cmd}): rc={proc.returncode}\n{proc.stderr[-800:]}")
        out_b = stage_work / "publish_dep_root"
        if b_target.is_dir():
            _copy_tree_independent(b_target, out_b)
            shutil.rmtree(b_target, ignore_errors=True)
        else:
            out_b.mkdir(parents=True, exist_ok=True)

        extra_out = stage_work / "publish_extra"
        extra_count = 0
        for f in root_dir.rglob("*"):
            if ".git" in f.parts:
                continue
            if f.is_file() or f.is_symlink():
                rel = str(f.relative_to(ws))
                try:
                    st = f.lstat()
                except OSError:
                    continue
                prev = cc_fresh_before.get(rel)
                if prev is None or prev != (st.st_size, st.st_mtime_ns):
                    dst = extra_out / rel
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    if f.is_symlink():
                        os.symlink(os.readlink(f), dst)
                    else:
                        shutil.copy2(f, dst)
                    extra_count += 1
        if extra_count == 0 and extra_out.exists():
            shutil.rmtree(extra_out, ignore_errors=True)
        return out_b, True

    def _real_js_builder(
        self,
        spec: ResourceSpec,
        stage_work: Path,
        parent_stack: list[Path],
        is_incremental: bool,
        cancel_event: threading.Event,
        parent_id: Optional[str] = None,
    ) -> tuple[Path, bool]:
        """Real Linux JS/TS dependency & build-artifact layer builder."""
        assert spec.source_path is not None, f"Missing source_path for {spec.node_id}"
        ws = stage_work / "ws"
        home = stage_work / "home"
        _copy_tree_reflink(spec.source_path, ws)

        # Ensure git repo with tracked source tree exists (husky / scripts/build.js git rev-parse & git grep)
        if not (ws / ".git").exists():
            subprocess.run(["git", "init", "-q"], cwd=str(ws), check=False, capture_output=True)
            excl = ws / ".git/info/exclude"
            if excl.parent.is_dir():
                excl.write_text("node_modules/\n**/node_modules/\n")
            subprocess.run(["git", "add", "-A"], cwd=str(ws), check=False, capture_output=True)
            subprocess.run(
                ["git", "-c", "user.name=nodelite", "-c", "user.email=nodelite@local", "commit", "--allow-empty", "-q", "-m", "init"],
                cwd=str(ws),
                check=False,
                capture_output=True,
            )
        else:
            excl = ws / ".git/info/exclude"
            if excl.parent.is_dir():
                cur = excl.read_text(errors="ignore") if excl.exists() else ""
                if "node_modules/" not in cur:
                    excl.write_text(cur + "\nnode_modules/\n**/node_modules/\n")

        env = _default_toolchain_env(spec, self.cfg, home)

        # --- Case 1: B7 Whole-Tree View ---
        if spec.is_whole_tree:
            extra_locks = spec.metadata.get("extra_locks", {})
            for r in spec.metadata.get("roots", []):
                dr = r.get("dependency_root", ".")
                rd = ws if dr == "." else ws / dr
                if dr in extra_locks:
                    src_lk = Path(extra_locks[dr])
                    dst_lk = rd / src_lk.name
                    if not dst_lk.exists() and src_lk.is_file():
                        shutil.copy2(src_lk, dst_lk)
                        with (rd / ".npmrc").open("a", encoding="utf-8") as nf:
                            nf.write("\npackage-lock=true\n")
                for cmd in list(r.get("install_commands", [])) + list(r.get("build_commands", [])):
                    proc = subprocess.run(
                        ["sh", "-c", cmd],
                        cwd=str(rd if cmd in r.get("build_commands", []) else ws),
                        env=env,
                        capture_output=True,
                        text=True,
                        timeout=600,
                    )
                    if proc.returncode != 0:
                        raise RuntimeError(
                            f"Whole-tree build failed ({cmd}): rc={proc.returncode}\n{proc.stderr[-800:]}"
                        )
            out_dir = stage_work / "publish_whole_tree"
            _copy_tree_independent(ws, out_dir)
            return out_dir, True

        root_dir = ws if spec.dep_root == "." else (ws / spec.dep_root)
        if spec.extra_lockfile_path and spec.extra_lockfile_path.is_file():
            dst_lk = root_dir / spec.extra_lockfile_path.name
            if not dst_lk.exists():
                shutil.copy2(spec.extra_lockfile_path, dst_lk)
                with (root_dir / ".npmrc").open("a", encoding="utf-8") as nf:
                    nf.write("\npackage-lock=true\n")

        # --- Case 2: BUILD_ARTIFACT (runs build cmd atop mounted DEP_ROOT) ---
        if spec.kind == NodeKind.BUILD_ARTIFACT:
            dep_nid = spec.metadata["dep_node_id"]
            dep_stack = self.rg.get_mount_stack(dep_nid)
            # Restore DEP_ROOT's extra side-files (e.g. pnpm workspace packages/*/node_modules) BEFORE snapshotting!
            dep_extra = self.extra_layers_dir / dep_nid
            if dep_extra.is_dir():
                shutil.copytree(dep_extra, ws, symlinks=True, dirs_exist_ok=True)
            nm_target = root_dir / "node_modules"
            nm_target.mkdir(parents=True, exist_ok=True)
            nm_up = stage_work / "ba_nm_up"
            nm_wk = stage_work / "ba_nm_wk"
            nm_up.mkdir(parents=True, exist_ok=True)
            nm_wk.mkdir(parents=True, exist_ok=True)
            lowers = ":".join(str(p) for p in dep_stack)
            # Snapshot non-nm files before build to capture only newly generated build artifacts
            before_files: dict[str, tuple[int, int]] = {}
            for f in root_dir.rglob("*"):
                if any(x in f.parts for x in ("node_modules", ".git")):
                    continue
                if f.is_file() and not f.is_symlink():
                    st = f.lstat()
                    before_files[str(f.relative_to(ws))] = (st.st_size, st.st_mtime_ns)

            mounted = False
            try:
                subprocess.run(
                    [
                        "mount",
                        "-t",
                        "overlay",
                        "overlay",
                        "-o",
                        f"lowerdir={lowers},upperdir={nm_up},workdir={nm_wk}",
                        str(nm_target),
                    ],
                    check=True,
                    capture_output=True,
                )
                mounted = True
                for cmd in spec.install_cmd:
                    proc = subprocess.run(
                        ["sh", "-c", cmd],
                        cwd=str(root_dir),
                        env=env,
                        capture_output=True,
                        text=True,
                        timeout=600,
                    )
                    if proc.returncode != 0:
                        raise RuntimeError(f"BUILD_ARTIFACT cmd failed ({cmd}): {proc.stderr[-800:]}")
            finally:
                if mounted:
                    subprocess.run(["umount", str(nm_target)], capture_output=True)
                    subprocess.run(["umount", "-l", str(nm_target)], capture_output=True)

            out_dir = stage_work / "publish_artifact"
            out_dir.mkdir(parents=True, exist_ok=True)
            for f in root_dir.rglob("*"):
                if any(x in f.parts for x in ("node_modules", ".git")):
                    continue
                if f.is_file() or f.is_symlink():
                    rel = str(f.relative_to(ws))
                    st = f.lstat()
                    prev = before_files.get(rel)
                    if prev is None or prev != (st.st_size, st.st_mtime_ns):
                        dst = out_dir / rel
                        dst.parent.mkdir(parents=True, exist_ok=True)
                        if f.is_symlink():
                            os.symlink(os.readlink(f), dst)
                        else:
                            shutil.copy2(f, dst)
            return out_dir, True

        # --- Case 3: DEP_ROOT (Incremental OverlayFS or Clean Fresh Build) ---
        nm_target = root_dir / "node_modules"
        exclude_meta = {
            "package-lock.json", "pnpm-lock.yaml", "yarn.lock", "bun.lock", "bun.lockb",
            ".npmrc", ".yarnrc", ".yarnrc.yml", "package.json",
        }
        if is_incremental and parent_stack and os.geteuid() == 0:
            # Snapshot non-nm workspace files BEFORE applying parent's layers_extra so publish_extra
            # captures the complete updated workspace sub-node_modules state (e.g. pnpm monorepo symlinks)!
            inc_before_snap: dict[str, tuple[int, int]] = {}
            for f in root_dir.rglob("*"):
                if ".git" in f.parts or (f.is_relative_to(nm_target) if nm_target.exists() else False):
                    continue
                if f.is_file() or f.is_symlink():
                    try:
                        st = f.lstat()
                        inc_before_snap[str(f.relative_to(ws))] = (st.st_size, st.st_mtime_ns)
                    except OSError:
                        pass

            # Restore parent's extra side-files (e.g. workspace packages/*/node_modules) into staging ws
            if parent_id is not None:
                p_extra = self.extra_layers_dir / parent_id
                if p_extra.is_dir():
                    shutil.copytree(p_extra, ws, symlinks=True, dirs_exist_ok=True)

            nm_target.mkdir(parents=True, exist_ok=True)
            delta_up = stage_work / "delta_upper"
            delta_wk = stage_work / "delta_work"
            delta_up.mkdir(parents=True, exist_ok=True)
            delta_wk.mkdir(parents=True, exist_ok=True)
            lowers = ":".join(str(p) for p in parent_stack)
            mounted = False
            try:
                subprocess.run(
                    [
                        "mount",
                        "-t",
                        "overlay",
                        "overlay",
                        "-o",
                        f"lowerdir={lowers},upperdir={delta_up},workdir={delta_wk}",
                        str(nm_target),
                    ],
                    check=True,
                    capture_output=True,
                )
                mounted = True
                for cmd in spec.install_cmd:
                    run_cmd = cmd
                    if "npm ci" in cmd.lower() and self.cfg.npm_incremental_compat:
                        run_cmd = "npm install --no-audit --no-fund --prefer-offline"
                    proc = subprocess.run(
                        ["sh", "-c", run_cmd],
                        cwd=str(root_dir),
                        env=env,
                        capture_output=True,
                        text=True,
                        timeout=600,
                    )
                    if proc.returncode != 0:
                        return delta_up, False

                # Validate full merged view (including pnpm workspace sub-node_modules & versions) BEFORE unmounting!
                ok_val, _reason = _validate_merged_node_modules(nm_target, spec, ws_root_dir=root_dir)
                if not ok_val:
                    return delta_up, False
            finally:
                if mounted:
                    subprocess.run(["umount", str(nm_target)], capture_output=True)
                    subprocess.run(["umount", "-l", str(nm_target)], capture_output=True)

            # Capture any workspace sub-node_modules / extra files created or updated outside root node_modules
            extra_out = stage_work / "publish_extra"
            extra_count = 0
            for f in root_dir.rglob("*"):
                if ".git" in f.parts or (f.is_relative_to(nm_target) if nm_target.exists() else False):
                    continue
                if f.is_file() or f.is_symlink():
                    rel = str(f.relative_to(ws))
                    if f.name in exclude_meta:
                        continue
                    try:
                        st = f.lstat()
                    except OSError:
                        continue
                    prev = inc_before_snap.get(rel)
                    if prev is None or prev != (st.st_size, st.st_mtime_ns):
                        dst = extra_out / rel
                        dst.parent.mkdir(parents=True, exist_ok=True)
                        if f.is_symlink():
                            os.symlink(os.readlink(f), dst)
                        else:
                            shutil.copy2(f, dst)
                        extra_count += 1
            if extra_count == 0 and extra_out.exists():
                shutil.rmtree(extra_out, ignore_errors=True)

            out_delta = stage_work / "publish_delta"
            _copy_tree_independent(delta_up, out_delta)
            return out_delta, True

        # Fresh clean DEP_ROOT build (also capture install-time extra files e.g. Yarn Berry .pnp.cjs / workspace sub-nm)
        before_snap: dict[str, tuple[int, int]] = {}
        for f in root_dir.rglob("*"):
            if ".git" in f.parts or (f.is_relative_to(nm_target) if nm_target.exists() else False):
                continue
            if f.is_file() or f.is_symlink():
                try:
                    st = f.lstat()
                    before_snap[str(f.relative_to(ws))] = (st.st_size, st.st_mtime_ns)
                except OSError:
                    pass

        for cmd in spec.install_cmd:
            proc = subprocess.run(
                ["sh", "-c", cmd],
                cwd=str(root_dir),
                env=env,
                capture_output=True,
                text=True,
                timeout=600,
            )
            if proc.returncode != 0:
                raise RuntimeError(f"DEP_ROOT build failed ({cmd}): rc={proc.returncode}\n{proc.stderr[-800:]}")

        out_nm = stage_work / "publish_dep_root"
        if nm_target.is_dir():
            _copy_tree_independent(nm_target, out_nm)
            shutil.rmtree(nm_target, ignore_errors=True)
        else:
            out_nm.mkdir(parents=True, exist_ok=True)

        # Capture any install-generated files outside root_dir/node_modules (e.g. .pnp.cjs, .yarn/unplugged, workspace node_modules)
        extra_out = stage_work / "publish_extra"
        extra_count = 0
        for f in root_dir.rglob("*"):
            if ".git" in f.parts:
                continue
            if f.is_file() or f.is_symlink():
                rel = str(f.relative_to(ws))
                if f.name in exclude_meta:
                    continue
                try:
                    st = f.lstat()
                except OSError:
                    continue
                prev = before_snap.get(rel)
                if prev is None or prev != (st.st_size, st.st_mtime_ns):
                    dst = extra_out / rel
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    if f.is_symlink():
                        os.symlink(os.readlink(f), dst)
                    else:
                        shutil.copy2(f, dst)
                    extra_count += 1
        if extra_count == 0 and extra_out.exists():
            shutil.rmtree(extra_out, ignore_errors=True)

        return out_nm, True
