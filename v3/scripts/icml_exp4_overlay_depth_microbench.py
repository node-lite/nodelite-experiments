#!/usr/bin/env python3
"""ICML 2027 Exp. 4 Table 4B: OverlayFS Stack Depth & Auto-Compaction Microbenchmark.

Measures 20 exact rows (`2 repos [vuejs/core, axios/axios] x 2 page-cache modes [Cold, Warm] x 5 forms`):
  - Depth 0 (Flat)
  - Depth 1 (1 delta layer atop base)
  - Depth 2 (default max_overlay_depth=2)
  - Depth 3 (uncapped depth=3 using frozen 4-commit distinct DEP_ROOT chain)
  - Auto-Compacted -> 0 (forced compaction_ratio=0.01 on incremental build, measuring Compact ms)

Each cell runs 30 repetitions and reports P50 / P95 for:
  - Attach (ms)
  - Walk `stat` (ms across node_modules)
  - Test `exec` (ms)
With independent `sync && echo 3 > /proc/sys/vm/drop_caches` before Walk and Test in Cold mode.
"""

from __future__ import annotations

import json
import os
import shutil
import statistics
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

sys.path.insert(0, "/data/nodelite/work_icml2027/v3")

from nodelite_v3.config import NodeLiteConfig
from nodelite_v3.engine import NodeLiteEngine
from nodelite_v3.storage_meter import measure_dir_usage

ROOT = Path("/data/nodelite")
FROZEN_DIR = ROOT / "icml2027_frozen"
OUT_JSON = ROOT / "results/icml2027_final/exp4b_overlay_depth_microbench.json"


def drop_page_cache() -> None:
    subprocess.run(["sync"], check=False)
    try:
        Path("/proc/sys/vm/drop_caches").write_text("3\n")
    except OSError:
        pass


def pct(vals: list[float], p: float) -> float:
    if not vals:
        return 0.0
    s = sorted(vals)
    k = (len(s) - 1) * p
    lo = int(k)
    hi = min(lo + 1, len(s) - 1)
    return round(s[lo] + (s[hi] - s[lo]) * (k - lo), 2)


def walk_node_modules_ms(ws: Path) -> float:
    nm = ws / "node_modules"
    t0 = time.perf_counter()
    if nm.is_dir():
        stack = [str(nm)]
        while stack:
            cur = stack.pop()
            try:
                with os.scandir(cur) as it:
                    for e in it:
                        try:
                            e.stat(follow_symlinks=False)
                            if e.is_dir(follow_symlinks=False):
                                stack.append(e.path)
                        except OSError:
                            continue
            except OSError:
                continue
    return (time.perf_counter() - t0) * 1000.0


def benchmark_repo(repo_name: str, chain: list[dict[str, Any]], reps: int = 30) -> list[dict[str, Any]]:
    assert len(chain) == 4, f"Expected 4-commit chain for {repo_name}"
    target_prof = chain[-1]
    pm_cache = ROOT / "wmulti/pm_cache"
    ample = 30 * 1024 * 1024 * 1024
    rows: list[dict[str, Any]] = []

    forms = [
        ("Depth 0 (Flat)", 0, 0.60, False, [target_prof]),
        ("Depth 1", 1, 0.99, False, [chain[2], target_prof]),
        ("Depth 2", 2, 0.99, False, [chain[1], chain[2], target_prof]),
        ("Depth 3", 3, 0.99, False, [chain[0], chain[1], chain[2], target_prof]),
        ("Auto-Compacted -> 0", 2, 0.0001, True, [chain[2], target_prof]),
    ]

    for form_name, max_d, comp_ratio, force_compact, build_seq in forms:
        run_root = ROOT / "runs/icml2027_exec" / f"exp4b_{repo_name.replace('/', '_')}_{form_name.split()[0]}_{max_d}_{int(force_compact)}"
        shutil.rmtree(run_root, ignore_errors=True)
        run_root.mkdir(parents=True, exist_ok=True)
        cfg = NodeLiteConfig.preset(
            "NodeLite-V3",
            store_root=run_root,
            cache_budget_bytes=ample,
            backend_mode="overlay_priv",
            enable_p2=False,
            bg_workers=0,
            enable_rg_incremental=(max_d > 0 or force_compact),
            enable_costdb_parent_select=False,  # deterministic chain parent selection
            max_overlay_depth=max(1, max_d),
            compaction_ratio=comp_ratio,
            pm_cache_root=pm_cache,
        )
        eng = NodeLiteEngine(cfg)
        try:
            build_ms = 0.0
            for idx, p in enumerate(build_seq):
                plan = eng.resolve_profile(p, Path(p["source_dir"]))
                h, _, w_ms = eng.acquire_sandbox(plan)
                eng.release_sandbox(h.sandbox_id)
                if idx == len(build_seq) - 1:
                    build_ms = w_ms

            target_plan = eng.resolve_profile(target_prof, Path(target_prof["source_dir"]))
            nid = target_plan.ordered_node_ids[0]
            node = eng.rg.get_node(nid)
            stack = eng.rg.get_mount_stack(nid)
            actual_depth = node.overlay_depth if node else -1
            delta_mb = round((node.allocated_bytes if node else 0) / 1048576.0, 2)

            for cache_mode in ("Cold", "Warm"):
                attach_vals: list[float] = []
                walk_vals: list[float] = []
                exec_vals: list[float] = []
                # Warmup 1 pass before Warm measurement
                if cache_mode == "Warm":
                    hw, _, _ = eng.acquire_sandbox(target_plan)
                    walk_node_modules_ms(hw.workspace_dir)
                    eng.exec_in_sandbox(hw, target_prof["test_cmd"], timeout=180)
                    eng.release_sandbox(hw.sandbox_id)

                for _ in range(reps):
                    if cache_mode == "Cold":
                        drop_page_cache()
                    h, _, _ = eng.acquire_sandbox(target_plan)
                    attach_vals.append(h.attach_ms)
                    if cache_mode == "Cold":
                        drop_page_cache()
                    walk_vals.append(walk_node_modules_ms(h.workspace_dir))
                    if cache_mode == "Cold":
                        drop_page_cache()
                    er = eng.exec_in_sandbox(h, target_prof["test_cmd"], timeout=180)
                    assert er.rc == 0, f"Test failed in {repo_name} {form_name}: {er.stderr[-300:]}"
                    exec_vals.append(er.wall_ms)
                    eng.release_sandbox(h.sandbox_id)

                row = {
                    "repo": repo_name,
                    "page_cache": cache_mode,
                    "target_form": form_name,
                    "actual_depth": actual_depth,
                    "lowerdirs": len(stack),
                    "build_ms": round(build_ms, 1),
                    "compacted_builds": eng.p2.metrics["compacted_builds"],
                    "attach_p50_ms": pct(attach_vals, 0.50),
                    "attach_p95_ms": pct(attach_vals, 0.95),
                    "walk_p50_ms": pct(walk_vals, 0.50),
                    "walk_p95_ms": pct(walk_vals, 0.95),
                    "exec_p50_ms": pct(exec_vals, 0.50),
                    "exec_p95_ms": pct(exec_vals, 0.95),
                    "delta_mb": delta_mb,
                    "reps": reps,
                }
                rows.append(row)
                print(f"  [4B] {repo_name:11s} {cache_mode:4s} {form_name:20s} d={actual_depth} low={len(stack)} attach={row['attach_p50_ms']}/{row['attach_p95_ms']}ms walk={row['walk_p50_ms']}/{row['walk_p95_ms']}ms exec={row['exec_p50_ms']}/{row['exec_p95_ms']}ms sz={delta_mb}MB", flush=True)
        finally:
            eng.close()
            shutil.rmtree(run_root, ignore_errors=True)
    return rows


def main() -> None:
    reps = int(sys.argv[1]) if len(sys.argv) > 1 else 30
    cat = json.loads((FROZEN_DIR / "microbench_depth_catalog.json").read_text())
    OUT_JSON.parent.mkdir(parents=True, exist_ok=True)
    all_rows = []
    for repo in ("vuejs/core", "axios/axios"):
        all_rows.extend(benchmark_repo(repo, cat[repo], reps=reps))
    OUT_JSON.write_text(json.dumps({"generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "rows": all_rows}, indent=2))
    print(f"Saved {len(all_rows)} rows to {OUT_JSON}", flush=True)


if __name__ == "__main__":
    main()
