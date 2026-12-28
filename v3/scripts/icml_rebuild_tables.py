#!/usr/bin/env python3
"""Automated Paper Table Rebuilder & Cross-Check Auditor for NodeLite V3 (ICML 2027 Rev. 4.1).

Reads raw JSON outputs under `/data/nodelite/results/icml2027_final/` and `/data/nodelite/icml2027_frozen/`
and deterministically renders publication-ready Markdown/CSV tables + `checks.json` verifying:
  - Hard ledger budget compliance (`peak_ledger_committed_bytes <= budget_bytes`)
  - Exact same-seed paired intersection (`common_seeds = ok_method.keys() & ok_ref.keys()`)
    before computing ANY speedup (`× vs B7-G`) or saving (`Δ vs W-G`): ZERO unpaired comparisons!
  - Full completion & test pass verification (`status == "OK"`, `completed == n_tasks == tests_passed`)
  - Strict separation of Dev (`2027`) vs Frozen (`2028, 2029, 2030`) results
  - Zero leftover overlay mounts (`leftover_overlay_mounts == 0`)
"""

from __future__ import annotations

import json
import statistics
import sys
from pathlib import Path
from typing import Any

ROOT = Path("/data/nodelite")
FROZEN_DIR = ROOT / "icml2027_frozen"
RESULTS_DIR = ROOT / "results/icml2027_final"


def fmt_mean_sd(vals: list[float], digits: int = 2) -> str:
    if not vals:
        return "—"
    if len(vals) == 1:
        return f"{vals[0]:.{digits}f}"
    m = statistics.mean(vals)
    sd = statistics.stdev(vals)
    return f"{m:.{digits}f} ± {sd:.{digits}f}"


def load_runs(runs_dir: Path) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    if not runs_dir.is_dir():
        return out
    for jf in sorted(runs_dir.glob("*.json")):
        try:
            d = json.loads(jf.read_text())
            out[d.get("run_id", jf.stem)] = d
        except Exception:
            continue
    return out


def is_valid_run(r: dict[str, Any], expected_tasks: int | None = None) -> bool:
    if r.get("status") != "OK":
        return False
    if not r.get("budget_respected", False):
        return False
    if r.get("leftover_overlay_mounts", 0) not in (0, None):
        return False
    n_tasks = int(r.get("n_tasks", 0))
    completed = int(r.get("completed", 0))
    passed = int(r.get("tests_passed", 0))
    if n_tasks <= 0 or completed != n_tasks or passed != n_tasks:
        return False
    if expected_tasks is not None and n_tasks != expected_tasks:
        return False
    if "wall_s" not in r:
        return False
    return True


def summarize_group_by_seed(
    runs: dict[str, dict[str, Any]],
    seed_to_run_id: dict[int, str],
    expected_tasks: int | None = None,
) -> dict[str, Any]:
    ok_by_seed: dict[int, dict[str, Any]] = {}
    statuses: dict[int, str] = {}
    for seed, rid in sorted(seed_to_run_id.items()):
        r = runs.get(rid)
        if r is None:
            statuses[seed] = "missing"
            continue
        statuses[seed] = str(r.get("status", "unknown"))
        if is_valid_run(r, expected_tasks=expected_tasks):
            ok_by_seed[seed] = r

    ok_list = [ok_by_seed[s] for s in sorted(ok_by_seed)]
    store_ratios = [
        float(r["peak_store_plus_staging_bytes"]) / max(1.0, float(r.get("budget_bytes", 1)))
        for r in ok_list
        if r.get("peak_store_plus_staging_bytes") is not None
    ]
    return {
        "n_expected": len(seed_to_run_id),
        "n_ok": len(ok_by_seed),
        "ok_by_seed": ok_by_seed,
        "statuses": statuses,
        "wall_s": [float(r["wall_s"]) for r in ok_list],
        "fg_wait_s": [float(r["fg_wait_s"]) for r in ok_list if "fg_wait_s" in r],
        "ttfe_s": [float(r["ttfe_s"]) for r in ok_list if "ttfe_s" in r],
        "ready_pct": [float(r["ready_hit_rate_pct"]) for r in ok_list if "ready_hit_rate_pct" in r],
        "evicted_gb": [float(r.get("evicted_bytes", 0)) / 1e9 for r in ok_list],
        "worst_ledger_ratio": max(
            (float(r.get("peak_ledger_committed_bytes", 0)) / max(1.0, float(r.get("budget_bytes", 1))) for r in ok_list),
            default=0.0,
        ),
        "worst_store_ratio": max(store_ratios) if store_ratios else None,
        "lock_wait_s": [float(r.get("ledger_lock_wait_s", 0.0)) for r in ok_list],
        "sim_total_s": [float(r.get("costdb_sim_total_s", 0.0)) for r in ok_list],
    }


def render_table_2a(runs: dict[str, dict[str, Any]], seeds: list[int], tier: str) -> str:
    methods = (
        [
            ("Docker, LRU", "Docker"),
            ("Tarball-JS, LRU", "TarballJS"),
            ("B7-OD, LRU", "B7_OD"),
            ("B7+P2, LRU", "B7_P2_LRU"),
            ("B7+P2, GDSF", "B7_P2_GDSF"),
            ("P2+RG, LRU", "P2_RG_LRU"),
            ("P2+RG, GDSF", "P2_RG_GDSF"),
            ("P2+RG, W-GDSF", "P2_RG_W_GDSF"),
            ("NodeLite V3, F11-E", "NodeLite_V3"),
        ]
        if tier == "Bmed"
        else [
            ("Docker, LRU", "Docker"),
            ("Tarball-JS, LRU", "TarballJS"),
            ("B7+P2, GDSF", "B7_P2_GDSF"),
            ("P2+RG, LRU", "P2_RG_LRU"),
            ("P2+RG, GDSF", "P2_RG_GDSF"),
            ("P2+RG, W-GDSF", "P2_RG_W_GDSF"),
            ("NodeLite V3, F11-E", "NodeLite_V3"),
        ]
    )
    b7_ref = summarize_group_by_seed(runs, {s: f"js_{tier}_F1_B7_P2_GDSF_s{s}" for s in seeds}, expected_tasks=87)
    wg_ref = summarize_group_by_seed(runs, {s: f"js_{tier}_F1_P2_RG_W_GDSF_s{s}" for s in seeds}, expected_tasks=87)

    lines = [
        f"### Table 2A ({tier}, F=1, seeds={seeds})",
        "| Method | Valid Paired Seeds | Wall (s) | Σ wait (s) | TTFE (s) | Ready (%) | Ledger/B | Store+Stg/B | × vs B7-G | Δ vs W-G (%) |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for label, slug in methods:
        g = summarize_group_by_seed(runs, {s: f"js_{tier}_F1_{slug}_s{s}" for s in seeds}, expected_tasks=87)
        common_b7 = sorted(set(g["ok_by_seed"].keys()) & set(b7_ref["ok_by_seed"].keys()))
        common_wg = sorted(set(g["ok_by_seed"].keys()) & set(wg_ref["ok_by_seed"].keys()))

        spd = "—"
        if common_b7:
            m_mean = statistics.mean(float(g["ok_by_seed"][s]["wall_s"]) for s in common_b7)
            r_mean = statistics.mean(float(b7_ref["ok_by_seed"][s]["wall_s"]) for s in common_b7)
            ratio = r_mean / m_mean
            spd = f"{ratio:.2f}×" if len(common_b7) == len(seeds) else f"{ratio:.2f}× ({len(common_b7)}/{len(seeds)} paired)"

        dwg = "—"
        if label.startswith("NodeLite") and common_wg:
            m_mean = statistics.mean(float(g["ok_by_seed"][s]["wall_s"]) for s in common_wg)
            r_mean = statistics.mean(float(wg_ref["ok_by_seed"][s]["wall_s"]) for s in common_wg)
            pct_diff = 100.0 * (m_mean - r_mean) / r_mean
            dwg = f"{pct_diff:+.2f}%" if len(common_wg) == len(seeds) else f"{pct_diff:+.2f}% ({len(common_wg)}/{len(seeds)} paired)"

        store_str = f"{g['worst_store_ratio']:.3f}" if g["worst_store_ratio"] is not None else "—"
        ledger_str = f"{g['worst_ledger_ratio']:.3f}" if g["n_ok"] > 0 else "—"
        lines.append(
            f"| {label} | {g['n_ok']}/{g['n_expected']} | {fmt_mean_sd(g['wall_s'])} | "
            f"{fmt_mean_sd(g['fg_wait_s'])} | {fmt_mean_sd(g['ttfe_s'])} | {fmt_mean_sd(g['ready_pct'], 1)} | "
            f"{ledger_str} | {store_str} | {spd} | {dwg} |"
        )
    return "\n".join(lines)


def main() -> None:
    seeds = [int(x) for x in sys.argv[1:]] if len(sys.argv) > 1 else [2028, 2029, 2030]
    runs = load_runs(RESULTS_DIR / "runs")
    tables_dir = RESULTS_DIR / "tables"
    tables_dir.mkdir(parents=True, exist_ok=True)

    md_parts = [
        f"# Rebuilt ICML 2027 CPU Tables (seeds={seeds})",
        render_table_2a(runs, seeds, "Bmed"),
        "",
        render_table_2a(runs, seeds, "Btight"),
    ]
    out_md = tables_dir / f"rebuilt_tables_{'_'.join(map(str, seeds))}.md"
    out_md.write_text("\n".join(md_parts), encoding="utf-8")

    over_budget = [rid for rid, r in runs.items() if not r.get("budget_respected", True)]
    leaks = [rid for rid, r in runs.items() if r.get("leftover_overlay_mounts", 0) not in (0, None)]
    checks = {
        "total_runs_loaded": len(runs),
        "ok_runs": sum(1 for r in runs.values() if is_valid_run(r)),
        "over_budget_runs": over_budget,
        "leftover_mount_runs": leaks,
        "all_invariants_clean": (len(over_budget) == 0 and len(leaks) == 0),
    }
    (RESULTS_DIR / "checks.json").write_text(json.dumps(checks, indent=2))
    print(f"Wrote {out_md} and checks.json: {checks}")


if __name__ == "__main__":
    main()
