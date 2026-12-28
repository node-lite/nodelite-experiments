#!/usr/bin/env python3
"""ICML 2027 Phase 0 Step B: Build & Freeze Tri-Language Catalogs, Verify Positive/Negative
Controls, Measure Physical Working Sets, and Freeze Step 2.1 Three-Tier Cache Budgets.

Outputs under `/data/nodelite/icml2027_frozen/`:
  - `wmulti_js_build_29.json`       (29 commits across 7 JS/TS repos; real build artifacts)
  - `microbench_depth_catalog.json` (4 distinct DEP_ROOT chains for vuejs/core & axios/axios)
  - `wmulti_python_8.json`          (8 commits: astropy 4c + django 4c)
  - `wmulti_cpp_8.json`             (8 commits: zstd 4c + fmt 4c, supports_incremental=True on both!)
  - `streams/{js,js_no_abs,python,cpp}_seed_{2027,2028,2029,2030}.json`
  - `preflight.json`                (per-commit positive + negative control + 3x dayjs determinism)
  - `manifest.json`                 (frozen SHA, byte budgets, monotonicity/feasibility checks)
"""

from __future__ import annotations

import json
import os
import random
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

sys.path.insert(0, "/data/nodelite/work_icml2027/v3")

from nodelite_v3.config import NodeLiteConfig
from nodelite_v3.engine import NodeLiteEngine
from nodelite_v3.fingerprinting import build_profile_specs
from nodelite_v3.storage_meter import measure_dir_usage

ROOT = Path("/data/nodelite")
FROZEN_DIR = ROOT / "icml2027_frozen"
SOURCES_DIR = FROZEN_DIR / "sources"
STREAMS_DIR = FROZEN_DIR / "streams"
GIT_CLONES = ROOT / "datasets/v3_audit/git_clones"
WMULTI_OLD_SRC = ROOT / "wmulti/sources"
POLY_OLD_CAT = ROOT / "wmulti_polyglot/wmulti_polyglot_catalog.json"
PM_CACHE_JS = ROOT / "wmulti/pm_cache"
PM_CACHE_PY = ROOT / "wmulti_polyglot/pm_cache_py"


DOCKER_BASE_IMAGE = "nodelite-icml-base:v1"


def _apply_budget_fallback(eco: str, entry: dict[str, Any]) -> dict[str, Any]:
    """Deterministic pre-registered budget derivation with single-tier feasibility fallback.

    If `0.85 * rg_ws < max_single_b7` (which occurs on small multi-commit catalogs where RG
    deduplicates >5x relative to B7), elevate `B_med = max(B_med_raw, int(1.85 * max_single_b7))`
    so B7+P2 remains feasible while preserving `B_med_raw_candidate` for full transparency.
    """
    b_dict = dict(entry["budgets_bytes"])
    max_b7 = int(entry["max_single_b7_bytes"])
    rg_ws = int(entry["rg_ws_bytes"])
    b7_ws = int(entry["b7_ws_bytes"])
    n_prof = int(entry.get("n_profiles", 0))
    b_med_raw = int(b_dict.get("B_med_raw_candidate", b_dict["B_med"]))
    if b_med_raw < max_b7:
        b_med = max(b_med_raw, int(1.85 * max_b7))
        b_dict["B_med_raw_candidate"] = b_med_raw
        b_dict["B_med"] = b_med
        b_dict["single_tier_exception"] = True
        b_dict["fallback_rule"] = (
            f"Pre-registered Dev fallback for small {n_prof}-commit {eco} catalog "
            f"where RG working set ({rg_ws/1e6:.1f} MB) is {b7_ws/max(1,rg_ws):.1f}x smaller than "
            f"B7 working set ({b7_ws/1e6:.1f} MB) and 0.85*rg_ws < max_single_b7 ({max_b7/1e6:.1f} MB): "
            f"set B_med = 1.85 * max_single_b7 = {b_med:,} B ({100.0*b_med/max(1,b7_ws):.1f}% of B7 working set) "
            f"so B7+P2 remains feasible."
        )
    return b_dict


def _inspect_docker_base_digest(image: str = DOCKER_BASE_IMAGE) -> str:
    try:
        r = subprocess.run(
            ["docker", "image", "inspect", image, "--format", "{{.Id}}"],
            capture_output=True,
            text=True,
            timeout=15,
        )
        if r.returncode == 0 and r.stdout.strip():
            return r.stdout.strip()
    except Exception:
        pass
    return ""


def checkout_with_git(repo_slug: str, sha: str) -> Path:
    """Shallow-fetch exact commit preserving real `.git` HEAD (required by vue scripts/build.js)."""
    dest = SOURCES_DIR / f"{repo_slug}.{sha[:8]}"
    if (dest / ".git").exists():
        cur = subprocess.run(["git", "-C", str(dest), "rev-parse", "HEAD"], capture_output=True, text=True)
        if cur.returncode == 0 and cur.stdout.strip().startswith(sha[:8]):
            return dest
    shutil.rmtree(dest, ignore_errors=True)
    bare = GIT_CLONES / repo_slug
    url = subprocess.run(
        ["git", "-C", str(bare), "remote", "get-url", "origin"],
        capture_output=True, text=True, check=True,
    ).stdout.strip()
    tmp = SOURCES_DIR / f".tmp_{repo_slug}.{sha[:8]}"
    shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", str(tmp)], check=True)
    subprocess.run(["git", "-C", str(tmp), "remote", "add", "origin", url], check=True)
    subprocess.run(["git", "-C", str(tmp), "fetch", "--depth=1", "origin", sha], check=True)
    subprocess.run(["git", "-C", str(tmp), "checkout", "-q", "FETCH_HEAD"], check=True)
    tmp.rename(dest)
    return dest


def resolve_full_sha(repo_slug: str, short_sha: str) -> str:
    bare = GIT_CLONES / repo_slug
    return subprocess.run(
        ["git", "-C", str(bare), "rev-parse", short_sha],
        capture_output=True, text=True, check=True,
    ).stdout.strip()


def find_prettier_fast_test(src_dir: Path) -> str:
    """Select a deterministic fast Jest format test present across all 3 Prettier commits."""
    for rel in (
        "tests/format/json/json-test/jsfmt.spec.js",
        "tests/format/json/json/jsfmt.spec.js",
        "tests/format/js/comments/jsfmt.spec.js",
    ):
        if (src_dir / rel).is_file():
            return f"./node_modules/.bin/jest {rel} --runInBand"
    hits = sorted((src_dir / "tests/format/json").rglob("*.spec.js"))
    assert hits, f"No json spec found under {src_dir}/tests/format/json"
    rel = hits[0].relative_to(src_dir).as_posix()
    return f"./node_modules/.bin/jest {rel} --runInBand"


def build_frozen_catalogs() -> dict[str, Any]:
    FROZEN_DIR.mkdir(parents=True, exist_ok=True)
    SOURCES_DIR.mkdir(parents=True, exist_ok=True)
    STREAMS_DIR.mkdir(parents=True, exist_ok=True)

    old_poly = json.loads(POLY_OLD_CAT.read_text())
    old_profs = old_poly if isinstance(old_poly, list) else old_poly.get("profiles", [])

    def by_repo(repo_full: str) -> list[dict[str, Any]]:
        return [json.loads(json.dumps(p)) for p in old_profs if f"{p.get('owner','')}/{p.get('repo','')}" == repo_full]

    # ---- 1. Wmulti-JS+Build (exact 29 commits across 7 repos) ----
    js_profiles: list[dict[str, Any]] = []

    # 1a. advplyr/audiobookshelf (4c) — real HTML-parse artifact verification + Mocha
    abs_test_cmd = (
        "node -e \"const fs=require('fs'),h=fs.readFileSync('client/dist/index.html','utf8');"
        "if(!/<html|<!doctype/i.test(h)||h.length<500) process.exit(2);\" && "
        "./node_modules/.bin/mocha 'test/server/finders/BookFinder.test.js' --exit --timeout 30000"
    )
    for p in by_repo("advplyr/audiobookshelf"):
        p["test_cmd"] = abs_test_cmd
        p["artifact_neg_delete"] = "client/dist/index.html"
        p["source_dataset"] = "Selected-GitHub-History (non-SWE-bench)"
        js_profiles.append(p)

    # 1b. vuejs/core (6c) — real .git HEAD + pnpm run build + ESM artifact import + vitest
    vue_test_cmd = (
        "node --input-type=module -e \""
        "import {escapeHtml,camelize} from './packages/shared/dist/shared.esm-bundler.js';"
        "if(escapeHtml('<a&b>')!=='&lt;a&amp;b&gt;'||camelize('foo-bar')!=='fooBar') process.exit(2);\" && "
        "./node_modules/.bin/vitest run packages/reactivity/__tests__/ref.spec.ts"
    )
    vue_profs_all = by_repo("vuejs/core")
    for p in vue_profs_all:
        full_sha = resolve_full_sha("vuejs__core", p["commit"])
        src = checkout_with_git("vuejs__core", full_sha)
        p["commit"] = full_sha
        p["source_dir"] = str(src)
        p["test_cmd"] = vue_test_cmd
        p["artifact_neg_delete"] = "packages/shared/dist/shared.esm-bundler.js"
        p["roots"] = [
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
        ]
        js_profiles.append(p)

    # 1c. sveltejs/svelte (5c = 4 base + natural counterexample b0374f88) — real UMD compiler execution + vitest
    svelte_test_cmd = (
        "node -e \"const s=require('./packages/svelte/compiler/index.js');"
        "const o=s.compile('<script>let x=1;</script><p>{x}</p>',{});"
        "if(!o||!o.js||!o.js.code||o.js.code.length<50) process.exit(2);\" && "
        "./node_modules/.bin/vitest run packages/svelte/tests/validator/test.ts"
    )
    svelte_profs = by_repo("sveltejs/svelte")
    # Ensure b0374f88 is included (5th commit!)
    if not any(p["commit"].startswith("b0374f88") for p in svelte_profs):
        tpl = json.loads(json.dumps(svelte_profs[-1]))
        b037_sha = resolve_full_sha("sveltejs__svelte", "b0374f88")
        tpl["commit"] = b037_sha
        tpl["profile_id"] = "sveltejs/svelte@b0374f88"
        tpl["safe_profile_id"] = "sveltejs__svelte.b0374f88"
        tpl["source_dir"] = str(WMULTI_OLD_SRC / "sveltejs__svelte.b0374f88")
        svelte_profs.append(tpl)
    for p in svelte_profs:
        p["test_cmd"] = svelte_test_cmd
        p["artifact_neg_delete"] = "packages/svelte/compiler/index.js"
        p["roots"] = [
            {
                "dependency_root": ".",
                "package_manager": "pnpm",
                "package_manager_version": "9.15.0",
                "install_commands": ["pnpm install --no-frozen-lockfile --ignore-scripts"],
                "build_commands": ["pnpm --filter svelte build"],
                "build_input_paths": [
                    "packages/svelte/src",
                    "packages/svelte/package.json",
                    "packages/svelte/tsconfig.json",
                    "packages/svelte/rollup.config.js",
                ],
                "lockfiles": ["pnpm-lock.yaml"],
            }
        ]
        js_profiles.append(p)

    # 1d. prettier/prettier (3c from SWE-PolyBench: exact pair b50dfd19 & 985b895c + J=0.9967 20fad630)
    pret_shas = [
        "b50dfd1974d33abb980e9b4df949913932eeb478",
        "985b895c47d1b9da25cde0c0b56376606b9c1559",
        "20fad630fab9f62ad37220ffdc7fbff1faf0f2af",
    ]
    for sha in pret_shas:
        src = checkout_with_git("prettier__prettier", sha)
        tcmd = find_prettier_fast_test(src)
        js_profiles.append(
            {
                "profile_id": f"prettier/prettier@{sha[:8]}",
                "safe_profile_id": f"prettier__prettier.{sha[:8]}",
                "owner": "prettier",
                "repo": "prettier",
                "repo_family": "prettier/prettier",
                "source_dataset": "SWE-PolyBench/js",
                "commit": sha,
                "language": "javascript",
                "node_version": "20",
                "package_manager": "yarn",
                "package_manager_version": "1.22.22",
                "roots": [
                    {
                        "dependency_root": ".",
                        "package_manager": "yarn",
                        "package_manager_version": "1.22.22",
                        "install_commands": ["yarn install --ignore-scripts"],
                        "lockfiles": ["yarn.lock"],
                    }
                ],
                "test_runner": "jest",
                "test_cmd": tcmd,
                "source_dir": str(src),
            }
        )

    # 1e. axios/axios (3c)
    ax_main = by_repo("axios/axios")
    js_profiles.extend(ax_main)

    # 1f. iamkun/dayjs (4c, deterministic test/parse.test.js)
    for p in by_repo("iamkun/dayjs"):
        p["test_cmd"] = "./node_modules/.bin/jest test/parse.test.js"
        js_profiles.append(p)

    # 1g. anuraghazra/github-readme-stats (4c)
    js_profiles.extend(by_repo("anuraghazra/github-readme-stats"))

    assert len(js_profiles) == 29, f"Expected 29 JS/TS commits, got {len(js_profiles)}"

    # ---- 2. Microbenchmark Depth=3 Catalog (4 distinct DEP_ROOT nodes for vuejs/core & axios/axios) ----
    vue4_sha = "5cef325f41e3b38657c72fa1a38dedeee1c7a60a"
    vue4_src = checkout_with_git("vuejs__core", vue4_sha)
    vue4_prof = json.loads(json.dumps(js_profiles[4]))  # clone vue template
    vue4_prof.update(
        {
            "profile_id": f"vuejs/core@{vue4_sha[:8]}",
            "safe_profile_id": f"vuejs__core.{vue4_sha[:8]}",
            "commit": vue4_sha,
            "source_dir": str(vue4_src),
        }
    )
    # Remove build_commands in depth microbenchmark so we measure pure DEP_ROOT overlay depth
    vue_depth_chain = []
    for short in ("0e8bbe87", "edf25726", "a93bcc4e"):
        p = json.loads(json.dumps(next(x for x in js_profiles if x["repo"] == "core" and x["commit"].startswith(short))))
        p["roots"][0].pop("build_commands", None)
        p["test_cmd"] = "./node_modules/.bin/vitest run packages/reactivity/__tests__/ref.spec.ts"
        vue_depth_chain.append(p)
    vue4_clean = json.loads(json.dumps(vue4_prof))
    vue4_clean["roots"][0].pop("build_commands", None)
    vue4_clean["test_cmd"] = "./node_modules/.bin/vitest run packages/reactivity/__tests__/ref.spec.ts"
    vue_depth_chain.append(vue4_clean)

    ax4_sha = "f7adacdbaa569281253c8cfc623ad3f4dc909c60"
    ax4_src = checkout_with_git("axios__axios", ax4_sha)
    ax4_prof = json.loads(json.dumps(ax_main[-1]))
    ax4_prof.update(
        {
            "profile_id": f"axios/axios@{ax4_sha[:8]}",
            "safe_profile_id": f"axios__axios.{ax4_sha[:8]}",
            "commit": ax4_sha,
            "source_dir": str(ax4_src),
        }
    )
    ax_depth_chain = [json.loads(json.dumps(x)) for x in ax_main] + [ax4_prof]

    # Verify 4 distinct DEP_ROOT IDs on both chains
    probe_cfg = NodeLiteConfig.preset("NodeLite-V3", Path("/tmp/fp_depth_chk"), 10**10, backend_mode="mock", bg_workers=0)
    for cname, chain in (("vuejs/core", vue_depth_chain), ("axios/axios", ax_depth_chain)):
        nids = [build_profile_specs(p, Path(p["source_dir"]), probe_cfg)[1][0].node_id for p in chain]
        assert len(set(nids)) == 4, f"Depth chain {cname} expected 4 distinct DEP_ROOTs, got {nids}"

    # ---- 3. Wmulti-Python (exact 8 commits: astropy 4c + django 4c) ----
    py_profiles = by_repo("astropy/astropy") + by_repo("django/django")
    assert len(py_profiles) == 8, f"Expected 8 Python commits, got {len(py_profiles)}"

    # ---- 4. Wmulti-C/C++ (exact 8 commits: zstd 4c + fmt 4c, supports_incremental=True on BOTH!) ----
    cpp_profiles = by_repo("facebook/zstd") + by_repo("fmtlib/fmt")
    assert len(cpp_profiles) == 8, f"Expected 8 C/C++ commits, got {len(cpp_profiles)}"
    for p in cpp_profiles:
        if p.get("repo") == "zstd":
            # zstd CMake tests/CMakeLists.txt defines fuzzer binary directly (no add_test entries),
            # so invoke the compiled fuzzer test suite directly instead of ctest (which exits 0 on 0 tests!).
            p["test_cmd"] = "./build_out/tests/fuzzer -i50 -s1"
        for r in p["roots"]:
            r["supports_incremental"] = True  # NEVER manually disable fmt/zstd incremental!

    # Write initial catalogs (before filling measured working-set bytes)
    (FROZEN_DIR / "wmulti_js_build_29.json").write_text(json.dumps({"profiles": js_profiles}, indent=2))
    (FROZEN_DIR / "microbench_depth_catalog.json").write_text(
        json.dumps({"vuejs/core": vue_depth_chain, "axios/axios": ax_depth_chain}, indent=2)
    )
    (FROZEN_DIR / "wmulti_python_8.json").write_text(json.dumps({"profiles": py_profiles}, indent=2))
    (FROZEN_DIR / "wmulti_cpp_8.json").write_text(json.dumps({"profiles": cpp_profiles}, indent=2))
    print(f"Wrote 4 frozen catalogs: JS={len(js_profiles)}, Py={len(py_profiles)}, C++={len(cpp_profiles)}", flush=True)
    return {
        "js": js_profiles,
        "python": py_profiles,
        "cpp": cpp_profiles,
        "microbench": {"vuejs/core": vue_depth_chain, "axios/axios": ax_depth_chain},
    }


def measure_working_set_and_preflight(
    eco: str,
    profiles: list[dict[str, Any]],
    pm_cache: Path,
) -> dict[str, Any]:
    """Run clean cold-cache B7 and RG passes under ample budget, verify tests + negative controls,
    and derive exact Step 2.1 three-tier physical budgets."""
    print(f"\n================ [{eco.upper()}] Cold Working-Set & Preflight ({len(profiles)} commits) ================", flush=True)
    ample_budget = 60 * 1024 * 1024 * 1024  # 60 GiB ample capacity
    run_base = FROZEN_DIR / "runs" / f"ws_{eco}"
    shutil.rmtree(run_base, ignore_errors=True)
    run_base.mkdir(parents=True, exist_ok=True)

    # Pass 1: Clean RG pass (builds all unique nodes once, runs pos tests + neg controls + 3x dayjs check)
    rg_store = run_base / "rg_store"
    cfg_rg = NodeLiteConfig.preset(
        "NodeLite-V3",
        rg_store,
        ample_budget,
        backend_mode="overlay_priv",
        enable_p2=False,
        bg_workers=0,
        pm_cache_root=pm_cache,
    )
    eng_rg = NodeLiteEngine(cfg_rg)
    rg_per_commit = []
    try:
        for idx, p in enumerate(profiles, 1):
            plan = eng_rg.resolve_profile(p, Path(p["source_dir"]))
            h, hit, wait_ms = eng_rg.acquire_sandbox(plan)
            er = eng_rg.exec_in_sandbox(h, p["test_cmd"], timeout=300)

            # Dayjs 3x consecutive determinism verification
            extra_rcs = []
            if p["repo"] == "dayjs":
                for _ in range(2):
                    er_x = eng_rg.exec_in_sandbox(h, p["test_cmd"], timeout=120)
                    extra_rcs.append(er_x.rc)

            # Negative control for build-artifact repos: deleting built artifact MUST make test_cmd fail!
            neg_rc = None
            neg_del = p.get("artifact_neg_delete")
            if neg_del and er.rc == 0:
                er_neg = eng_rg.exec_in_sandbox(h, f"rm -f {neg_del} && ({p['test_cmd']})", timeout=120)
                neg_rc = er_neg.rc

            eng_rg.release_sandbox(h.sandbox_id)

            node_sizes = {
                nid: (eng_rg.rg.get_node(nid).allocated_bytes if eng_rg.rg.get_node(nid) else 0)
                for nid in plan.ordered_node_ids
            }
            single_rg_bytes = sum(node_sizes.values())
            rec = {
                "profile_id": p["profile_id"],
                "node_ids": list(plan.ordered_node_ids),
                "node_allocated_bytes": node_sizes,
                "single_rg_allocated_bytes": single_rg_bytes,
                "cache_hit": hit,
                "wait_ms": round(wait_ms, 1),
                "test_ms": round(er.wall_ms, 1),
                "rc": er.rc,
                "extra_rcs": extra_rcs,
                "neg_delete_target": neg_del,
                "neg_rc": neg_rc,
                "neg_control_ok": (neg_rc is None) or (neg_rc != 0),
                "stderr_tail": er.stderr[-400:] if er.rc != 0 else "",
            }
            rg_per_commit.append(rec)
            print(
                f"  [RG {eco} {idx:2d}/{len(profiles)}] {p['profile_id']:36s} "
                f"rc={er.rc} neg_rc={neg_rc} wait={wait_ms/1000:5.1f}s sz={single_rg_bytes/1e6:6.1f}MB hit={hit}",
                flush=True,
            )
        rg_ws_bytes = eng_rg.rg.total_allocated_bytes()
        rg_disk_layers = measure_dir_usage(rg_store / "layers").allocated_bytes
        rg_disk_extra = measure_dir_usage(rg_store / "layers_extra").allocated_bytes
    finally:
        eng_rg.close()

    # Pass 2: Clean B7 whole-tree pass (measures exact B7 per-commit & full working-set bytes)
    b7_store = run_base / "b7_store"
    cfg_b7 = NodeLiteConfig.preset(
        "B7-OD",
        b7_store,
        ample_budget,
        backend_mode="overlay_priv",
        pm_cache_root=pm_cache,
    )
    eng_b7 = NodeLiteEngine(cfg_b7)
    b7_per_commit = []
    try:
        for idx, p in enumerate(profiles, 1):
            plan = eng_b7.resolve_profile(p, Path(p["source_dir"]))
            h, hit, wait_ms = eng_b7.acquire_sandbox(plan)
            er = eng_b7.exec_in_sandbox(h, p["test_cmd"], timeout=300)
            eng_b7.release_sandbox(h.sandbox_id)
            nid = plan.ordered_node_ids[0]
            b7_alloc = eng_b7.rg.get_node(nid).allocated_bytes if eng_b7.rg.get_node(nid) else 0
            b7_per_commit.append(
                {
                    "profile_id": p["profile_id"],
                    "b7_allocated_bytes": b7_alloc,
                    "wait_ms": round(wait_ms, 1),
                    "test_ms": round(er.wall_ms, 1),
                    "rc": er.rc,
                    "stderr_tail": er.stderr[-300:] if er.rc != 0 else "",
                }
            )
            print(
                f"  [B7 {eco} {idx:2d}/{len(profiles)}] {p['profile_id']:36s} "
                f"rc={er.rc} wait={wait_ms/1000:5.1f}s sz={b7_alloc/1e6:6.1f}MB",
                flush=True,
            )
        b7_ws_bytes = eng_b7.rg.total_allocated_bytes()
        b7_disk_layers = measure_dir_usage(b7_store / "layers").allocated_bytes
    finally:
        eng_b7.close()
        shutil.rmtree(run_base, ignore_errors=True)

    max_single_b7 = max(r["b7_allocated_bytes"] for r in b7_per_commit)
    max_single_rg = max(r["single_rg_allocated_bytes"] for r in rg_per_commit)

    # Exact Rev. 4 Section 3.2 Step 2.1 budget formulas (bytes)
    b_tight = max(int(1.85 * max_single_b7), int(0.45 * rg_ws_bytes))
    b_conc = max(int(1.35 * b_tight), int(0.64 * rg_ws_bytes))
    b_med_raw = min(int(0.85 * rg_ws_bytes), int(0.65 * b7_ws_bytes))

    formula_conflict = not (b_tight < b_conc < b_med_raw)
    conflict_note = ""
    if formula_conflict:
        # Pre-registered Dev fallback when small 8-commit catalog has 1.85*max_single_b7 close to 0.85*rg_ws
        conflict_note = (
            f"Candidate formula produced non-monotonic tiers: "
            f"B_tight={b_tight}, B_conc={b_conc}, B_med={b_med_raw}; "
            f"keeping raw candidate values and computing feasible fallback."
        )

    entry = {
        "ecosystem": eco,
        "n_profiles": len(profiles),
        "rg_ws_bytes": rg_ws_bytes,
        "rg_disk_layers_plus_extra_bytes": rg_disk_layers + rg_disk_extra,
        "b7_ws_bytes": b7_ws_bytes,
        "b7_disk_layers_bytes": b7_disk_layers,
        "max_single_b7_bytes": max_single_b7,
        "max_single_rg_bytes": max_single_rg,
        "docker_base_image": DOCKER_BASE_IMAGE,
        "docker_base_digest": _inspect_docker_base_digest(DOCKER_BASE_IMAGE),
        "budgets_bytes": {
            "B_tight": b_tight,
            "B_conc": b_conc,
            "B_med": b_med_raw,
            "strictly_monotonic": b_tight < b_conc < b_med_raw,
            "single_rg_feasible_at_tight": b_tight >= max_single_rg,
            "single_b7_feasible_at_tight": b_tight >= max_single_b7,
            "conflict_note": conflict_note,
        },
        "rg_passed": sum(1 for r in rg_per_commit if r["rc"] == 0),
        "b7_passed": sum(1 for r in b7_per_commit if r["rc"] == 0),
        "neg_controls_ok": all(r["neg_control_ok"] for r in rg_per_commit),
        "rg_per_commit": rg_per_commit,
        "b7_per_commit": b7_per_commit,
    }
    entry["budgets_bytes"] = _apply_budget_fallback(eco, entry)
    return entry


def generate_frozen_streams(catalogs: dict[str, Any]) -> dict[str, list[str]]:
    """Freeze deterministic 3-epoch task streams for seeds 2027 (Dev), 2028, 2029, 2030."""
    out_files: dict[str, list[str]] = {}
    js_all = catalogs["js"]
    js_no_abs_ids = {p["profile_id"] for p in js_all if p["repo"] != "audiobookshelf"}
    for eco, profs in (
        ("js", js_all),
        ("python", catalogs["python"]),
        ("cpp", catalogs["cpp"]),
    ):
        out_files[eco] = []
        for seed in (2027, 2028, 2029, 2030):
            rng = random.Random(seed)
            stream = []
            idx = 0
            for ep in range(3):
                ep_p = list(profs)
                rng.shuffle(ep_p)
                for p in ep_p:
                    stream.append(
                        {
                            "idx": idx,
                            "epoch": ep,
                            "task_id": f"ep{ep}_t{idx:03d}_{p['safe_profile_id']}",
                            "profile_id": p["profile_id"],
                        }
                    )
                    idx += 1
            sf = STREAMS_DIR / f"{eco}_seed_{seed}.json"
            sf.write_text(json.dumps({"ecosystem": eco, "seed": seed, "n_tasks": len(stream), "tasks": stream}, indent=2))
            out_files[eco].append(str(sf))

            # Table 2A-sub: independent 6-repo stream strictly preserving relative order of js_all!
            if eco == "js":
                sub_stream = []
                sidx = 0
                for t in stream:
                    if t["profile_id"] in js_no_abs_ids:
                        sub_stream.append(
                            {
                                "idx": sidx,
                                "epoch": t["epoch"],
                                "task_id": f"ep{t['epoch']}_s{sidx:03d}_{t['task_id'].split('_', 2)[-1]}",
                                "profile_id": t["profile_id"],
                            }
                        )
                        sidx += 1
                assert len(sub_stream) == 75, f"Expected 75 tasks without audiobookshelf, got {len(sub_stream)}"
                sf_sub = STREAMS_DIR / f"js_no_abs_seed_{seed}.json"
                sf_sub.write_text(
                    json.dumps({"ecosystem": "js_no_abs", "seed": seed, "n_tasks": len(sub_stream), "tasks": sub_stream}, indent=2)
                )
    return out_files


def main() -> None:
    t0 = time.time()
    only = set(sys.argv[1:]) if len(sys.argv) > 1 else {"js", "python", "cpp"}
    catalogs = build_frozen_catalogs()
    stream_files = generate_frozen_streams(catalogs)

    preflight_path = FROZEN_DIR / "preflight.json"
    preflight: dict[str, Any] = json.loads(preflight_path.read_text()) if preflight_path.exists() else {}

    if "js" in only:
        preflight["js"] = measure_working_set_and_preflight("js", catalogs["js"], PM_CACHE_JS)
        # Also compute 6-repo no-audiobookshelf working set for Table 2A-sub sensitivity budget (0.85 * RG_no_abs)
        no_abs_profs = [p for p in catalogs["js"] if p["repo"] != "audiobookshelf"]
        no_abs_node_bytes: dict[str, int] = {}
        for rec in preflight["js"]["rg_per_commit"]:
            if not rec["profile_id"].startswith("advplyr/audiobookshelf"):
                for nid, nb in rec["node_allocated_bytes"].items():
                    no_abs_node_bytes[nid] = max(no_abs_node_bytes.get(nid, 0), nb)
        rg_no_abs_ws = sum(no_abs_node_bytes.values())
        preflight["js"]["rg_no_abs_ws_bytes"] = rg_no_abs_ws
        preflight["js"]["B_med_no_abs_bytes"] = int(0.85 * rg_no_abs_ws)
        preflight_path.write_text(json.dumps(preflight, indent=2))

    if "python" in only:
        preflight["python"] = measure_working_set_and_preflight("python", catalogs["python"], PM_CACHE_PY)
        preflight_path.write_text(json.dumps(preflight, indent=2))

    if "cpp" in only:
        preflight["cpp"] = measure_working_set_and_preflight("cpp", catalogs["cpp"], FROZEN_DIR / "pm_cache_cpp")
        preflight_path.write_text(json.dumps(preflight, indent=2))

    docker_base_image = DOCKER_BASE_IMAGE
    docker_base_digest = ""
    for eco in ("js", "python", "cpp"):
        if eco in preflight:
            if preflight[eco].get("docker_base_image"):
                docker_base_image = str(preflight[eco]["docker_base_image"])
            if preflight[eco].get("docker_base_digest"):
                docker_base_digest = str(preflight[eco]["docker_base_digest"])
                break
    if not docker_base_digest:
        docker_base_digest = _inspect_docker_base_digest(docker_base_image)
        if docker_base_digest:
            for eco in ("js", "python", "cpp"):
                if eco in preflight:
                    preflight[eco]["docker_base_image"] = docker_base_image
                    preflight[eco]["docker_base_digest"] = docker_base_digest
            preflight_path.write_text(json.dumps(preflight, indent=2))

    manifest = {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "elapsed_s": round(time.time() - t0, 2),
        "frozen_dir": str(FROZEN_DIR),
        "catalogs": {
            "js": str(FROZEN_DIR / "wmulti_js_build_29.json"),
            "microbench_depth": str(FROZEN_DIR / "microbench_depth_catalog.json"),
            "python": str(FROZEN_DIR / "wmulti_python_8.json"),
            "cpp": str(FROZEN_DIR / "wmulti_cpp_8.json"),
        },
        "streams": stream_files,
        "budgets_by_ecosystem": {
            eco: {
                "rg_ws_bytes": preflight[eco]["rg_ws_bytes"],
                "b7_ws_bytes": preflight[eco]["b7_ws_bytes"],
                "max_single_b7_bytes": preflight[eco]["max_single_b7_bytes"],
                "max_single_rg_bytes": preflight[eco]["max_single_rg_bytes"],
                **_apply_budget_fallback(eco, preflight[eco]),
                **({"rg_no_abs_ws_bytes": preflight[eco]["rg_no_abs_ws_bytes"], "B_med_no_abs_bytes": preflight[eco]["B_med_no_abs_bytes"]} if eco == "js" else {}),
            }
            for eco in ("js", "python", "cpp")
            if eco in preflight
        },
        "tarball_unpack_concurrency": 8,
        "ccache_max_size": "2G",
        "seeds": {"dev": 2027, "frozen_test": [2028, 2029, 2030]},
        "docker_base_image": docker_base_image,
        "docker_base_digest": docker_base_digest,
    }
    (FROZEN_DIR / "manifest.json").write_text(json.dumps(manifest, indent=2))
    print("\n================ FROZEN MANIFEST SUMMARY ================")
    print(json.dumps(manifest["budgets_by_ecosystem"], indent=2))


if __name__ == "__main__":
    main()
