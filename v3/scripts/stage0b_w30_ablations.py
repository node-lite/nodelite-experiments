#!/usr/bin/env python3
"""
Stage 0B: Controlled Single-Version W30 Ablations through Unified NodeLite V3 Engine.

Runs ALL 6 controlled ablation configurations on the exact 30 SWE-smith JS/TS tasks
(8 repos: dayjs, axios, redux-saga, pdfkit, emotion, ws, async, audiobookshelf) under
identical warm local PM cache (eliminating internet jitter while still performing full
real installs/builds from scratch with empty store/layers/ per run!):

  1. B7-OD  (whole-tree view, NO P2 background workers, synchronous on-demand)
  2. B7+P2  (whole-tree view, P2 k=2, first-need dispatch)
  3. F00    (decomposed layers, P2 k=2, NO RG exact sharing, NO CostDB dispatch)
  4. F10    (decomposed layers, P2 k=2, RG exact sharing ON, NO CostDB dispatch)
  5. F01    (decomposed layers, P2 k=2, NO RG exact sharing, CostDB Makespan dispatch ON)
  6. F11    (decomposed layers, P2 k=2, RG exact sharing ON, CostDB Makespan dispatch ON)
  7. F11-warm (same as F11, with warm CostDB EWMA learned from prior run — tests dispatch ceiling)

Every single task applies the real bug patch, executes targeted Mocha/Jest tests,
and verifies exact match against reference_failures.
"""

from __future__ import annotations

import json
import shutil
import statistics
import sys
import time
from pathlib import Path
from typing import Any

sys.path.insert(0, "/data/nodelite")

from nodelite_v3.config import NodeLiteConfig
from nodelite_v3.engine import NodeLiteEngine
from nodelite_v3.models import TaskRequest
from nodelite_v3.parsers import parse_jest_json, parse_mocha_json
from nodelite_v3.runtime.base import SandboxHandle

ROOT = Path("/data/nodelite")
INPUT_DIR = ROOT / "repos/experiment_result/20261127-CTDP-p6-fresh-state/input"
SOURCES_DIR = ROOT / "sources"
WS_LOCK = ROOT / "locks/ws_package-lock.json"
RUNS_DIR = ROOT / "runs/v3_stage0b"
SHARED_PM_CACHE = RUNS_DIR / "shared_pm_cache"
OUT_JSON = ROOT / "results/v3_stage0b_w30_ablations.json"


def load_w30() -> tuple[dict[str, dict], list[dict[str, Any]]]:
    profiles: dict[str, dict] = {}
    for line in (INPUT_DIR / "profile_manifest.jsonl").read_text().splitlines():
        if line.strip():
            p = json.loads(line)
            profiles[p["profile_id"]] = p

    selected_raw = json.loads((INPUT_DIR / "selected_tasks.json").read_text())
    patch_by_id: dict[str, dict] = {}
    for pid, items in selected_raw.items():
        for it in items:
            patch_by_id[it["instance_id"]] = it

    manifest_by_id: dict[str, dict] = {}
    for line in (INPUT_DIR / "task_manifest.jsonl").read_text().splitlines():
        if line.strip():
            m = json.loads(line)
            manifest_by_id[m["task_id"]] = m

    order_raw = json.loads((INPUT_DIR / "task_order.json").read_text())
    order_ids = order_raw["task_order"] if isinstance(order_raw, dict) else order_raw

    tasks: list[dict[str, Any]] = []
    for tid in order_ids:
        if isinstance(tid, dict):
            tid = tid.get("task_id") or tid["instance_id"]
        m = manifest_by_id[tid]
        sel = patch_by_id[tid]
        prof = profiles[m["profile_id"]]
        tasks.append(
            {
                "task_id": tid,
                "profile": prof,
                "source_dir": SOURCES_DIR / prof["safe_profile_id"],
                "patch": sel["patch"],
                "test_files": m["test_files"],
                "reference_failures": m["reference_failures"],
            }
        )
    return profiles, tasks


def make_exec_fn(engine: NodeLiteEngine, tasks_by_id: dict[str, dict[str, Any]]):
    def _exec(handle: SandboxHandle, task: TaskRequest) -> dict[str, Any]:
        meta = tasks_by_id[task.task_id]
        runner = handle.plan.test_runner
        files = meta["test_files"]
        files_arg = " ".join(f"'{f}'" for f in files)
        if runner == "mocha":
            cmd = (
                f"if [ -x ./node_modules/.bin/mocha ]; then ./node_modules/.bin/mocha {files_arg} --reporter json --timeout 30000 --exit; "
                f"else node node_modules/mocha/bin/mocha.js {files_arg} --reporter json --timeout 30000 --exit; fi"
            )
            er = engine.exec_in_sandbox(handle, cmd, timeout=240)
            fails, passes = parse_mocha_json(er.stdout)
        else:
            res_file = handle.rollout_dir / "jest_out.json"
            cmd = f"./node_modules/.bin/jest {files_arg} --json --outputFile='{res_file}' --ci --runInBand --silent"
            er = engine.exec_in_sandbox(handle, cmd, timeout=240)
            fails, passes = parse_jest_json(res_file)

        ref_set = sorted(set(meta["reference_failures"]))
        got_set = sorted(set(fails))
        return {
            "rc": er.rc,
            "exec_ms": er.wall_ms,
            "passes": passes,
            "fails": got_set,
            "ref_exact_match": (got_set == ref_set),
            "stderr_tail": er.stderr[-300:],
        }

    return _exec


def run_mode(
    mode_label: str,
    preset_name: str,
    tasks_raw: list[dict[str, Any]],
    warm_sqlite_src: Path | None = None,
) -> tuple[dict[str, Any], Path]:
    store_root = RUNS_DIR / f"store_{mode_label.replace('+', '_').replace('-', '_')}"
    if store_root.exists():
        shutil.rmtree(store_root, ignore_errors=True)
    store_root.mkdir(parents=True, exist_ok=True)
    SHARED_PM_CACHE.mkdir(parents=True, exist_ok=True)

    sqlite_path = store_root / "costdb.sqlite"
    if warm_sqlite_src is not None and warm_sqlite_src.is_file():
        shutil.copy2(warm_sqlite_src, sqlite_path)

    # Large budget (32 GB) for Stage 0B single-version ablation (no forced cache thrashing)
    cfg = NodeLiteConfig.preset(
        preset_name,
        store_root=store_root,
        cache_budget_bytes=32 * 1024 * 1024 * 1024,
        backend_mode="overlay_priv",
        fg_concurrency=1,
        bg_workers=(0 if preset_name == "B7-OD" else 2),
        pm_cache_root=SHARED_PM_CACHE,
        sqlite_path=sqlite_path,
        enable_rg_incremental=False,  # Single-version W30 has 1 commit/repo
    )
    engine = NodeLiteEngine(cfg)
    tasks_by_id = {t["task_id"]: t for t in tasks_raw}
    try:
        reqs: list[TaskRequest] = []
        for t in tasks_raw:
            extra_locks = {".": WS_LOCK} if t["profile"]["repo"] == "ws" and WS_LOCK.is_file() else {}
            plan = engine.resolve_profile(t["profile"], t["source_dir"], extra_locks=extra_locks)
            reqs.append(
                TaskRequest(
                    task_id=t["task_id"],
                    plan=plan,
                    bug_patch=t["patch"],
                    test_files=tuple(t["test_files"]),
                )
            )

        print(f"\n[Stage 0B] Running {mode_label} (preset={preset_name}, warm_cdb={warm_sqlite_src is not None})...", flush=True)
        res = engine.run_task_stream(reqs, exec_fn=make_exec_fn(engine, tasks_by_id), window_size=30)
        exact_matches = sum(1 for r in res["records"] if r["exec_out"].get("ref_exact_match"))
        res["mode_label"] = mode_label
        res["preset"] = preset_name
        res["warm_costdb"] = warm_sqlite_src is not None
        res["ref_exact_matches"] = exact_matches
        res["layers_allocated_bytes"] = engine.rg.total_allocated_bytes()
        print(
            f"  -> [{mode_label}] full={res['full_wall_s']:.2f}s ttfe={res['ttfe_s']:.2f}s "
            f"fg_wait={res['fg_wait_s']:.2f}s attach={res['attach_s']:.2f}s exec={res['exec_s']:.2f}s "
            f"builds={res['total_builds']} hits={res['cache_hits']}/30 ref_match={exact_matches}/30 "
            f"alloc={res['layers_allocated_bytes']/1e9:.2f}GB",
            flush=True,
        )
        # Preserve sqlite snapshot before cleanup
        saved_db = RUNS_DIR / f"costdb_{mode_label.replace('+', '_').replace('-', '_')}.sqlite"
        if sqlite_path.is_file():
            shutil.copy2(sqlite_path, saved_db)
        return res, saved_db
    finally:
        engine.close()
        shutil.rmtree(store_root / "layers", ignore_errors=True)
        shutil.rmtree(store_root / "layers_extra", ignore_errors=True)
        shutil.rmtree(store_root / "staging", ignore_errors=True)
        shutil.rmtree(store_root / "rollouts", ignore_errors=True)


def main() -> None:
    t0 = time.time()
    RUNS_DIR.mkdir(parents=True, exist_ok=True)
    _, tasks = load_w30()
    print(f"[Stage 0B] Loaded W30: {len(tasks)} tasks across 8 repos.", flush=True)

    # Warm-up PM cache once via a throwaway B7+P2 run so ALL 6 measured runs share identical warm local PM cache!
    print("[Stage 0B] Pre-warming shared PM cache (1 unmeasured pass)...", flush=True)
    warm_res, warm_db = run_mode("WARMUP_B7P2", "B7+P2", tasks)

    # Measured sequence (all 6 core modes with cold CostDB, plus F11_warm with warm CostDB from F00!)
    results: dict[str, dict[str, Any]] = {}
    modes = [
        ("B7-OD", "B7-OD", None),
        ("B7+P2", "B7+P2", None),
        ("F00", "F00", None),
        ("F10", "F10", None),
        ("F01", "F01", None),
        ("F11", "F11", None),
    ]
    f00_db: Path | None = None
    for label, preset, db_src in modes:
        res, saved_db = run_mode(label, preset, tasks, warm_sqlite_src=db_src)
        results[label] = {k: v for k, v in res.items() if k != "records"}
        results[label]["per_task_summary"] = [
            {
                "idx": r["idx"],
                "task_id": r["task_id"],
                "profile_id": r["profile_id"],
                "cache_hit": r["cache_hit"],
                "wait_ms": r["wait_ms"],
                "attach_ms": r["attach_ms"],
                "exec_ms": r["exec_ms"],
                "ref_exact_match": r["exec_out"].get("ref_exact_match"),
            }
            for r in res["records"]
        ]
        if label == "F00":
            f00_db = saved_db

    # Also test F11 with warm CostDB (observed EWMA from F00) to measure dispatch with exact costs!
    if f00_db is not None and f00_db.is_file():
        res_w, _ = run_mode("F11-warmCDB", "F11", tasks, warm_sqlite_src=f00_db)
        results["F11-warmCDB"] = {k: v for k, v in res_w.items() if k != "records"}
        results["F11-warmCDB"]["per_task_summary"] = [
            {
                "idx": r["idx"],
                "task_id": r["task_id"],
                "profile_id": r["profile_id"],
                "cache_hit": r["cache_hit"],
                "wait_ms": r["wait_ms"],
                "attach_ms": r["attach_ms"],
                "exec_ms": r["exec_ms"],
                "ref_exact_match": r["exec_out"].get("ref_exact_match"),
            }
            for r in res_w["records"]
        ]

    # Clean up shared PM cache? Keep it briefly or leave for Stage 1!
    b7_od = results["B7-OD"]["full_wall_s"]
    b7_p2 = results["B7+P2"]["full_wall_s"]
    f00 = results["F00"]["full_wall_s"]
    f10 = results["F10"]["full_wall_s"]
    f01 = results["F01"]["full_wall_s"]
    f11 = results["F11"]["full_wall_s"]
    f11w = results.get("F11-warmCDB", {}).get("full_wall_s")

    comparison = {
        "B7-OD_s": b7_od,
        "B7+P2_s": b7_p2,
        "F00_s": f00,
        "F10_s": f10,
        "F01_s": f01,
        "F11_s": f11,
        "F11_warmCDB_s": f11w,
        "B7_P2_vs_B7_OD_speedup": round(b7_od / max(0.01, b7_p2), 4),
        "F11_vs_B7_OD_speedup": round(b7_od / max(0.01, f11), 4),
        "F11_vs_B7_P2_delta_s": round(f11 - b7_p2, 3),
        "F10_vs_F00_delta_s": round(f10 - f00, 3),
        "F01_vs_F00_delta_s": round(f01 - f00, 3),
        "F11_vs_F00_delta_s": round(f11 - f00, 3),
        "F11_warmCDB_vs_F00_delta_s": round(f11w - f00, 3) if f11w is not None else None,
    }

    out = {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "total_elapsed_s": round(time.time() - t0, 2),
        "workload": "W30 (30 SWE-smith JS/TS tasks, 8 single-commit repos, warm local PM cache, fresh layers per run)",
        "comparison": comparison,
        "modes": results,
    }
    OUT_JSON.parent.mkdir(parents=True, exist_ok=True)
    OUT_JSON.write_text(json.dumps(out, indent=2), encoding="utf-8")
    print("\n=== STAGE 0B COMPLETE ===", flush=True)
    print(json.dumps(comparison, indent=2), flush=True)


if __name__ == "__main__":
    main()
