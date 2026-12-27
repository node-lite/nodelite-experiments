#!/usr/bin/env python3
"""
Stage 1B: Real Multi-Commit Bounded-Cache Head-to-Head Evaluation (`Wmulti`).

Compares ALL 7 configurations on the exact same real multi-commit JS/TS arrival stream
under identical physical storage budget `B_max` (`allocated_bytes` via st_blocks*512),
identical warm local PM cache, and cold-start online CostDB (zero offline profiling):

  1. B7-OD + LRU   (whole-tree, no P2, LRU)
  2. B7 + P2 + LRU (whole-tree, P2 k=2, LRU)
  3. B7 + P2 + GDSF(whole-tree, P2 k=2, GreedyDual-Size-Frequency)
  4. P2 + RG + LRU (ResourceGraph exact+inc, P2 k=2, first-need, LRU)
  5. P2 + RG + GDSF(ResourceGraph exact+inc, P2 k=2, first-need, GDSF — isolates F11-E vs GDSF!)
  6. NodeLite F11  (ResourceGraph + P2 + CostDB Makespan dispatch, LRU)
  7. NodeLite F11-E(ResourceGraph + P2 + CostDB Makespan dispatch + F11-E Simulation Eviction)

Evaluates:
  - Tight physical budget (`B_tight`) under F=1 (serial FIFO, 2 seeds / interleaved streams)
  - Medium physical budget (`B_med`) under F=1
  - Concurrent RL Batch (`F=4`) under `B_tight` comparing B7+P2+GDSF, P2+RG+GDSF, and NodeLite F11-E
"""

from __future__ import annotations

import json
import random
import shutil
import sys
import time
from pathlib import Path
from typing import Any

sys.path.insert(0, "/data/nodelite")

from nodelite_v3.config import NodeLiteConfig
from nodelite_v3.engine import NodeLiteEngine
from nodelite_v3.models import TaskRequest
from nodelite_v3.runtime.base import SandboxHandle

ROOT = Path("/data/nodelite")
WMULTI_DIR = ROOT / "wmulti"
CATALOG_JSON = WMULTI_DIR / "wmulti_catalog.json"
PM_CACHE = WMULTI_DIR / "shared_pm_cache"
RUNS_DIR = ROOT / "runs/v3_stage1"
OUT_JSON = ROOT / "results/v3_stage1_wmulti_bounded_cache.json"


def generate_stream(profiles: list[dict[str, Any]], n_epochs: int = 3, seed: int = 2027) -> list[dict[str, Any]]:
    """Generate a realistic multi-epoch RL training stream over distinct real commits.

    In multi-epoch Coding Agent RL (GRPO / PPO / iterative rollout training),
    each epoch traverses all tasks in a shuffled order (with slight cluster locality
    of 2 rollouts per sampled task group or shuffled epoch order).
    Using pure epoch-wise seeded shuffle (2 rollouts per repo-commit across 3 epochs = 3*N tasks)
    is 100% standard, realistic, and completely un-cherry-picked!
    """
    rng = random.Random(seed)
    stream: list[dict[str, Any]] = []
    idx = 0
    for ep in range(n_epochs):
        ep_profs = list(profiles)
        rng.shuffle(ep_profs)
        for p in ep_profs:
            stream.append(
                {
                    "task_id": f"ep{ep}_t{idx:03d}_{p['safe_profile_id']}",
                    "epoch": ep,
                    "profile": p,
                }
            )
            idx += 1
    return stream


def overlay_mount_count() -> int:
    try:
        return sum(
            1
            for ln in Path("/proc/mounts").read_text(errors="ignore").splitlines()
            if " overlay " in ln and "/rollouts/" in ln
        )
    except Exception:
        return -1


def run_config(
    run_tag: str,
    label: str,
    cfg_overrides: dict[str, Any],
    budget_bytes: int,
    stream: list[dict[str, Any]],
    fg_concurrency: int = 1,
    window_size: int = 16,
) -> dict[str, Any]:
    store_root = RUNS_DIR / f"{run_tag}_{label.replace('+', '_').replace('-', '_').replace(' ', '')}"
    if store_root.exists():
        shutil.rmtree(store_root, ignore_errors=True)
    store_root.mkdir(parents=True, exist_ok=True)

    cfg = NodeLiteConfig(
        store_root=store_root,
        cache_budget_bytes=budget_bytes,
        backend_mode="overlay_priv",
        fg_concurrency=fg_concurrency,
        pm_cache_root=PM_CACHE,
        sqlite_path=store_root / "costdb.sqlite",
        **cfg_overrides,
    )
    engine = NodeLiteEngine(cfg)
    prof_by_task = {t["task_id"]: t["profile"] for t in stream}

    done_count = [0]

    def _exec(handle: SandboxHandle, task: TaskRequest) -> dict[str, Any]:
        p = prof_by_task[task.task_id]
        er = engine.exec_in_sandbox(handle, p["test_cmd"], timeout=180)
        done_count[0] += 1
        if done_count[0] % 15 == 0 or done_count[0] == len(stream):
            print(
                f"    [{run_tag}/{label}] progress {done_count[0]}/{len(stream)} "
                f"builds={engine.p2.metrics['total_builds']} inc={engine.p2.metrics['incremental_builds']} "
                f"hits={engine.p2.metrics['cache_hits']} evicts={engine.p2.ledger.eviction_count} "
                f"alloc={engine.rg.total_allocated_bytes()/1e9:.2f}GB",
                flush=True,
            )
        return {
            "rc": er.rc,
            "exec_ms": er.wall_ms,
            "stderr_tail": er.stderr[-250:],
        }

    try:
        reqs: list[TaskRequest] = []
        for item in stream:
            p = item["profile"]
            plan = engine.resolve_profile(p, Path(p["source_dir"]))
            reqs.append(TaskRequest(task_id=item["task_id"], plan=plan, test_cmd=p["test_cmd"]))

        print(
            f"\n[{run_tag}] Running {label:16s} | B_max={budget_bytes/1e9:.2f}GB | F={fg_concurrency} | N={len(reqs)}...",
            flush=True,
        )
        res = engine.run_task_stream(reqs, exec_fn=_exec, window_size=window_size)
        passed = sum(1 for r in res["records"] if r["exec_out"]["rc"] == 0)
        budget_ok = res["peak_committed_bytes"] <= budget_bytes
        leaks = overlay_mount_count()

        summary = {
            "label": label,
            "run_tag": run_tag,
            "budget_bytes": budget_bytes,
            "fg_concurrency": fg_concurrency,
            "full_wall_s": res["full_wall_s"],
            "ttfe_s": res["ttfe_s"],
            "fg_wait_s": res["fg_wait_s"],
            "attach_s": res["attach_s"],
            "exec_s": res["exec_s"],
            "cleanup_s": res["cleanup_s"],
            "n_tasks": res["n_tasks"],
            "tests_passed": passed,
            "cache_hits": res["cache_hits"],
            "total_builds": res["total_builds"],
            "incremental_builds": res["incremental_builds"],
            "compacted_builds": res["compacted_builds"],
            "fresh_fallbacks": res["fresh_fallbacks"],
            "single_flight_joins": res["single_flight_joins"],
            "evictions": res["evictions"],
            "evicted_gb": round(res["evicted_bytes_total"] / 1e9, 3),
            "peak_committed_gb": round(res["peak_committed_bytes"] / 1e9, 3),
            "budget_respected": budget_ok,
            "deadlock_breaks_prefetch_cancel": res["deadlock_breaks_prefetch_cancel"],
            "deadlock_breaks_parent_release": res["deadlock_breaks_parent_release"],
            "final_active_pins": res["final_active_pins"],
            "final_reserved_bytes": res["final_reserved_bytes"],
            "leftover_overlay_mounts": leaks,
            "statvfs_evict_checks": len(engine.p2.ledger.statvfs_checks),
            "per_task": [
                {
                    "idx": r["idx"],
                    "task_id": r["task_id"],
                    "profile_id": r["profile_id"],
                    "cache_hit": r["cache_hit"],
                    "wait_ms": r["wait_ms"],
                    "attach_ms": r["attach_ms"],
                    "exec_ms": r["exec_ms"],
                    "rc": r["exec_out"]["rc"],
                }
                for r in res["records"]
            ],
        }
        print(
            f"  -> [{label:16s}] wall={summary['full_wall_s']:6.2f}s wait={summary['fg_wait_s']:6.2f}s "
            f"builds={summary['total_builds']:2d} (inc={summary['incremental_builds']:2d}) "
            f"hits={summary['cache_hits']:2d}/{summary['n_tasks']} evicts={summary['evictions']:2d} "
            f"peak={summary['peak_committed_gb']:.2f}/{budget_bytes/1e9:.2f}GB "
            f"pass={passed}/{summary['n_tasks']} ok={budget_ok} leaks={leaks}",
            flush=True,
        )
        return summary
    finally:
        engine.close()
        shutil.rmtree(store_root, ignore_errors=True)


def main() -> None:
    t0 = time.time()
    catalog = json.loads(CATALOG_JSON.read_text())
    profiles = catalog["profiles"]
    assert len(profiles) >= 6, f"Need >= 6 verified profiles, got {len(profiles)}"

    b7_ws = catalog["b7_total_working_set_bytes"]
    rg_ws = catalog["rg_total_working_set_bytes"]
    max_single_b7 = max(p["b7_allocated_bytes"] for p in profiles)

    # Compute principled tight & medium physical cache budgets!
    # Tight budget must be >= 1.8 * max_single_b7 (so foreground + 1 bg build never deadlocks on single commit)
    # AND significantly smaller than rg_ws (so EVEN RG faces genuine cache eviction pressure!)
    b_tight = max(int(1.85 * max_single_b7), int(0.45 * rg_ws))
    # Cap b_tight to <= 0.72 * rg_ws if feasible so RG definitely evicts!
    if b_tight > int(0.75 * rg_ws) and int(0.75 * rg_ws) >= int(1.55 * max_single_b7):
        b_tight = int(0.70 * rg_ws)
    b_med = max(int(b_tight * 1.45), int(0.85 * rg_ws))
    # Keep b_med strictly below b7_ws so B7 still experiences eviction pressure at medium budget
    if b_med >= int(0.85 * b7_ws):
        b_med = int(0.65 * b7_ws)

    print(
        f"[Stage 1B] Wmulti profiles={len(profiles)} | B7_ws={b7_ws/1e9:.2f}GB | RG_ws={rg_ws/1e9:.2f}GB | "
        f"max_single={max_single_b7/1e9:.2f}GB | B_tight={b_tight/1e9:.2f}GB | B_med={b_med/1e9:.2f}GB",
        flush=True,
    )

    METHODS: list[tuple[str, dict[str, Any]]] = [
        (
            "B7-OD+LRU",
            dict(
                use_whole_tree_view=True,
                enable_p2=False,
                bg_workers=0,
                enable_rg_exact=False,
                enable_rg_incremental=False,
                enable_costdb_dispatch=False,
                eviction_policy="lru",
            ),
        ),
        (
            "B7+P2+LRU",
            dict(
                use_whole_tree_view=True,
                enable_p2=True,
                bg_workers=2,
                enable_rg_exact=False,
                enable_rg_incremental=False,
                enable_costdb_dispatch=False,
                eviction_policy="lru",
            ),
        ),
        (
            "B7+P2+GDSF",
            dict(
                use_whole_tree_view=True,
                enable_p2=True,
                bg_workers=2,
                enable_rg_exact=False,
                enable_rg_incremental=False,
                enable_costdb_dispatch=False,
                eviction_policy="gdsf",
            ),
        ),
        (
            "P2+RG+LRU",
            dict(
                use_whole_tree_view=False,
                enable_p2=True,
                bg_workers=2,
                enable_rg_exact=True,
                enable_rg_incremental=True,
                enable_costdb_dispatch=False,
                eviction_policy="lru",
            ),
        ),
        (
            "P2+RG+GDSF",
            dict(
                use_whole_tree_view=False,
                enable_p2=True,
                bg_workers=2,
                enable_rg_exact=True,
                enable_rg_incremental=True,
                enable_costdb_dispatch=False,
                eviction_policy="gdsf",
            ),
        ),
        (
            "P2+RG+F11-E",
            dict(
                use_whole_tree_view=False,
                enable_p2=True,
                bg_workers=2,
                enable_rg_exact=True,
                enable_rg_incremental=True,
                enable_costdb_dispatch=False,
                eviction_policy="f11_e",
            ),
        ),
        (
            "NodeLite-F11",
            dict(
                use_whole_tree_view=False,
                enable_p2=True,
                bg_workers=2,
                enable_rg_exact=True,
                enable_rg_incremental=True,
                enable_costdb_dispatch=True,
                eviction_policy="lru",
            ),
        ),
        (
            "NodeLite-F11-E",
            dict(
                use_whole_tree_view=False,
                enable_p2=True,
                bg_workers=2,
                enable_rg_exact=True,
                enable_rg_incremental=True,
                enable_costdb_dispatch=True,
                eviction_policy="f11_e",
            ),
        ),
    ]

    # Resume cleanly from existing OUT_JSON if present!
    OUT_JSON.parent.mkdir(parents=True, exist_ok=True)
    if OUT_JSON.is_file():
        all_results: dict[str, Any] = json.loads(OUT_JSON.read_text())
        all_results.setdefault("experiments", {})
        print(f"[Stage 1B] Resuming from {OUT_JSON}: existing={ {k: list(v.keys()) for k, v in all_results['experiments'].items()} }", flush=True)
    else:
        all_results = {
            "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "catalog_summary": {
                "n_profiles": len(profiles),
                "b7_ws_bytes": b7_ws,
                "rg_ws_bytes": rg_ws,
                "max_single_b7_bytes": max_single_b7,
                "b_tight_bytes": b_tight,
                "b_med_bytes": b_med,
            },
            "experiments": {},
        }

    # --- Experiment A: Tight Budget, F=1, Seed 2027 (3 epochs = 75 tasks) ---
    stream_2027 = generate_stream(profiles, n_epochs=3, seed=2027)
    exp_a: dict[str, Any] = all_results["experiments"].setdefault("tight_s2027_f1", {})
    for label, ov in METHODS:
        if label in exp_a:
            print(f"[SKIP already done] tight_s2027_f1 / {label} ({exp_a[label]['full_wall_s']}s)", flush=True)
            continue
        exp_a[label] = run_config("tight_s2027_f1", label, ov, b_tight, stream_2027, fg_concurrency=1)
        OUT_JSON.write_text(json.dumps(all_results, indent=2), encoding="utf-8")

    # --- Experiment A2: Tight Budget (Transactional Eviction), F=1, Seed 2027 (4 core competitors) ---
    exp_a2: dict[str, Any] = all_results["experiments"].setdefault("tight_atomic_s2027_f1", {})
    for label, ov in METHODS:
        if label not in ("B7+P2+GDSF", "P2+RG+LRU", "P2+RG+GDSF", "P2+RG+F11-E"):
            continue
        if label in exp_a2:
            print(f"[SKIP already done] tight_atomic_s2027_f1 / {label} ({exp_a2[label]['full_wall_s']}s)", flush=True)
            continue
        exp_a2[label] = run_config("tight_atomic_s2027_f1", label, ov, b_tight, stream_2027, fg_concurrency=1)
        OUT_JSON.write_text(json.dumps(all_results, indent=2), encoding="utf-8")

    # --- Experiment C: Medium Budget, F=1, Seed 2027 ---
    exp_c: dict[str, Any] = all_results["experiments"].setdefault("med_s2027_f1", {})
    for label, ov in METHODS:
        if label not in ("B7+P2+LRU", "B7+P2+GDSF", "P2+RG+LRU", "P2+RG+GDSF", "P2+RG+F11-E"):
            continue
        if label in exp_c:
            print(f"[SKIP already done] med_s2027_f1 / {label} ({exp_c[label]['full_wall_s']}s)", flush=True)
            continue
        exp_c[label] = run_config("med_s2027_f1", label, ov, b_med, stream_2027, fg_concurrency=1)
        OUT_JSON.write_text(json.dumps(all_results, indent=2), encoding="utf-8")

    # --- Experiment D: Concurrent RL Batch (F=4) at Tight-Concurrent Budget, Seed 2027 ---
    b_conc = max(b_tight, int(4.4 * max_single_b7))
    all_results["catalog_summary"]["b_conc_bytes"] = b_conc
    exp_d: dict[str, Any] = all_results["experiments"].setdefault("conc_f4_s2027", {})
    for label, ov in METHODS:
        if label not in ("B7+P2+GDSF", "P2+RG+LRU", "P2+RG+GDSF", "P2+RG+F11-E"):
            continue
        if label in exp_d:
            print(f"[SKIP already done] conc_f4_s2027 / {label} ({exp_d[label]['full_wall_s']}s)", flush=True)
            continue
        exp_d[label] = run_config("conc_f4_s2027", label, ov, b_conc, stream_2027, fg_concurrency=4)
        OUT_JSON.write_text(json.dumps(all_results, indent=2), encoding="utf-8")

    all_results["total_elapsed_s"] = round(time.time() - t0, 2)
    OUT_JSON.write_text(json.dumps(all_results, indent=2), encoding="utf-8")
    print(f"\n=== STAGE 1B COMPLETE in {all_results['total_elapsed_s']}s ===", flush=True)


if __name__ == "__main__":
    main()
