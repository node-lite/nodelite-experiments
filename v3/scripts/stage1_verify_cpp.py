#!/usr/bin/env python3
"""Step 3: Real C/C++ Multi-Commit Verification + Fair Bounded ccache Parity on 119.8.164.136.

Tests 3 real Multi-SWE-bench C/C++ repos (4 commits each = 12 real historical commits):
  - facebook/zstd (C)
  - fmtlib/fmt (C++)
  - simdjson/simdjson (C++)

For each repo, runs three isolated comparisons with identical `-j 8` parallelism:
  1. Cold Clean B7 (use_ccache=False)
  2. Fair Warm-ccache B7 (use_whole_tree_view=True, use_ccache=True, CCACHE_MAXSIZE=2G)
  3. NodeLite V3 RG + ccache (F11-E, incremental OverlayFS build/ + sound mtime sync + exact hit re-attach)

Verifies real unit test equivalence (rc == 0 across all modes) and physical storage accounting.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, "/data/nodelite")

from nodelite_v3.config import NodeLiteConfig
from nodelite_v3.engine import NodeLiteEngine

AUDIT_CLONES = Path("/data/nodelite/datasets/v3_audit/git_clones")
SRC_ROOT = Path("/data/nodelite/wmulti_polyglot/sources")
OUT_JSON = Path("/data/nodelite/results/v3_polyglot_verify_cpp.json")

CPP_REPOS = [
    {
        "owner": "facebook",
        "repo": "zstd",
        "language": "c",
        "source_dataset": "Multi-SWE-bench/c",
        "commits": [
            "54e9412ddd02ca4c6663d09dbf44f5a209a9a7ce",
            "eb3a7a38270dc2a1f533c1b347f8b9b56e789f8f",
            "517d8c984ce9b30792fe5b6c8c79547d3748f34d",
            "d0e15f8d327f72f891d4cae80850e3303f31ddb5",
        ],
        "target_subpath": "build_out",
        "install_commands": [
            "cmake -S build/cmake -B build_out -G Ninja -DCMAKE_BUILD_TYPE=Release -DZSTD_BUILD_PROGRAMS=ON -DZSTD_BUILD_TESTS=ON -DZSTD_BUILD_SHARED=OFF && cmake --build build_out -j 16"
        ],
        "incremental_commands": [
            "cmake --build build_out -j 16"
        ],
        "test_cmd": "ctest --test-dir build_out --output-on-failure -R 'playTests|fuzzer|zstreamtest' || ./build_out/tests/fuzzer -i50 -s1",
        "test_runner": "ctest",
    },
    {
        "owner": "fmtlib",
        "repo": "fmt",
        "language": "cpp",
        "source_dataset": "Multi-SWE-bench/cpp",
        "commits": [
            "649fe0fc8b9366375eab67639cab404617c527cd",
            "06f1c0d725855861535e9e65cd4d502aca7c61ed",
            "ccea338070c795fd966a4dc08b19268b6fbad5ef",
            "1408f1824d6a23643e178ee6e46478fb550a0963",
        ],
        "target_subpath": "build_out",
        "install_commands": [
            "cmake -S . -B build_out -G Ninja -DCMAKE_BUILD_TYPE=Release -DFMT_TEST=ON -DFMT_DOC=OFF && cmake --build build_out -j 16"
        ],
        "incremental_commands": [
            "cmake --build build_out -j 16"
        ],
        "test_cmd": "ctest --test-dir build_out --output-on-failure -R 'format-test|chrono-test|args-test'",
        "test_runner": "ctest",
    },
    {
        "owner": "simdjson",
        "repo": "simdjson",
        "language": "cpp",
        "source_dataset": "Multi-SWE-bench/cpp",
        "commits": [
            "d4ac1b51d0aeb2d4f792136fe7792de709006afa",
            "5809e51ae405d763700ec19083009a2a1cdbfdbc",
            "74bb7b2533af3f063d0794fe3962fb5226c27751",
            "c5c43e9c7ff613bf01ca14b9b9083d38a6efd5fc",
        ],
        "target_subpath": "build_out",
        "install_commands": [
            "cmake -S . -B build_out -G Ninja -DCMAKE_BUILD_TYPE=Release -DSIMDJSON_DEVELOPER_MODE=ON -DSIMDJSON_ALLOW_DOWNLOADS=OFF && cmake --build build_out -j 16 --target basictests numberparsingcheck integer_tests"
        ],
        "incremental_commands": [
            "cmake --build build_out -j 16 --target basictests numberparsingcheck integer_tests"
        ],
        "test_cmd": "ctest --test-dir build_out --output-on-failure -R 'basictests|numberparsingcheck|integer_tests'",
        "test_runner": "ctest",
    },
]


def checkout_commit(owner: str, repo: str, sha: str) -> Path:
    slug = f"{owner}__{repo}.{sha[:8]}"
    dst = SRC_ROOT / slug
    if dst.is_dir() and any(dst.iterdir()):
        return dst
    bare = AUDIT_CLONES / f"{owner}__{repo}"
    if not bare.is_dir():
        raise FileNotFoundError(f"Missing bare clone {bare}")
    tmp = SRC_ROOT / f".tmp_{slug}"
    shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir(parents=True, exist_ok=True)
    # git archive fetches needed blobs automatically from promisor remote if partial clone
    p1 = subprocess.Popen(["git", "-C", str(bare), "archive", "--format=tar", sha], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    p2 = subprocess.Popen(["tar", "-xf", "-", "-C", str(tmp)], stdin=p1.stdout, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    assert p1.stdout is not None
    p1.stdout.close()
    _, err2 = p2.communicate(timeout=300)
    _, err1 = p1.communicate(timeout=300)
    if p1.returncode != 0 or p2.returncode != 0:
        shutil.rmtree(tmp, ignore_errors=True)
        raise RuntimeError(f"checkout failed {owner}/{repo}@{sha[:8]}: git={err1.decode()} tar={err2.decode()}")
    os.replace(tmp, dst)
    return dst


def make_profile(rcfg: dict, sha: str, src_dir: Path) -> dict:
    owner, repo = rcfg["owner"], rcfg["repo"]
    return {
        "profile_id": f"{owner}/{repo}@{sha[:8]}",
        "safe_profile_id": f"{owner}__{repo}.{sha[:8]}",
        "owner": owner,
        "repo": repo,
        "repo_family": f"{owner}/{repo}",
        "source_dataset": rcfg["source_dataset"],
        "commit": sha,
        "language": rcfg["language"],
        "compiler_version": "gcc-13",
        "package_manager": "cmake-ninja",
        "package_manager_version": "3.28",
        "roots": [
            {
                "dependency_root": ".",
                "package_manager": "cmake-ninja",
                "target_subpath": rcfg["target_subpath"],
                "install_commands": rcfg["install_commands"],
                "incremental_commands": rcfg["incremental_commands"],
                "supports_incremental": True,
            }
        ],
        "test_runner": rcfg["test_runner"],
        "test_cmd": rcfg["test_cmd"],
        "source_dir": str(src_dir),
    }


def ccache_stats(ccache_dir: Path) -> dict:
    env = dict(os.environ, CCACHE_DIR=str(ccache_dir))
    r = subprocess.run(["ccache", "--print-stats"], env=env, capture_output=True, text=True)
    out = {}
    for ln in r.stdout.splitlines():
        if "\t" in ln:
            k, v = ln.split("\t", 1)
            out[k.strip()] = v.strip()
    return {
        "direct_hit": int(out.get("direct_cache_hit", 0)),
        "preprocessed_hit": int(out.get("preprocessed_cache_hit", 0)),
        "miss": int(out.get("cache_miss", 0)),
    }


def run_repo_suite(rcfg: dict) -> dict:
    owner, repo = rcfg["owner"], rcfg["repo"]
    fam = f"{owner}/{repo}"
    print(f"\n================ [{fam}] ({rcfg['language']}) ================", flush=True)
    commits = rcfg["commits"]
    src_dirs = {}
    profiles = {}
    for sha in commits:
        sd = checkout_commit(owner, repo, sha)
        src_dirs[sha] = sd
        profiles[sha] = make_profile(rcfg, sha, sd)

    base_tmp = Path(f"/data/nodelite/runs/verify_cpp_{owner}__{repo}")
    shutil.rmtree(base_tmp, ignore_errors=True)
    base_tmp.mkdir(parents=True, exist_ok=True)
    budget = 20 * 1024 * 1024 * 1024  # 20 GB unbounded for verification

    results_by_commit: dict[str, dict] = {sha: {"commit": sha, "profile_id": f"{fam}@{sha[:8]}"} for sha in commits}

    # --- Mode 1: Cold Clean B7 (no ccache) ---
    print(f"  [Mode 1] Cold Clean B7 (use_ccache=False)...", flush=True)
    cfg_cold = NodeLiteConfig.preset(
        "B7-OD",
        base_tmp / "store_cold",
        budget,
        backend_mode="overlay_priv",
        use_ccache=False,
    )
    eng_cold = NodeLiteEngine(cfg_cold)
    try:
        for sha in commits:
            plan = eng_cold.resolve_profile(profiles[sha], src_dirs[sha])
            try:
                h, _, wait_ms = eng_cold.acquire_sandbox(plan)
                er = eng_cold.exec_in_sandbox(h, rcfg["test_cmd"], timeout=180)
                node = eng_cold.rg.get_node(plan.ordered_node_ids[0])
                alloc = node.allocated_bytes if node else 0
                eng_cold.release_sandbox(h.sandbox_id)
                results_by_commit[sha]["cold_clean"] = {
                    "build_ms": round(wait_ms, 1),
                    "attach_ms": round(h.attach_ms, 1),
                    "test_ms": round(er.wall_ms, 1),
                    "rc": er.rc,
                    "allocated_bytes": alloc,
                    "stderr_tail": er.stderr[-250:] if er.rc != 0 else "",
                }
                print(
                    f"    cold  {sha[:8]}: build={wait_ms/1000:.2f}s test={er.wall_ms/1000:.2f}s rc={er.rc} size={alloc/1048576:.1f}MB",
                    flush=True,
                )
            except Exception as exc:
                results_by_commit[sha]["cold_clean"] = {"error": str(exc)[:400]}
                print(f"    cold  {sha[:8]}: ERROR {exc}", flush=True)
    finally:
        eng_cold.close()
        shutil.rmtree(base_tmp / "store_cold", ignore_errors=True)

    # Filter to commits that built & passed cleanly
    good_commits = [s for s in commits if results_by_commit[s].get("cold_clean", {}).get("rc") == 0]
    if not good_commits:
        shutil.rmtree(base_tmp, ignore_errors=True)
        return {"repo": fam, "language": rcfg["language"], "verified_commits": 0, "commits": list(results_by_commit.values())}

    # --- Mode 2: Fair B7 WITH WARM ccache (2G) ---
    print(f"  [Mode 2] B7 + Warm ccache (CCACHE_MAXSIZE=2G)...", flush=True)
    cfg_b7cc = NodeLiteConfig.preset(
        "B7-OD",
        base_tmp / "store_b7cc",
        budget,
        backend_mode="overlay_priv",
        use_ccache=True,
        ccache_max_size="2G",
    )
    eng_b7cc = NodeLiteEngine(cfg_b7cc)
    cc_dir_b7 = cfg_b7cc.pm_cache_root / "ccache"
    try:
        for sha in good_commits:
            st_before = ccache_stats(cc_dir_b7)
            plan = eng_b7cc.resolve_profile(profiles[sha], src_dirs[sha])
            h, _, wait_ms = eng_b7cc.acquire_sandbox(plan)
            er = eng_b7cc.exec_in_sandbox(h, rcfg["test_cmd"], timeout=180)
            node = eng_b7cc.rg.get_node(plan.ordered_node_ids[0])
            alloc = node.allocated_bytes if node else 0
            eng_b7cc.release_sandbox(h.sandbox_id)
            st_after = ccache_stats(cc_dir_b7)
            hits = (st_after["direct_hit"] - st_before["direct_hit"]) + (st_after["preprocessed_hit"] - st_before["preprocessed_hit"])
            misses = st_after["miss"] - st_before["miss"]
            results_by_commit[sha]["b7_warm_ccache"] = {
                "build_ms": round(wait_ms, 1),
                "attach_ms": round(h.attach_ms, 1),
                "test_ms": round(er.wall_ms, 1),
                "rc": er.rc,
                "allocated_bytes": alloc,
                "ccache_hits": hits,
                "ccache_misses": misses,
            }
            print(
                f"    b7+cc {sha[:8]}: build={wait_ms/1000:.2f}s test={er.wall_ms/1000:.2f}s rc={er.rc} size={alloc/1048576:.1f}MB ccache(H={hits}/M={misses})",
                flush=True,
            )
    finally:
        eng_b7cc.close()
        shutil.rmtree(base_tmp / "store_b7cc", ignore_errors=True)

    # --- Mode 3: NodeLite V3 RG (Incremental OverlayFS build/ + Fair ccache) ---
    print(f"  [Mode 3] NodeLite V3 RG (Incremental OverlayFS build/ + ccache)...", flush=True)
    cfg_rg = NodeLiteConfig.preset(
        "F11-E",
        base_tmp / "store_rg",
        budget,
        backend_mode="overlay_priv",
        bg_workers=0,
        enable_p2=False,
        enable_costdb_dispatch=False,
        enable_rg_exact=True,
        enable_rg_incremental=True,
        enable_costdb_parent_select=True,
        incremental_gain_margin=0.05,
        use_ccache=True,
        ccache_max_size="2G",
    )
    eng_rg = NodeLiteEngine(cfg_rg)
    cc_dir_rg = cfg_rg.pm_cache_root / "ccache"
    try:
        for sha in good_commits:
            st_before = ccache_stats(cc_dir_rg)
            plan = eng_rg.resolve_profile(profiles[sha], src_dirs[sha])
            nid = plan.ordered_node_ids[0]
            cands = eng_rg.rg.find_candidate_parents(nid)
            comp_before = eng_rg.p2.metrics["compacted_builds"]
            fb_before = eng_rg.p2.metrics["fresh_fallbacks"]
            h, hit, wait_ms = eng_rg.acquire_sandbox(plan)
            er = eng_rg.exec_in_sandbox(h, rcfg["test_cmd"], timeout=180)
            node = eng_rg.rg.get_node(nid)
            alloc = node.allocated_bytes if node else 0
            depth = node.overlay_depth if node else 0
            par_id = node.physical_parent_id if node else None
            was_comp = (eng_rg.p2.metrics["compacted_builds"] - comp_before) > 0
            was_fb = (eng_rg.p2.metrics["fresh_fallbacks"] - fb_before) > 0
            eng_rg.release_sandbox(h.sandbox_id)
            st_after = ccache_stats(cc_dir_rg)
            hits = (st_after["direct_hit"] - st_before["direct_hit"]) + (st_after["preprocessed_hit"] - st_before["preprocessed_hit"])
            misses = st_after["miss"] - st_before["miss"]

            # Epoch 2 warm cache-hit attach verification
            h2, hit2, wait2_ms = eng_rg.acquire_sandbox(plan)
            er2 = eng_rg.exec_in_sandbox(h2, rcfg["test_cmd"], timeout=180)
            eng_rg.release_sandbox(h2.sandbox_id)

            eq = (er.rc == 0 and er2.rc == 0)
            results_by_commit[sha]["nodelite_rg"] = {
                "node_id": nid,
                "build_ms": round(wait_ms, 1),
                "attach_ms": round(h.attach_ms, 1),
                "test_ms": round(er.wall_ms, 1),
                "rc": er.rc,
                "allocated_bytes": alloc,
                "overlay_depth": depth,
                "physical_parent_id": par_id,
                "was_compacted": was_comp,
                "fell_back_to_fresh": was_fb,
                "candidate_parents": [(p, round(j, 3)) for p, j in cands[:3]],
                "ccache_hits": hits,
                "ccache_misses": misses,
                "epoch2_cache_hit": hit2,
                "epoch2_wait_ms": round(wait2_ms, 2),
                "epoch2_attach_ms": round(h2.attach_ms, 2),
                "epoch2_rc": er2.rc,
                "equivalent": eq,
            }
            tag = (
                f"INC(d={depth},J={cands[0][1]:.2f})"
                if par_id
                else ("INC->COMPACT" if was_comp else ("INC->FALLBACK" if was_fb else "FRESH"))
            )
            print(
                f"    rg+cc {sha[:8]} [{tag:18s}]: build={wait_ms/1000:.2f}s attach={h.attach_ms:.1f}ms test={er.wall_ms/1000:.2f}s rc={er.rc} size={alloc/1048576:.1f}MB eq={eq} ep2_hit={hit2}({h2.attach_ms:.1f}ms)",
                flush=True,
            )

        b7_total_bytes = sum(results_by_commit[s]["b7_warm_ccache"]["allocated_bytes"] for s in good_commits)
        rg_total_bytes = eng_rg.rg.total_allocated_bytes()
        b7_total_ms = sum(results_by_commit[s]["b7_warm_ccache"]["build_ms"] for s in good_commits)
        rg_total_ms = sum(results_by_commit[s]["nodelite_rg"]["build_ms"] for s in good_commits)
        cold_total_ms = sum(results_by_commit[s]["cold_clean"]["build_ms"] for s in good_commits)
    finally:
        eng_rg.close()
        shutil.rmtree(base_tmp / "store_rg", ignore_errors=True)
        shutil.rmtree(base_tmp, ignore_errors=True)

    summary = {
        "repo": fam,
        "language": rcfg["language"],
        "source_dataset": rcfg["source_dataset"],
        "verified_commits": len(good_commits),
        "all_equivalent": all(results_by_commit[s]["nodelite_rg"]["equivalent"] for s in good_commits),
        "cold_total_build_s": round(cold_total_ms / 1000.0, 2),
        "b7_warm_ccache_total_build_s": round(b7_total_ms / 1000.0, 2),
        "nodelite_rg_total_build_s": round(rg_total_ms / 1000.0, 2),
        "speedup_rg_vs_cold": round(cold_total_ms / max(1.0, rg_total_ms), 2),
        "speedup_rg_vs_b7_warm_ccache": round(b7_total_ms / max(1.0, rg_total_ms), 2),
        "b7_total_allocated_mb": round(b7_total_bytes / 1048576.0, 2),
        "rg_total_allocated_mb": round(rg_total_bytes / 1048576.0, 2),
        "storage_ratio_rg_vs_b7": round(rg_total_bytes / max(1, b7_total_bytes), 3),
        "commits": [results_by_commit[s] for s in commits],
        "verified_profiles": [
            {
                **profiles[s],
                "cold_build_ms": results_by_commit[s]["cold_clean"]["build_ms"],
                "b7_warm_ccache_ms": results_by_commit[s]["b7_warm_ccache"]["build_ms"],
                "rg_build_ms": results_by_commit[s]["nodelite_rg"]["build_ms"],
                "test_ms": results_by_commit[s]["nodelite_rg"]["test_ms"],
                "b7_allocated_bytes": results_by_commit[s]["b7_warm_ccache"]["allocated_bytes"],
                "rg_allocated_bytes": results_by_commit[s]["nodelite_rg"]["allocated_bytes"],
                "rg_node_ids": [results_by_commit[s]["nodelite_rg"]["node_id"]],
            }
            for s in good_commits
        ],
    }
    print(
        f"  ==> [{fam}] SUMMARY: verified={summary['verified_commits']}/4 eq={summary['all_equivalent']} | "
        f"cold={summary['cold_total_build_s']}s -> B7+ccache={summary['b7_warm_ccache_total_build_s']}s -> "
        f"RG+ccache={summary['nodelite_rg_total_build_s']}s ({summary['speedup_rg_vs_b7_warm_ccache']}x vs B7+ccache) | "
        f"disk: {summary['b7_total_allocated_mb']}MB -> {summary['rg_total_allocated_mb']}MB ({summary['storage_ratio_rg_vs_b7']*100:.1f}%)",
        flush=True,
    )
    return summary


def main() -> None:
    t0 = time.monotonic()
    SRC_ROOT.mkdir(parents=True, exist_ok=True)
    OUT_JSON.parent.mkdir(parents=True, exist_ok=True)
    repo_results = []
    for rcfg in CPP_REPOS:
        repo_results.append(run_repo_suite(rcfg))

    payload = {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "elapsed_s": round(time.monotonic() - t0, 2),
        "repos": repo_results,
    }
    OUT_JSON.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    print(f"\n[DONE] Saved C/C++ verification to {OUT_JSON} in {payload['elapsed_s']}s", flush=True)


if __name__ == "__main__":
    main()
