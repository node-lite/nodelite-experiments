#!/usr/bin/env python3
"""Generate publication-quality vector PDF + PNG figures for Stage 0 & Stage 1 findings."""

from __future__ import annotations

import json
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np

plt.rcParams.update(
    {
        "font.size": 10,
        "axes.titlesize": 11,
        "axes.labelsize": 10,
        "legend.fontsize": 9,
        "xtick.labelsize": 9,
        "ytick.labelsize": 9,
        "axes.spines.top": False,
        "axes.spines.right": False,
        "figure.dpi": 200,
    }
)


def plot_stage0a(audit_path: Path, out_dir: Path) -> None:
    d = json.loads(audit_path.read_text())
    rows = []
    for repo, a in d["repo_audits"].items():
        if "error" in a:
            continue
        exact = a["unique_commit_exact_dep_root_hit_rate"] * 100.0
        miss_frac = 1.0 - a["unique_commit_exact_dep_root_hit_rate"]
        inc_j70 = miss_frac * a["safe_incremental_j70_rate"] * 100.0
        inc_j35_only = miss_frac * max(0.0, a["safe_incremental_j35_rate"] - a["safe_incremental_j70_rate"]) * 100.0
        fresh_only = max(0.0, 100.0 - exact - inc_j70 - inc_j35_only)
        rows.append((repo.split("/")[-1], exact, inc_j70, inc_j35_only, fresh_only, a["sampled_unique_commits"]))

    rows.sort(key=lambda x: -(x[1] + x[2]))
    labels = [f"{r[0]} (n={r[5]})" for r in rows]
    exact_v = np.array([r[1] for r in rows])
    j70_v = np.array([r[2] for r in rows])
    j35_v = np.array([r[3] for r in rows])
    fresh_v = np.array([r[4] for r in rows])

    y = np.arange(len(labels))
    fig, ax = plt.subplots(figsize=(8.8, 5.2))
    ax.barh(y, exact_v, color="#1f77b4", label="Exact DEP_ROOT Reuse (0 rebuild)")
    ax.barh(y, j70_v, left=exact_v, color="#2ca02c", label="Safe Incremental (J >= 0.70)")
    ax.barh(y, j35_v, left=exact_v + j70_v, color="#98df8a", label="Safe Incremental (0.35 <= J < 0.70)")
    ax.barh(y, fresh_v, left=exact_v + j70_v + j35_v, color="#d9d9d9", label="Fresh Build Required")
    ax.set_yticks(y)
    ax.set_yticklabels(labels)
    ax.invert_yaxis()
    ax.set_xlim(0, 100)
    ax.set_xlabel("Share of Unique Historical Commit Transitions (%)")
    ax.set_title("Stage 0A: Cross-Commit Reuse Across 13 Real JS/TS Repos (558 Transitions)", fontsize=10.5, pad=10)
    ax.legend(loc="upper center", bbox_to_anchor=(0.45, -0.14), ncol=2, frameon=True, framealpha=0.95)
    ax.grid(axis="x", linestyle="--", alpha=0.35)
    fig.tight_layout()
    fig.savefig(out_dir / "fig_stage0a_multicommit_audit.pdf", bbox_inches="tight")
    fig.savefig(out_dir / "fig_stage0a_multicommit_audit.png", bbox_inches="tight")
    plt.close(fig)


def plot_stage0b(w30_path: Path, out_dir: Path) -> None:
    d = json.loads(w30_path.read_text())
    order = ["B7-OD", "B7+P2", "F00", "F10", "F01", "F11", "F11-warmCDB"]
    labels = ["B7-OD\n(No P2)", "B7+P2\n(Whole)", "F00\n(P2 only)", "F10\n(+RG)", "F01\n(+CostDB)", "F11\n(Cold CDB)", "F11\n(Warm CDB)"]
    modes = d["modes"]
    fg_wait = np.array([modes[k]["fg_wait_s"] for k in order])
    exec_s = np.array([modes[k]["exec_s"] for k in order])
    other_s = np.array([max(0.0, modes[k]["full_wall_s"] - modes[k]["fg_wait_s"] - modes[k]["exec_s"]) for k in order])
    full_s = np.array([modes[k]["full_wall_s"] for k in order])

    x = np.arange(len(order))
    fig, ax = plt.subplots(figsize=(8.2, 4.0))
    ax.bar(x, fg_wait, width=0.58, color="#e07b39", label="Foreground Env Wait")
    ax.bar(x, exec_s, width=0.58, bottom=fg_wait, color="#4c78a8", label="Test Execution")
    ax.bar(x, other_s, width=0.58, bottom=fg_wait + exec_s, color="#bab0ac", label="Attach + Cleanup + Overhead")
    for xi, tot in zip(x, full_s):
        ax.text(xi, tot + 6, f"{tot:.1f}s", ha="center", va="bottom", fontsize=8.5, fontweight="bold")
    ax.set_xticks(x)
    ax.set_xticklabels(labels)
    ax.set_ylabel("End-to-End Batch Wall Time (s)")
    ax.set_ylim(0, max(full_s) * 1.15)
    ax.set_title("Stage 0B: Single-Version W30 Ablations (P2 = 1.71x; RG/CostDB Neutral Without Multi-Commit)")
    ax.legend(loc="upper right", frameon=True)
    ax.grid(axis="y", linestyle="--", alpha=0.35)
    fig.tight_layout()
    fig.savefig(out_dir / "fig_stage0b_w30_ablation.pdf")
    fig.savefig(out_dir / "fig_stage0b_w30_ablation.png")
    plt.close(fig)


def plot_stage1(s1_path: Path, out_dir: Path) -> None:
    d = json.loads(s1_path.read_text())
    exps = d["experiments"]

    panels = []
    if "tight_atomic_s2027_f1" in exps and exps["tight_atomic_s2027_f1"]:
        # Combine with B7-OD+LRU and B7+P2+LRU references from tight_s2027_f1
        combined = {}
        ref = exps.get("tight_s2027_f1", {})
        for k in ("B7-OD+LRU", "B7+P2+LRU"):
            if k in ref:
                combined[k] = ref[k]
        for k in ("B7+P2+GDSF", "P2+RG+LRU", "P2+RG+GDSF", "P2+RG+F11-E"):
            if k in exps["tight_atomic_s2027_f1"]:
                combined[k] = exps["tight_atomic_s2027_f1"][k]
        panels.append(("Tight Budget (B_max=1.66 GB, F=1)", combined))

    if "med_s2027_f1" in exps and len(exps["med_s2027_f1"]) >= 3:
        panels.append(("Medium Budget (B_max=3.14 GB, F=1)", exps["med_s2027_f1"]))

    if "conc_f4_s2027" in exps and len(exps["conc_f4_s2027"]) >= 3:
        panels.append(("Concurrent Batch (F=4, B_max=2.36 GB)", exps["conc_f4_s2027"]))

    if not panels:
        return

    color_map = {
        "B7-OD+LRU": "#9e9e9e",
        "B7+P2+LRU": "#7f8c8d",
        "B7+P2+GDSF": "#e67e22",
        "P2+RG+LRU": "#5dade2",
        "P2+RG+GDSF": "#2e86c1",
        "P2+RG+F11-E": "#1e8449",
    }

    fig, axes = plt.subplots(1, len(panels), figsize=(5.2 * len(panels), 4.3), squeeze=False)
    for ax, (title, mdict) in zip(axes[0], panels):
        keys = [k for k in ("B7-OD+LRU", "B7+P2+LRU", "B7+P2+GDSF", "P2+RG+LRU", "P2+RG+GDSF", "P2+RG+F11-E") if k in mdict]
        vals = [mdict[k]["full_wall_s"] for k in keys]
        waits = [mdict[k]["fg_wait_s"] for k in keys]
        cols = [color_map.get(k, "#34495e") for k in keys]
        x = np.arange(len(keys))
        bars = ax.bar(x, vals, width=0.60, color=cols, edgecolor="#222222", linewidth=0.6)
        for xi, v, w in zip(x, vals, waits):
            ax.text(xi, v + max(vals) * 0.018, f"{v:.0f}s", ha="center", va="bottom", fontsize=8.5, fontweight="bold")
        ax.set_xticks(x)
        ax.set_xticklabels([k.replace("+", "\n+") for k in keys], fontsize=8)
        ax.set_title(title)
        ax.set_ylabel("Wall-Clock Time (s)")
        ax.set_ylim(0, max(vals) * 1.16)
        ax.grid(axis="y", linestyle="--", alpha=0.35)

    fig.suptitle("Stage 1: Real 25-Commit Wmulti Bounded-Cache Head-to-Head (75 Tasks, Real JS/TS Builds)", fontsize=12, fontweight="bold")
    fig.tight_layout(rect=[0, 0, 1, 0.94])
    fig.savefig(out_dir / "fig_stage1_bounded_cache.pdf")
    fig.savefig(out_dir / "fig_stage1_bounded_cache.png")
    plt.close(fig)


def main() -> None:
    import sys
    base = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("/data/nodelite/results")
    out = Path(sys.argv[2]) if len(sys.argv) > 2 else Path("/data/nodelite/figures/v3")
    out.mkdir(parents=True, exist_ok=True)
    if (base / "v3_stage0a_multicommit_audit.json").is_file():
        plot_stage0a(base / "v3_stage0a_multicommit_audit.json", out)
    if (base / "v3_stage0b_w30_ablations.json").is_file():
        plot_stage0b(base / "v3_stage0b_w30_ablations.json", out)
    if (base / "v3_stage1_wmulti_bounded_cache.json").is_file():
        plot_stage1(base / "v3_stage1_wmulti_bounded_cache.json", out)
    print("Generated figures in", out)


if __name__ == "__main__":
    main()
