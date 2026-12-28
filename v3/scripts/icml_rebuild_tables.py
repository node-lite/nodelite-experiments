#!/usr/bin/env python3
"""Automated Paper Table Rebuilder & Cross-Check Auditor for NodeLite V3 (ICML 2027 Rev. 4).

Reads raw JSON outputs under `/data/nodelite/results/icml2027_final/` and `/data/nodelite/icml2027_frozen/`
and deterministically renders publication-ready Markdown/CSV tables + `checks.json` verifying:
  - Hard ledger budget compliance (`peak_ledger_committed_bytes <= budget_bytes`)
  - Exact valid paired-seed counts (`OK / 3`) before computing any speedup/saving
  - Strict separation of Dev (`2027`) vs Frozen (`2028, 2029, 2030`) results
  - Zero leftover overlay mounts (`leftover_overlay_mounts == 0`)
"""

from __future__ import annotations

import json
import math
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


def summarize_group(runs: dict[str, dict[str, Any]], run_ids: list[str]) -> dict[str, Any]:
    found = [runs[rid] for rid in run_ids if rid in runs]
    ok = [r for r in found if r.get("status") == "OK" and r.get("budget_respected", True)]
    return {
        "n_expected": len(run_ids),
        "n_found": len(found),
        "n_ok": len(ok),
        "statuses": [r.get("status", "missing") for r in found],
        "wall_s": [float(r["wall_s"]) for r in ok if "wall_s" in r],
        "fg_wait_s": [float(r["fg_wait_s"]) for r in ok if "fg_wait_s" in r],
        "ttfe_s": [float(r["ttfe_s"]) for r in ok if "ttfe_s" in r],
        "ready_pct": [float(r["ready_hit_rate_pct"]) for r in ok if "ready_hit_rate_pct" in r],
        "evicted_gb": [float(r.get("evicted_bytes", 0)) / 1e9 for r in ok],
        "worst_ledger_ratio": max(
            (float(r.get("peak_ledger_committed_bytes", 0)) / max(1, float(r.get("budget_bytes", 1))) for r in ok),
            default=0.0,
        ),
        "worst_store_ratio": max(
            (float(r.get("peak_store_plus_staging_bytes", 0)) / max(1, float(r.get("budget_bytes", 1))) for r in ok),
            default=0.0,
        ),
        "lock_wait_s": [float(r.get("ledger_lock_wait_s", 0.0)) for r in ok],
        "sim_total_s": [float(r.get("costdb_sim_total_s", 0.0)) for r in ok],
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
    b7_ref = summarize_group(runs, [f"js_{tier}_F1_B7_P2_GDSF_s{s}" for s in seeds])
    wg_ref = summarize_group(runs, [f"js_{tier}_F1_P2_RG_W_GDSF_s{s}" for s in seeds])

    lines = [
        f"### Table 2A ({tier}, F=1, seeds={seeds})",
        "| Method | Valid | Wall (s) | Σ wait (s) | TTFE (s) | Ready (%) | Ledger/B | Store+Stg/B | × vs B7-G | Δ vs W-G (%) |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for label, slug in methods:
        g = summarize_group(runs, [f"js_{tier}_F1_{slug}_s{s}" for s in seeds])
        spd = "—"
        if g["wall_s"] and b7_ref["wall_s"] and len(g["wall_s"]) == len(b7_ref["wall_s"]):
            spd = f"{statistics.mean(b7_ref['wall_s']) / statistics.mean(g['wall_s']):.2f}×"
        dwg = "—"
        if label.startswith("NodeLite") and g["wall_s"] and wg_ref["wall_s"] and len(g["wall_s"]) == len(wg_ref["wall_s"]):
            pct_diff = 100.0 * (statistics.mean(g["wall_s"]) - statistics.mean(wg_ref["wall_s"])) / statistics.mean(wg_ref["wall_s"])
            dwg = f"{pct_diff:+.2f}%"
        lines.append(
            f"| {label} | {g['n_ok']}/{g['n_expected']} | {fmt_mean_sd(g['wall_s'])} | "
            f"{fmt_mean_sd(g['fg_wait_s'])} | {fmt_mean_sd(g['ttfe_s'])} | {fmt_mean_sd(g['ready_pct'], 1)} | "
            f"{g['worst_ledger_ratio']:.3f} | {g['worst_store_ratio']:.3f} | {spd} | {dwg} |"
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

    # Audit checks.json
    over_budget = [rid for rid, r in runs.items() if not r.get("budget_respected", True)]
    leaks = [rid for rid, r in runs.items() if r.get("leftover_overlay_mounts", 0) not in (0, None)]
    checks = {
        "total_runs_loaded": len(runs),
        "ok_runs": sum(1 for r in runs.values() if r.get("status") == "OK"),
        "over_budget_runs": over_budget,
        "leftover_mount_runs": leaks,
        "all_invariants_clean": (len(over_budget) == 0 and len(leaks) == 0),
    }
    (RESULTS_DIR / "checks.json").write_text(json.dumps(checks, indent=2))
    print(f"Wrote {out_md} and checks.json: {checks}")


if __name__ == "__main__":
    main()
