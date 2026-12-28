#!/usr/bin/env python3
"""Audit whether incremental build time is attributed to the right decision (GPT exact script)."""
from __future__ import annotations

import argparse
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import sys
import tempfile

sys.dont_write_bytecode = True


def trial(root, case, use_cost_parent):
    from nodelite_v3.config import NodeLiteConfig
    from nodelite_v3.engine import NodeLiteEngine

    attempts = []
    expect_inc = case != "fresh_control"
    expect_compact = case == "compaction"
    cfg = NodeLiteConfig(
        store_root=root / "store", cache_budget_bytes=128 * 1024**2,
        backend_mode="mock", use_whole_tree_view=False, fg_concurrency=1,
        bg_workers=0, enable_p2=False, enable_rg_exact=True,
        enable_rg_incremental=expect_inc, enable_costdb_dispatch=False,
        enable_costdb_parent_select=use_cost_parent, compaction_ratio=0.60,
    )

    def builder(spec, work, stack, incremental, cancel):
        attempts.append([spec.commit, "incremental" if incremental else "fresh"])
        layer = work / "out"
        layer.mkdir()
        if not incremental:
            (layer / "base.bin").write_bytes(b"B" * (512 * 1024))
        else:
            size_kib = 400 if expect_compact else 16
            (layer / "delta.bin").write_bytes(b"D" * (size_kib * 1024))
        return layer, True

    engine = NodeLiteEngine(cfg, custom_builder=builder)
    try:
        for commit in ("a", "b"):
            src = root / commit
            src.mkdir()
            for i in range(20):
                value = int(i == 0 and commit == "b")
                (src / f"file{i}.cpp").write_text(f"int x{i} = {value};\n", encoding="utf-8")
            profile = {
                "owner": "fixture", "repo": "cpp", "profile_id": "fixture/cpp@" + commit,
                "language": "cpp", "commit": commit, "package_manager": "cmake-ninja",
                "roots": [{"dependency_root": ".", "install_commands": ["cmake -S . -B build"],
                           "incremental_commands": ["cmake --build build"]}],
            }
            plan = engine.resolve_profile(profile, src)
            engine.p2.ensure_ready_and_pin(plan)
            engine.p2.release_plan_pins(plan)
        node = engine.rg.get_node(plan.ordered_node_ids[0])
        depth = node.overlay_depth
        compacted = engine.p2.metrics["compacted_builds"]
        pins = engine.rg.total_active_pins()
        reserved = engine.p2.ledger.total_reserved_bytes()
    finally:
        engine.close()

    with closing(sqlite3.connect(f"{Path(cfg.sqlite_path).resolve().as_uri()}?mode=ro", uri=True)) as db:
        samples = dict(db.execute(
            "SELECT action_kind, SUM(n_samples) FROM cost_stats "
            "WHERE repo_family = ? GROUP BY action_kind", ("fixture/cpp",)))
    fresh = samples.get("warm_cache_build", 0)
    delta = samples.get("delta_build", 0)
    fixture_ok = (attempts == [["a", "fresh"], ["b", "incremental" if expect_inc else "fresh"]]
                  and compacted == int(expect_compact)
                  and depth == int(expect_inc and not expect_compact))
    ok = (fixture_ok and pins == 0 and reserved == 0
          and fresh == 2 - int(expect_inc) and delta == int(expect_inc))
    return {"case": case, "cost_parent": use_cost_parent, "attempts": attempts, "actual_depth": depth,
            "compactions": compacted, "costdb_samples": samples, "fixture_ok": fixture_ok,
            "expected_warm_cache_build": 2 - int(expect_inc), "expected_delta_build": int(expect_inc),
            "final_active_pins": pins, "final_reserved_bytes": reserved, "passed": ok}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repo", type=Path)
    parser.add_argument("--cost-parent", action="store_true",
                        help="Use the cost-based parent selector (default: Max-Jaccard).")
    args = parser.parse_args()
    base = args.repo.resolve()
    if (base / "v3" / "nodelite_v3").is_dir():
        base = base / "v3"
    if not (base / "nodelite_v3" / "engine.py").is_file():
        parser.error("Expected the repository root or its v3/ subdirectory.")
    sys.path.insert(0, str(base))
    failed = 0
    for case in ("fresh_control", "incremental_control", "compaction"):
        with tempfile.TemporaryDirectory(prefix="nodelite-costdb-") as tmp:
            row = trial(Path(tmp), case, args.cost_parent)
            print(json.dumps(row, sort_keys=True), flush=True)
            failed += int(not row["passed"])
    print(json.dumps({"checks": 3, "passed": 3 - failed, "failed": failed}))
    return int(failed != 0)


if __name__ == "__main__":
    sys.exit(main())
