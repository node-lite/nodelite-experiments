"""Component 2: CostDB — Online Passive Telemetry, Concurrent Makespan Simulator & Joint Decisions.

Implements:
  - SQLite + in-memory passive EWMA statistics (zero offline profiling overhead)
  - Unified multi-slot foreground (F >= 1) + k-worker P2 background discrete-event simulator
  - Decision A: F11-E Graph- + Cost- + P2-aware counterfactual Makespan eviction (plus LRU & GDSF)
  - Decision B: Lowest predicted cost candidate parent selection (incremental vs fresh)
  - Decision C: Receding-horizon concurrent Makespan background dispatch with hysteresis
"""

from __future__ import annotations

import contextlib
import heapq
import math
import sqlite3
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Optional

from .config import NodeLiteConfig
from .models import NodeKind, ResourceSpec, TaskRequest
from .resource_graph import ResourceGraph


@dataclass
class _StatEntry:
    n_samples: int = 0
    ewma_ms: float = 0.0
    p50_ms: float = 0.0
    p90_ms: float = 0.0
    avg_alloc_bytes: float = 0.0
    avg_copyup_ratio: float = 0.0
    updated_at: float = 0.0
    recent_ms: deque[float] = field(default_factory=lambda: deque(maxlen=32))


class CostDB:
    """Online passive cost model and joint optimization brain for NodeLite V3."""

    def __init__(self, cfg: NodeLiteConfig) -> None:
        self.cfg = cfg
        self.lock = threading.RLock()
        self._stats: dict[tuple[str, str, str, str], _StatEntry] = {}
        # Node-level observed rebuild cost & size overrides for precise same-node re-estimation
        self._node_build_ms: dict[str, float] = {}
        self._node_alloc_bytes: dict[str, int] = {}
        # Arrival timestamps per node_id & repo_family for out-of-window arrival rate lambda_u
        self._node_arrivals: dict[str, deque[float]] = {}
        self._family_arrivals: dict[str, deque[float]] = {}
        self._start_ts = time.monotonic()
        # GDSF dynamic aging clock L
        self._gdsf_clock_L: float = 0.0
        # Telemetry counters for simulation overhead
        self.sim_calls: int = 0
        self.sim_total_s: float = 0.0

        self.db_path: Path = cfg.sqlite_path  # type: ignore[assignment]
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()
        self._load_db()

    def _init_db(self) -> None:
        with contextlib.closing(sqlite3.connect(str(self.db_path))) as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS cost_stats (
                    repo_family      TEXT NOT NULL,
                    dep_root         TEXT NOT NULL,
                    action_kind      TEXT NOT NULL,
                    pm_name          TEXT NOT NULL,
                    n_samples        INTEGER NOT NULL DEFAULT 0,
                    ewma_ms          REAL NOT NULL,
                    p50_ms           REAL NOT NULL,
                    p90_ms           REAL NOT NULL,
                    avg_alloc_bytes  REAL NOT NULL,
                    avg_copyup_ratio REAL NOT NULL DEFAULT 0.0,
                    updated_at       REAL NOT NULL,
                    PRIMARY KEY (repo_family, dep_root, action_kind, pm_name)
                )
                """
            )
            conn.commit()

    def _load_db(self) -> None:
        with contextlib.closing(sqlite3.connect(str(self.db_path))) as conn:
            cur = conn.execute(
                "SELECT repo_family, dep_root, action_kind, pm_name, n_samples, ewma_ms, p50_ms, p90_ms, "
                "avg_alloc_bytes, avg_copyup_ratio, updated_at FROM cost_stats"
            )
            for row in cur.fetchall():
                key = (row[0], row[1], row[2], row[3])
                entry = _StatEntry(
                    n_samples=int(row[4]),
                    ewma_ms=float(row[5]),
                    p50_ms=float(row[6]),
                    p90_ms=float(row[7]),
                    avg_alloc_bytes=float(row[8]),
                    avg_copyup_ratio=float(row[9]),
                    updated_at=float(row[10]),
                )
                entry.recent_ms.append(entry.p50_ms)
                self._stats[key] = entry

    def _persist_key(self, key: tuple[str, str, str, str], entry: _StatEntry) -> None:
        try:
            with contextlib.closing(sqlite3.connect(str(self.db_path), timeout=5.0)) as conn:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO cost_stats
                    (repo_family, dep_root, action_kind, pm_name, n_samples, ewma_ms, p50_ms, p90_ms,
                     avg_alloc_bytes, avg_copyup_ratio, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        key[0],
                        key[1],
                        key[2],
                        key[3],
                        entry.n_samples,
                        entry.ewma_ms,
                        entry.p50_ms,
                        entry.p90_ms,
                        entry.avg_alloc_bytes,
                        entry.avg_copyup_ratio,
                        entry.updated_at,
                    ),
                )
                conn.commit()
        except sqlite3.Error:
            pass

    def observe(
        self,
        repo_family: str,
        dep_root: str,
        action_kind: str,
        pm_name: str,
        wall_ms: float,
        allocated_bytes: int = 0,
        copyup_ratio: float = 0.0,
        node_id: str | None = None,
    ) -> None:
        """Passive online telemetry update (called after every real build/attach/test/cleanup)."""
        now = time.time()
        alpha = self.cfg.ewma_alpha
        key = (repo_family, dep_root, action_kind, pm_name)
        with self.lock:
            entry = self._stats.get(key)
            if entry is None:
                entry = _StatEntry(
                    n_samples=1,
                    ewma_ms=float(wall_ms),
                    p50_ms=float(wall_ms),
                    p90_ms=float(wall_ms),
                    avg_alloc_bytes=float(allocated_bytes),
                    avg_copyup_ratio=float(copyup_ratio),
                    updated_at=now,
                )
                entry.recent_ms.append(float(wall_ms))
                self._stats[key] = entry
            else:
                entry.n_samples += 1
                entry.ewma_ms = alpha * float(wall_ms) + (1.0 - alpha) * entry.ewma_ms
                entry.recent_ms.append(float(wall_ms))
                s = sorted(entry.recent_ms)
                entry.p50_ms = s[len(s) // 2]
                entry.p90_ms = s[min(len(s) - 1, int(0.9 * len(s)))]
                if allocated_bytes > 0:
                    if entry.avg_alloc_bytes <= 0:
                        entry.avg_alloc_bytes = float(allocated_bytes)
                    else:
                        entry.avg_alloc_bytes = alpha * float(allocated_bytes) + (1.0 - alpha) * entry.avg_alloc_bytes
                if copyup_ratio > 0:
                    entry.avg_copyup_ratio = alpha * float(copyup_ratio) + (1.0 - alpha) * entry.avg_copyup_ratio
                entry.updated_at = now

            if node_id is not None and action_kind in (
                "cold_build",
                "warm_cache_build",
                "delta_build",
                "compacted_delta_build",
                "build_artifact",
            ):
                # Never pollute full-build node timing with incremental or compacted-incremental timings!
                if action_kind not in ("delta_build", "compacted_delta_build"):
                    self._node_build_ms[node_id] = float(wall_ms)
                if allocated_bytes > 0:
                    self._node_alloc_bytes[node_id] = int(allocated_bytes)

            self._persist_key(key, entry)

    def observe_request(self, spec: ResourceSpec, now: float | None = None) -> None:
        ts = time.monotonic() if now is None else now
        with self.lock:
            dq = self._node_arrivals.setdefault(spec.node_id, deque(maxlen=64))
            dq.append(ts)
            fdq = self._family_arrivals.setdefault(spec.repo_family, deque(maxlen=128))
            fdq.append(ts)

    def _estimate_arrival_rate(self, spec: ResourceSpec, now: float) -> float:
        """Estimate historical arrival rate lambda_u (requests / second) for OOB probability."""
        with self.lock:
            dq = self._node_arrivals.get(spec.node_id)
            elapsed = max(10.0, now - self._start_ts)
            if dq and len(dq) >= 2:
                span = max(10.0, now - dq[0])
                return len(dq) / span
            if dq and len(dq) == 1:
                return 0.5 / elapsed
            fdq = self._family_arrivals.get(spec.repo_family)
            if fdq:
                return 0.25 * len(fdq) / elapsed
            return 0.0

    # --- Predictors (cold-start priors + online EWMA) ---

    def predict_fresh_ms(self, spec: ResourceSpec) -> float:
        with self.lock:
            if spec.node_id in self._node_build_ms:
                return max(50.0, self._node_build_ms[spec.node_id])
            if spec.kind == NodeKind.BUILD_ARTIFACT:
                k = (spec.repo_family, spec.dep_root, "build_artifact", spec.pm_name)
                if k in self._stats:
                    return max(50.0, self._stats[k].ewma_ms)
                return self.cfg.prior_build_step_ms
            for ak in ("warm_cache_build", "cold_build"):
                k = (spec.repo_family, spec.dep_root, ak, spec.pm_name)
                if k in self._stats:
                    return max(50.0, self._stats[k].ewma_ms)
            # Cold-start static linear prior
            n_pkgs = len(spec.lockfile_packages)
            est = self.cfg.prior_fresh_base_ms + self.cfg.prior_fresh_per_pkg_ms * n_pkgs
            if spec.has_build_step:
                est += self.cfg.prior_build_step_ms
            return est

    def predict_delta_ms(self, target_spec: ResourceSpec, jaccard: float) -> float:
        fresh = self.predict_fresh_ms(target_spec)
        with self.lock:
            k = (target_spec.repo_family, target_spec.dep_root, "delta_build", target_spec.pm_name)
            overhead = min(self.cfg.prior_delta_overhead_ms, 0.20 * fresh)
            dmin = min(self.cfg.prior_delta_min_ms, 0.10 * fresh)
            prior = max(
                dmin,
                (1.0 - max(0.0, min(1.0, jaccard))) * fresh + overhead,
            )
            if k in self._stats:
                entry = self._stats[k]
                obs = entry.ewma_ms
                # Sample-count empirical-Bayes shrinkage so real incremental/compaction costs
                # rapidly outweigh the naive cold-start prior (n=1 -> 0.67, n=2 -> 0.80, n=5 -> 0.91)
                w_obs = entry.n_samples / (entry.n_samples + 0.5)
                return max(1.0, w_obs * obs + (1.0 - w_obs) * prior)
            return prior

    def predict_alloc_bytes(self, spec: ResourceSpec) -> int:
        with self.lock:
            if spec.node_id in self._node_alloc_bytes:
                return max(4096, self._node_alloc_bytes[spec.node_id])
            for ak in ("warm_cache_build", "cold_build", "build_artifact", "compacted_delta_build", "delta_build"):
                k = (spec.repo_family, spec.dep_root, ak, spec.pm_name)
                if k in self._stats and self._stats[k].avg_alloc_bytes > 0:
                    return max(4096, int(self._stats[k].avg_alloc_bytes))
            # Conservative cold-start size prior (~250 KB per package, minimum 16 MB)
            return max(16 * 1024 * 1024, len(spec.lockfile_packages) * 256 * 1024)

    def predict_exec_ms(self, repo_family: str, pm_name: str = "npm") -> float:
        with self.lock:
            k = (repo_family, ".", "test", pm_name)
            if k in self._stats:
                return max(10.0, self._stats[k].ewma_ms)
            return self.cfg.prior_test_ms

    def predict_attach_ms(self, repo_family: str, pm_name: str = "npm") -> float:
        with self.lock:
            k = (repo_family, ".", "attach", pm_name)
            if k in self._stats:
                return max(1.0, self._stats[k].ewma_ms)
            return self.cfg.prior_attach_ms

    def predict_cleanup_ms(self, repo_family: str, pm_name: str = "npm") -> float:
        with self.lock:
            k = (repo_family, ".", "cleanup", pm_name)
            if k in self._stats:
                return max(1.0, self._stats[k].ewma_ms)
            return self.cfg.prior_cleanup_ms

    def _predict_best_build_s(
        self,
        node_id: str,
        rg: ResourceGraph,
        available_set: set[str],
    ) -> float:
        spec = rg.get_spec(node_id)
        fresh_ms = self.predict_fresh_ms(spec)
        if self.cfg.enable_rg_incremental and spec.supports_incremental:
            cands = rg.find_candidate_parents(node_id, resident_override=available_set)
            if cands:
                if not self.cfg.enable_costdb_parent_select:
                    pid, j = cands[0]
                    pnode = rg.get_node(pid)
                    depth = (pnode.overlay_depth + 1) if pnode is not None else 1
                    return (self.predict_delta_ms(spec, j) + self.cfg.depth_penalty_ms * depth) / 1000.0
                best_ms = fresh_ms
                for pid, j in cands[:4]:
                    pnode = rg.get_node(pid)
                    depth = (pnode.overlay_depth + 1) if pnode is not None else 1
                    cost_ms = self.predict_delta_ms(spec, j) + self.cfg.depth_penalty_ms * depth
                    if cost_ms < best_ms:
                        best_ms = cost_ms
                if best_ms < (1.0 - self.cfg.incremental_gain_margin) * fresh_ms:
                    return best_ms / 1000.0
        return fresh_ms / 1000.0

    # --- Unified Concurrent Foreground Makespan Simulator (Rev. 3.1 Section 3.3) ---

    def simulate_makespan(
        self,
        rg: ResourceGraph,
        resident_set: set[str],
        window_tasks: list[TaskRequest],
        now: float,
        fg_slots_free: list[float] | None = None,
        bg_slots_free: list[float] | None = None,
        inflight_ready_ts: dict[str, float] | None = None,
        first_bg_action: str | None = None,
        enable_p2: bool | None = None,
    ) -> float:
        """Simulate relative makespan (seconds from `now`) for visible window W.

        Supports:
          - F >= 1 concurrent foreground slots: s_i = max(a_i, free(w_i), r_i), makespan = max_i f_i
          - k >= 0 background P2 workers with Single-Flight dedup (each missing node built ONCE)
          - Dependency DAG ordering (required_parent_ids)
          - Incremental build speedup when a candidate parent is resident/available
        """
        if not window_tasks:
            return 0.0

        p2_on = self.cfg.enable_p2 if enable_p2 is None else enable_p2
        f_count = max(1, self.cfg.fg_concurrency)
        k_count = self.cfg.bg_workers if p2_on else 0

        fg_heap = list(fg_slots_free) if fg_slots_free else [now] * f_count
        if len(fg_heap) == 0:
            fg_heap = [now]
        heapq.heapify(fg_heap)

        bg_heap = list(bg_slots_free) if (bg_slots_free is not None and p2_on) else ([now] * k_count)
        heapq.heapify(bg_heap)

        ready_ts: dict[str, float] = {nid: now for nid in resident_set}
        if inflight_ready_ts:
            for nid, rts in inflight_ready_ts.items():
                if nid not in ready_ts:
                    ready_ts[nid] = max(now, rts)

        sim_available = set(resident_set)

        # Collect missing nodes in first-need topological order
        needed_order: list[str] = []
        seen_needed: set[str] = set()

        def _add_with_deps(nid: str) -> None:
            if nid in seen_needed:
                return
            node = rg.get_node(nid)
            if node is not None:
                for dep in node.spec.required_parent_ids:
                    _add_with_deps(dep)
            seen_needed.add(nid)
            needed_order.append(nid)

        for t in window_tasks:
            for nid in t.plan.ordered_node_ids:
                _add_with_deps(nid)

        if p2_on and len(bg_heap) > 0:
            # Build ordered queue for background workers
            bg_queue: list[str] = []
            if first_bg_action is not None and first_bg_action not in ready_ts:
                bg_queue.append(first_bg_action)
            for nid in needed_order:
                if nid not in ready_ts and nid not in bg_queue:
                    bg_queue.append(nid)

            for nid in bg_queue:
                if nid in ready_ts:
                    continue
                spec = rg.get_spec(nid)
                dep_ready = now
                for dep in spec.required_parent_ids:
                    dep_ready = max(dep_ready, ready_ts.get(dep, now))
                slot_free = heapq.heappop(bg_heap)
                start_t = max(slot_free, dep_ready)
                dur_s = self._predict_best_build_s(nid, rg, sim_available)
                end_t = start_t + dur_s
                ready_ts[nid] = end_t
                sim_available.add(nid)
                heapq.heappush(bg_heap, end_t)

        # Simulate concurrent foreground slots (F >= 1)
        max_finish = now
        for task in window_tasks:
            a_i = max(now, task.release_ts)
            w_free = heapq.heappop(fg_heap)

            if p2_on and len(bg_heap) > 0:
                r_i = max((ready_ts.get(nid, now) for nid in task.plan.ordered_node_ids), default=now)
                s_i = max(a_i, w_free, r_i)
            else:
                # Synchronous on-demand build inside foreground slot (Single-Flight across tasks)
                cur = max(a_i, w_free)
                for nid in task.plan.ordered_node_ids:
                    if nid in ready_ts:
                        cur = max(cur, ready_ts[nid])
                    else:
                        dur_s = self._predict_best_build_s(nid, rg, sim_available)
                        cur = cur + dur_s
                        ready_ts[nid] = cur
                        sim_available.add(nid)
                s_i = cur

            pm = task.plan.package_manager
            exec_s = (
                self.predict_attach_ms(task.plan.repo_family, pm)
                + self.predict_exec_ms(task.plan.repo_family, pm)
                + self.predict_cleanup_ms(task.plan.repo_family, pm)
            ) / 1000.0
            f_i = s_i + exec_s
            heapq.heappush(fg_heap, f_i)
            if f_i > max_finish:
                max_finish = f_i

        return max(0.0, max_finish - now)

    # --- Decision A: Eviction (LRU / GDSF / F11-E) ---

    def update_gdsf_on_access(self, rg: ResourceGraph, node_id: str) -> None:
        """Update GreedyDual-Size-Frequency priority H(u) = L + f(u) * c(u) / s(u)."""
        with self.lock, rg.lock:
            node = rg.nodes.get(node_id)
            if node is None:
                return
            c_s = (node.last_build_ms if node.last_build_ms > 0 else self.predict_fresh_ms(node.spec)) / 1000.0
            s_mb = max(0.001, node.allocated_bytes / (1024.0 * 1024.0))
            f = max(1, node.access_count)
            node.gdsf_priority = self._gdsf_clock_L + (f * c_s) / s_mb

    def select_eviction_set(
        self,
        rg: ResourceGraph,
        window_tasks: list[TaskRequest],
        now: float | None = None,
        fg_slots_free: list[float] | None = None,
        bg_slots_free: list[float] | None = None,
        inflight_ready_ts: dict[str, float] | None = None,
        policy_override: str | None = None,
    ) -> Optional[set[str]]:
        """Select the optimal physically closed evictable set S according to policy."""
        ts_now = time.monotonic() if now is None else now
        policy = policy_override or self.cfg.eviction_policy
        candidates = rg.enumerate_evictable_candidates(now=ts_now)
        if not candidates:
            return None

        if policy == "lru":
            # Prefer smallest closure with oldest max last_access_ts
            def _lru_key(s: set[str]) -> tuple[float, int, str]:
                with rg.lock:
                    max_ts = max(rg.nodes[nid].last_access_ts for nid in s)
                return (max_ts, len(s), sorted(s)[0])
            return min(candidates, key=_lru_key)

        if policy in ("gdsf", "w_gdsf"):
            # Classic GDSF and Window-aware GDSF (same H(S) and aging clock L;
            # w_gdsf strictly prioritizes evicting closures disjoint from visible window W)
            first_use_idx: dict[str, int] = {}
            if policy == "w_gdsf":
                for tidx, t in enumerate(window_tasks):
                    for nid in t.plan.ordered_node_ids:
                        if nid not in first_use_idx:
                            first_use_idx[nid] = tidx

            def _score_gdsf_closure_locked(s: set[str]) -> tuple[float, float]:
                reclaim = max(1, rg.reclaimable_bytes(s))
                max_h = 0.0
                max_ts = 0.0
                for nid in s:
                    n = rg.nodes[nid]
                    if n.gdsf_priority <= 0.0:
                        c_s = (n.last_build_ms if n.last_build_ms > 0 else self.predict_fresh_ms(n.spec)) / 1000.0
                        s_mb = max(0.001, n.allocated_bytes / (1024.0 * 1024.0))
                        n.gdsf_priority = self._gdsf_clock_L + (max(1, n.access_count) * c_s) / s_mb
                    if n.gdsf_priority > max_h:
                        max_h = n.gdsf_priority
                    if n.last_access_ts > max_ts:
                        max_ts = n.last_access_ts
                if len(s) > 1:
                    total_fc = sum(
                        max(1, rg.nodes[nid].access_count)
                        * ((rg.nodes[nid].last_build_ms or self.predict_fresh_ms(rg.nodes[nid].spec)) / 1000.0)
                        for nid in s
                    )
                    h_val = self._gdsf_clock_L + total_fc / max(0.001, reclaim / (1024.0 * 1024.0))
                else:
                    h_val = max_h
                return h_val, max_ts

            with self.lock, rg.lock:
                if policy == "gdsf":
                    scored: list[tuple[float, float, str, set[str]]] = []
                    for s in candidates:
                        h_val, max_ts = _score_gdsf_closure_locked(s)
                        scored.append((h_val, max_ts, sorted(s)[0], s))
                    scored.sort(key=lambda x: (x[0], x[1], x[2]))
                    chosen_h, _, _, chosen_s = scored[0]
                    self._gdsf_clock_L = max(self._gdsf_clock_L, chosen_h)
                    return chosen_s

                # policy == "w_gdsf"
                out_scored: list[tuple[float, float, str, set[str]]] = []
                in_scored: list[tuple[float, int, float, str, set[str]]] = []
                for s in candidates:
                    h_val, max_ts = _score_gdsf_closure_locked(s)
                    in_indices = [first_use_idx[nid] for nid in s if nid in first_use_idx]
                    if not in_indices:
                        out_scored.append((h_val, max_ts, sorted(s)[0], s))
                    else:
                        earliest_use = min(in_indices)
                        # Among in-window items with equal H, evict the one needed farthest in the future
                        in_scored.append((h_val, -earliest_use, max_ts, sorted(s)[0], s))

                if out_scored:
                    out_scored.sort(key=lambda x: (x[0], x[1], x[2]))
                    chosen_h, _, _, chosen_s = out_scored[0]
                else:
                    in_scored.sort(key=lambda x: (x[0], x[1], x[2], x[3]))
                    chosen_h, _, _, _, chosen_s = in_scored[0]
                self._gdsf_clock_L = max(self._gdsf_clock_L, chosen_h)
                return chosen_s

        # --- F11-E: Graph- + Cost- + P2-Aware Counterfactual Makespan Simulation Eviction ---
        sim_t0 = time.perf_counter()
        resident = rg.resident_node_ids()
        window_node_set: set[str] = set()
        for t in window_tasks:
            window_node_set.update(t.plan.ordered_node_ids)

        def _oob_loss_s(s: set[str], remain_set: set[str]) -> float:
            loss = 0.0
            for nid in s:
                spec = rg.get_spec(nid)
                lam = self._estimate_arrival_rate(spec, ts_now)
                p_oob = 1.0 - math.exp(-lam * self.cfg.oob_horizon_s) if lam > 0.0 else 0.0
                if p_oob <= 0.0:
                    continue
                t_reb = self._predict_best_build_s(nid, rg, remain_set)
                rho_oob = min(1.0, t_reb / max(1.0, self.cfg.hide_cap_s)) if self.cfg.enable_p2 else 1.0
                loss += p_oob * t_reb * rho_oob
            return loss

        # Stage 1: Coarse pre-filter when |C_evict| > M (non-double-counted single-rebuild upper bound)
        eval_cands = candidates
        if len(candidates) > self.cfg.eviction_coarse_top_m:
            coarse_scored: list[tuple[float, set[str]]] = []
            for s in candidates:
                reclaim = max(1, rg.reclaimable_bytes(s))
                remain = resident - s
                ub_win = sum(
                    self._predict_best_build_s(nid, rg, remain)
                    for nid in s
                    if nid in window_node_set
                )
                ub_total = ub_win + _oob_loss_s(s, remain)
                coarse_scored.append((ub_total / reclaim, s))
            coarse_scored.sort(key=lambda x: x[0])
            eval_cands = [s for _, s in coarse_scored[: self.cfg.eviction_coarse_top_m]]

        # Stage 2: Exact counterfactual Makespan simulation
        base_makespan = self.simulate_makespan(
            rg=rg,
            resident_set=resident,
            window_tasks=window_tasks,
            now=ts_now,
            fg_slots_free=fg_slots_free,
            bg_slots_free=bg_slots_free,
            inflight_ready_ts=inflight_ready_ts,
        )

        best_key: tuple[float, float, int, str] | None = None
        best_set: set[str] | None = None
        for s in eval_cands:
            reclaim = rg.reclaimable_bytes(s)
            if reclaim <= 0:
                continue
            remain = resident - s
            cf_makespan = self.simulate_makespan(
                rg=rg,
                resident_set=remain,
                window_tasks=window_tasks,
                now=ts_now,
                fg_slots_free=fg_slots_free,
                bg_slots_free=bg_slots_free,
                inflight_ready_ts=inflight_ready_ts,
            )
            delta_win = max(0.0, cf_makespan - base_makespan)
            # Single-Flight background rebuild work consumed if evicted while needed in window W:
            # Prevents treating parallel background rebuilds of small expensive artifacts (e.g. 13MB/80s)
            # as zero-cost when another task already stalls the critical path, while strictly preserving
            # both Single-Flight anti-double-counting and P2 hide-ability preference!
            bg_work_win = sum(
                self._predict_best_build_s(nid, rg, remain)
                for nid in s
                if nid in window_node_set
            )
            oob_loss = _oob_loss_s(s, remain)
            # Value(S) in effective seconds of critical + worker-capacity wait saved per physical byte
            value_per_byte = (delta_win + self.cfg.bg_work_penalty_beta * bg_work_win + oob_loss) / float(reclaim)
            with rg.lock:
                max_ts = max(rg.nodes[nid].last_access_ts for nid in s)
            # Minimize value_per_byte; tie-break by oldest last_access_ts, then largest reclaimable bytes
            key = (round(value_per_byte, 12), max_ts, -reclaim, sorted(s)[0])
            if best_key is None or key < best_key:
                best_key = key
                best_set = s

        with self.lock:
            self.sim_calls += 1
            self.sim_total_s += time.perf_counter() - sim_t0
        return best_set

    # --- Decision B: Lowest-Predicted-Cost Parent Selection (Rev. 3.1 Section 3.5) ---

    def select_build_parent(
        self,
        rg: ResourceGraph,
        target_node_id: str,
    ) -> Optional[tuple[str, float]]:
        """Select lowest predicted cost candidate parent p*, or None to build fresh."""
        if not self.cfg.enable_rg_incremental:
            return None
        spec = rg.get_spec(target_node_id)
        if not spec.supports_incremental or spec.kind != NodeKind.DEP_ROOT or spec.is_whole_tree:
            return None
        cands = rg.find_candidate_parents(target_node_id)
        if not cands:
            return None

        # Independent ablation toggle: without CostDB parent selection, greedily pick
        # the highest-Jaccard resident candidate (already sorted descending by Jaccard).
        if not self.cfg.enable_costdb_parent_select:
            return cands[0]

        fresh_cost = self.predict_fresh_ms(spec)
        depth_pen = min(self.cfg.depth_penalty_ms, 0.05 * fresh_cost)
        best_parent: Optional[tuple[str, float]] = None
        best_cost = float("inf")
        for pid, jaccard in cands:
            pnode = rg.get_node(pid)
            if pnode is None:
                continue
            cost = self.predict_delta_ms(spec, jaccard) + depth_pen * (pnode.overlay_depth + 1)
            if cost < best_cost:
                best_cost = cost
                best_parent = (pid, jaccard)

        if best_parent is not None and best_cost < (1.0 - self.cfg.incremental_gain_margin) * fresh_cost:
            return best_parent
        return None

    # --- Decision C: Receding-Horizon Concurrent Makespan Dispatch (Rev. 3.1 Section 3.6) ---

    def select_next_bg_action(
        self,
        rg: ResourceGraph,
        window_tasks: list[TaskRequest],
        inflight_ready_ts: dict[str, float],
        fg_slots_free: list[float],
        bg_slots_free: list[float],
        now: float | None = None,
        budget_tight: bool = False,
    ) -> Optional[str]:
        """Select next unready, non-inflight, dependency-ready node for a free background worker."""
        ts_now = time.monotonic() if now is None else now
        resident = rg.resident_node_ids()
        unavailable = resident | set(inflight_ready_ts.keys())

        # Collect all unready, non-inflight nodes whose required_parent_ids are already READY
        # in first-need order across visible window W
        first_need_ready: list[str] = []
        seen: set[str] = set()
        for t in window_tasks:
            for nid in t.plan.ordered_node_ids:
                if nid in seen or nid in unavailable:
                    continue
                node = rg.get_node(nid)
                if node is None:
                    continue
                if all(dep in resident for dep in node.spec.required_parent_ids):
                    seen.add(nid)
                    first_need_ready.append(nid)

        if not first_need_ready:
            return None

        a_fn = first_need_ready[0]
        if not self.cfg.enable_costdb_dispatch or len(first_need_ready) == 1:
            return a_fn

        # Under tight cache pressure, restrict jump-ahead candidates to the immediate
        # near horizon (first 3 missing nodes) so speculative prefetching for far-future
        # tasks does not evict warm entries needed by imminent tasks!
        if budget_tight:
            a_cand = first_need_ready[:3]
        else:
            # Compact candidate set A_cand = first 6 first-need U top 4 heaviest estimated build
            top_first = first_need_ready[:6]
            by_heavy = sorted(
                first_need_ready,
                key=lambda nid: -self._predict_best_build_s(nid, rg, resident),
            )[:4]
            a_cand = list(dict.fromkeys(top_first + by_heavy))

        mk_fn = self.simulate_makespan(
            rg=rg,
            resident_set=resident,
            window_tasks=window_tasks,
            now=ts_now,
            fg_slots_free=fg_slots_free,
            bg_slots_free=bg_slots_free,
            inflight_ready_ts=inflight_ready_ts,
            first_bg_action=a_fn,
            enable_p2=True,
        )

        best_action = a_fn
        best_mk = mk_fn
        for a in a_cand:
            if a == a_fn:
                continue
            mk = self.simulate_makespan(
                rg=rg,
                resident_set=resident,
                window_tasks=window_tasks,
                now=ts_now,
                fg_slots_free=fg_slots_free,
                bg_slots_free=bg_slots_free,
                inflight_ready_ts=inflight_ready_ts,
                first_bg_action=a,
                enable_p2=True,
            )
            if mk < best_mk:
                best_mk = mk
                best_action = a

        gain = mk_fn - best_mk
        threshold = max(
            self.cfg.dispatch_hysteresis_abs_s,
            self.cfg.dispatch_hysteresis_rel * mk_fn,
        )
        if best_action != a_fn and gain > threshold:
            return best_action
        return a_fn
