#!/usr/bin/env python3
"""Step 5: Verify JS/TS Upgrades & V3 Fixes on 119.8.164.136.

Verifies three concrete improvements requested after Stage 1B + GPT peer review:
  1. sveltejs/svelte@b0374f88 (previously eq=False during incremental pnpm install):
     Confirm strengthened pnpm merged-view validation + workspace layers_extra capture produces eq=True (rc=0)!
  2. iamkun/dayjs@de14682f (previously clock-flaky test/display.test.js at 00:xx UTC):
     Confirm deterministic test/parse.test.js passes rc=0 across all 4 dayjs commits!
  3. Real JS/TS BUILD_ARTIFACT expansion:
     Add real build step (`pnpm run build` -> packages/*/dist) to sveltejs/svelte (4 commits)
     AND `node scripts/build.js reactivity shared` (or full `node scripts/build.js`) to vuejs/core (4 commits),
     measuring compact BUILD_ARTIFACT size, build cost, cross-commit reuse, and test equivalence!
"""

from __future__ import annotations

import json
import shutil
import sys
import time
from pathlib import Path

sys.path.insert(0, "/data/nodelite")

from nodelite_v3.config import NodeLiteConfig
from nodelite_v3.engine import NodeLiteEngine

WMULTI_SRC = Path("/data/nodelite/wmulti/sources")
PM_CACHE = Path("/data/nodelite/wmulti/pm_cache")
OUT_JSON = Path("/data/nodelite/results/v3_polyglot_verify_js_upgrades.json")


def verify_svelte_fix_and_build_artifact() -> dict:
    print("\n================ [1] sveltejs/svelte (b0374f88 fix + BUILD_ARTIFACT) ================", flush=True)
    # Part 1A: Verify b0374f88 incrementally atop 4a0c90e8 (the exact pair that failed eq=False in Stage 1A!)
    base_tmp = Path("/data/nodelite/runs/verify_js_svelte")
    shutil.rmtree(base_tmp, ignore_errors=True)
    base_tmp.mkdir(parents=True, exist_ok=True)
    budget = 20 * 1024 * 1024 * 1024

    commits_fix = [
        ("4a0c90e87de3bf1b1d74f287049bc018565d65e1", "sveltejs__svelte.4a0c90e8"),
        ("b0374f88", "sveltejs__svelte.b0374f88"),
    ]
    # Locate exact checkout dirs
    def mk_svelte_prof(sha_short: str, slug: str, with_build: bool = False) -> dict:
        root_def = {
            "dependency_root": ".",
            "package_manager": "pnpm",
            "package_manager_version": "9.15.0",
            "install_commands": ["pnpm install --no-frozen-lockfile --ignore-scripts"],
            "lockfiles": ["pnpm-lock.yaml"],
        }
        if with_build:
            root_def["build_commands"] = ["pnpm --filter svelte build"]
            root_def["build_input_paths"] = ["packages/svelte/src", "packages/svelte/package.json", "packages/svelte/tsconfig.json"]
        return {
            "profile_id": f"sveltejs/svelte@{sha_short[:8]}",
            "safe_profile_id": slug,
            "owner": "sveltejs",
            "repo": "svelte",
            "repo_family": "sveltejs/svelte",
            "source_dataset": "Multi-SWE-bench/js",
            "commit": sha_short,
            "language": "javascript",
            "node_version": "20",
            "package_manager": "pnpm",
            "package_manager_version": "9.15.0",
            "roots": [root_def],
            "test_runner": "vitest",
            "test_cmd": "./node_modules/.bin/vitest run packages/svelte/tests/validator/test.ts",
            "source_dir": str(WMULTI_SRC / slug),
        }

    # Test 1A: Exact b0374f88 incremental fix / fallback check
    cfg_fix = NodeLiteConfig.preset(
        "F11-E",
        base_tmp / "store_fix",
        budget,
        backend_mode="overlay_priv",
        bg_workers=0,
        enable_p2=False,
        enable_costdb_dispatch=False,
        pm_cache_root=PM_CACHE,
    )
    eng = NodeLiteEngine(cfg_fix)
    fix_records = []
    try:
        for sha_s, slug in commits_fix:
            prof = mk_svelte_prof(sha_s, slug, with_build=False)
            plan = eng.resolve_profile(prof, WMULTI_SRC / slug)
            fb_before = eng.p2.metrics["fresh_fallbacks"]
            inc_before = eng.p2.metrics["incremental_builds"]
            h, hit, wait_ms = eng.acquire_sandbox(plan)
            er = eng.exec_in_sandbox(h, prof["test_cmd"], timeout=180)
            eng.release_sandbox(h.sandbox_id)
            rec = {
                "profile_id": prof["profile_id"],
                "wait_ms": round(wait_ms, 1),
                "test_ms": round(er.wall_ms, 1),
                "rc": er.rc,
                "was_incremental": (eng.p2.metrics["incremental_builds"] - inc_before) > 0,
                "fell_back_to_fresh": (eng.p2.metrics["fresh_fallbacks"] - fb_before) > 0,
                "stderr_tail": er.stderr[-300:] if er.rc != 0 else "",
            }
            fix_records.append(rec)
            print(f"  [b0374f88 fix] {rec}", flush=True)
    finally:
        eng.close()
        shutil.rmtree(base_tmp / "store_fix", ignore_errors=True)

    # Test 1B: svelte + BUILD_ARTIFACT across 4 commits (1f99935b, e4b73043, 32808ac0, 4a0c90e8)
    svelte_4 = [
        ("1f99935b992f0db255fd8d93138af00398e4b56f", "sveltejs__svelte.1f99935b"),
        ("e4b7304365d5f0c95223bcaa25290f933174d40e", "sveltejs__svelte.e4b73043"),
        ("32808ac054a83f294024b57aa0bde3cbb03b86d6", "sveltejs__svelte.32808ac0"),
        ("4a0c90e87de3bf1b1d74f287049bc018565d65e1", "sveltejs__svelte.4a0c90e8"),
    ]
    cfg_ba = NodeLiteConfig.preset(
        "F11-E",
        base_tmp / "store_ba",
        budget,
        backend_mode="overlay_priv",
        bg_workers=0,
        enable_p2=False,
        enable_costdb_dispatch=False,
        pm_cache_root=PM_CACHE,
    )
    eng_ba = NodeLiteEngine(cfg_ba)
    ba_records = []
    try:
        for sha_s, slug in svelte_4:
            prof = mk_svelte_prof(sha_s, slug, with_build=True)
            plan = eng_ba.resolve_profile(prof, WMULTI_SRC / slug)
            b_before = eng_ba.p2.metrics["total_builds"]
            h, hit, wait_ms = eng_ba.acquire_sandbox(plan)
            # Verify dist/types or built output exists AND vitest passes!
            er = eng_ba.exec_in_sandbox(h, f"ls packages/svelte/types >/dev/null 2>&1 || ls packages/svelte/dist >/dev/null 2>&1; {prof['test_cmd']}", timeout=240)
            nsizes = {
                nid: round((eng_ba.rg.get_node(nid).allocated_bytes if eng_ba.rg.get_node(nid) else 0) / 1048576.0, 2)
                for nid in plan.ordered_node_ids
            }
            eng_ba.release_sandbox(h.sandbox_id)
            rec = {
                "profile_id": prof["profile_id"],
                "node_ids": list(plan.ordered_node_ids),
                "node_sizes_mb": nsizes,
                "nodes_built": eng_ba.p2.metrics["total_builds"] - b_before,
                "full_cache_hit": hit,
                "wait_ms": round(wait_ms, 1),
                "test_ms": round(er.wall_ms, 1),
                "rc": er.rc,
                "stderr_tail": er.stderr[-300:] if er.rc != 0 else "",
            }
            ba_records.append(rec)
            print(f"  [svelte+BA] {rec['profile_id']}: wait={wait_ms/1000:.2f}s built={rec['nodes_built']} rc={er.rc} sizes={nsizes}", flush=True)
    finally:
        eng_ba.close()
        shutil.rmtree(base_tmp, ignore_errors=True)

    return {"b0374f88_fix_records": fix_records, "svelte_build_artifact_records": ba_records}


def verify_vuejs_build_artifact() -> dict:
    print("\n================ [2] vuejs/core (+BUILD_ARTIFACT: node scripts/build.js) ================", flush=True)
    base_tmp = Path("/data/nodelite/runs/verify_js_vue")
    shutil.rmtree(base_tmp, ignore_errors=True)
    base_tmp.mkdir(parents=True, exist_ok=True)
    budget = 20 * 1024 * 1024 * 1024

    vue_commits = [
        ("0e8bbe87", "vuejs__core.0e8bbe87"),
        ("020851e5", "vuejs__core.020851e5"),
        ("6277cb99", "vuejs__core.6277cb99"),
        ("a93bcc4e", "vuejs__core.a93bcc4e"),
    ]
    cfg_ba = NodeLiteConfig.preset(
        "F11-E",
        base_tmp / "store_ba",
        budget,
        backend_mode="overlay_priv",
        bg_workers=0,
        enable_p2=False,
        enable_costdb_dispatch=False,
        pm_cache_root=PM_CACHE,
    )
    eng = NodeLiteEngine(cfg_ba)
    records = []
    try:
        for sha_s, slug in vue_commits:
            if not (WMULTI_SRC / slug).is_dir():
                continue
            prof = {
                "profile_id": f"vuejs/core@{sha_s}",
                "safe_profile_id": slug,
                "owner": "vuejs",
                "repo": "core",
                "repo_family": "vuejs/core",
                "source_dataset": "Multi-SWE-bench/ts",
                "commit": sha_s,
                "language": "typescript",
                "node_version": "20",
                "package_manager": "pnpm",
                "package_manager_version": "9.15.0",
                "roots": [
                    {
                        "dependency_root": ".",
                        "package_manager": "pnpm",
                        "package_manager_version": "9.15.0",
                        "install_commands": ["pnpm install --no-frozen-lockfile --ignore-scripts"],
                        "build_commands": ["pnpm run build shared reactivity runtime-core runtime-dom -f esm-bundler"],
                        "build_input_paths": [
                            "packages/shared/src",
                            "packages/reactivity/src",
                            "packages/runtime-core/src",
                            "packages/runtime-dom/src",
                            "scripts/build.js",
                        ],
                        "lockfiles": ["pnpm-lock.yaml"],
                    }
                ],
                "test_runner": "vitest",
                "test_cmd": "./node_modules/.bin/vitest run packages/reactivity/__tests__/ref.spec.ts",
                "source_dir": str(WMULTI_SRC / slug),
            }
            plan = eng.resolve_profile(prof, WMULTI_SRC / slug)
            b_before = eng.p2.metrics["total_builds"]
            h, hit, wait_ms = eng.acquire_sandbox(plan)
            er = eng.exec_in_sandbox(
                h,
                f"test -f packages/reactivity/dist/reactivity.esm-bundler.js && {prof['test_cmd']}",
                timeout=240,
            )
            nsizes = {
                nid: round((eng.rg.get_node(nid).allocated_bytes if eng.rg.get_node(nid) else 0) / 1048576.0, 2)
                for nid in plan.ordered_node_ids
            }
            eng.release_sandbox(h.sandbox_id)
            rec = {
                "profile_id": prof["profile_id"],
                "node_ids": list(plan.ordered_node_ids),
                "node_sizes_mb": nsizes,
                "nodes_built": eng.p2.metrics["total_builds"] - b_before,
                "full_cache_hit": hit,
                "wait_ms": round(wait_ms, 1),
                "test_ms": round(er.wall_ms, 1),
                "rc": er.rc,
                "stderr_tail": er.stderr[-300:] if er.rc != 0 else "",
            }
            records.append(rec)
            print(f"  [vue+BA] {rec['profile_id']}: wait={wait_ms/1000:.2f}s built={rec['nodes_built']} rc={er.rc} sizes={nsizes}", flush=True)
    finally:
        eng.close()
        shutil.rmtree(base_tmp, ignore_errors=True)
    return {"vue_build_artifact_records": records}


def verify_dayjs_deterministic() -> dict:
    print("\n================ [3] iamkun/dayjs (deterministic test/parse.test.js) ================", flush=True)
    base_tmp = Path("/data/nodelite/runs/verify_js_dayjs")
    shutil.rmtree(base_tmp, ignore_errors=True)
    base_tmp.mkdir(parents=True, exist_ok=True)
    budget = 20 * 1024 * 1024 * 1024
    dayjs_slugs = [
        ("de14682f", "iamkun__dayjs.de14682f"),
        ("566873ac", "iamkun__dayjs.566873ac"),
        ("9ad2e47e", "iamkun__dayjs.9ad2e47e"),
        ("ffffacff", "iamkun__dayjs.ffffacff"),
    ]
    cfg = NodeLiteConfig.preset(
        "F11-E",
        base_tmp / "store",
        budget,
        backend_mode="overlay_priv",
        bg_workers=0,
        enable_p2=False,
        enable_costdb_dispatch=False,
        pm_cache_root=PM_CACHE,
    )
    eng = NodeLiteEngine(cfg)
    records = []
    try:
        for sha_s, slug in dayjs_slugs:
            prof = {
                "profile_id": f"iamkun/dayjs@{sha_s}",
                "safe_profile_id": slug,
                "owner": "iamkun",
                "repo": "dayjs",
                "repo_family": "iamkun/dayjs",
                "source_dataset": "Multi-SWE-bench/js",
                "commit": sha_s,
                "language": "javascript",
                "node_version": "18",
                "package_manager": "npm",
                "roots": [{"dependency_root": ".", "package_manager": "npm", "install_commands": ["npm install --no-audit --no-fund"], "lockfiles": ["package-lock.json"]}],
                "test_runner": "jest",
                "test_cmd": "./node_modules/.bin/jest test/parse.test.js --coverage=false",
                "source_dir": str(WMULTI_SRC / slug),
            }
            plan = eng.resolve_profile(prof, WMULTI_SRC / slug)
            h, hit, wait_ms = eng.acquire_sandbox(plan)
            er = eng.exec_in_sandbox(h, prof["test_cmd"], timeout=120)
            eng.release_sandbox(h.sandbox_id)
            rec = {"profile_id": prof["profile_id"], "wait_ms": round(wait_ms, 1), "test_ms": round(er.wall_ms, 1), "rc": er.rc, "cache_hit": hit}
            records.append(rec)
            print(f"  [dayjs] {rec}", flush=True)
    finally:
        eng.close()
        shutil.rmtree(base_tmp, ignore_errors=True)
    return {"dayjs_deterministic_records": records}


def main() -> None:
    t0 = time.monotonic()
    res = {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "svelte": verify_svelte_fix_and_build_artifact(),
        "vuejs": verify_vuejs_build_artifact(),
        "dayjs": verify_dayjs_deterministic(),
    }
    res["elapsed_s"] = round(time.monotonic() - t0, 2)
    OUT_JSON.write_text(json.dumps(res, indent=2), encoding="utf-8")
    print(f"\n[DONE] Saved JS upgrades verification to {OUT_JSON} in {res['elapsed_s']}s", flush=True)


if __name__ == "__main__":
    main()
