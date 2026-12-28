#!/usr/bin/env python3
"""Step 4: Real Python SWE-bench Verified Multi-Commit Verification on 119.8.164.136.

Tests 3 real SWE-bench_Verified Python repos (4 commits each = 12 real historical commits):
  1. astropy/astropy (C/Cython native extensions -> .venv DEP_ROOT + compiled .so BUILD_ARTIFACT!)
  2. django/django (pure Python, #1 repo in SWE-bench_Verified, 231/500 tasks)
  3. pytest-dev/pytest (pure Python src/ layout)

Compares B7 whole-tree vs NodeLite V3 RG (.venv OverlayFS + native-ext BUILD_ARTIFACT reuse),
measuring clean build time, RG reuse time, physical allocated_bytes, and 100% real pytest/unittest equivalence.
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
OUT_JSON = Path("/data/nodelite/results/v3_polyglot_verify_python.json")

PY_REPOS = [
    {
        "owner": "astropy",
        "repo": "astropy",
        "source_dataset": "SWE-bench_Verified",
        "python_version": "3.10",
        "commits": [
            "a3f4ae6cd24d5ecdf49f213d77b3513dd509a06c",  # nat=b61bbc
            "c0a24c1dc957a3b565294213f435fefb2ec99714",  # nat=b61bbc (EXACT native-ext hit!)
            "80c3854a5f4f4a6ab86c03d9db7854767fcd83c1",  # nat=f5215d (native-ext changed -> rebuilds .so only!)
            "b16c7d12ccbc7b2d20364b89fb44285bcbfede54",  # nat=f5215d (EXACT native-ext hit!)
        ],
        "extra_pip_packages": [
            "numpy==1.25.2",
            "pyerfa==2.0.0.3",
            "PyYAML==6.0.1",
            "packaging==23.2",
            "cython==0.29.36",
            "setuptools==68.2.2",
            "extension-helpers==1.0.0",
            "setuptools-scm==7.1.0",
            "pytest==7.4.3",
            "pytest-astropy==0.10.0",
            "hypothesis==6.88.1",
        ],
        "install_commands": [
            "uv pip install --python .venv/bin/python numpy==1.25.2 pyerfa==2.0.0.3 PyYAML==6.0.1 packaging==23.2 cython==0.29.36 setuptools==68.2.2 extension-helpers==1.0.0 setuptools-scm==7.1.0 pytest==7.4.3 pytest-astropy==0.10.0 hypothesis==6.88.1"
        ],
        "build_commands": [
            "SETUPTOOLS_SCM_PRETEND_VERSION=5.3.dev0 .venv/bin/python setup.py build_ext --inplace && SETUPTOOLS_SCM_PRETEND_VERSION=5.3.dev0 .venv/bin/python setup.py egg_info"
        ],
        "test_cmd": ".venv/bin/python -m pytest astropy/table/tests/test_bst.py astropy/io/ascii/tests/test_c_reader.py -q --no-header -o addopts='' -W ignore",
        "test_runner": "pytest",
    },
    {
        "owner": "django",
        "repo": "django",
        "source_dataset": "SWE-bench_Verified",
        "python_version": "3.10",
        "commits": [
            "e3a4cee081cf60650b8824f0646383b79cb110e7",  # dep=55a5b5
            "bd366ca2aeffa869b7dbc0b0aa01caea75e6dc31",  # dep=55a5b5 (EXACT .venv hit!)
            "02c356f2f3945b8075735d485c3cf48cad991011",  # dep=599c17
            "98f6ada0e2058d67d91fb6c16482411ec2ca0967",  # dep=599c17 (EXACT .venv hit!)
        ],
        "extra_pip_packages": [
            "asgiref==3.7.2",
            "sqlparse==0.4.4",
            "pytz==2023.3.post1",
            "jinja2==3.1.2",
            "Pillow==10.1.0",
            "PyYAML==6.0.1",
            "tblib==2.0.0",
        ],
        "install_commands": [
            "uv pip install --python .venv/bin/python asgiref==3.7.2 sqlparse==0.4.4 pytz==2023.3.post1 jinja2==3.1.2 Pillow==10.1.0 PyYAML==6.0.1 tblib==2.0.0"
        ],
        "build_commands": [],
        "test_cmd": ".venv/bin/python tests/runtests.py utils_tests.test_dateformat --parallel=1 -v 1",
        "test_runner": "django-unittest",
    },
    {
        "owner": "pytest-dev",
        "repo": "pytest",
        "source_dataset": "SWE-bench_Verified",
        "python_version": "3.10",
        "commits": [
            "aa55975c7d3f6c9f6d7f68accc41bb7cadf0eb9a",
            "da9a2b584eb7a6c7e924b2621ed0ddaeca0a7bea",
            "3c1534944cbd34e8a41bc9e76818018fadefc9a1",
            "6e7dc8bac831cd8cf7a53b08efa366bd84f0c0fe",
        ],
        "extra_pip_packages": [
            "attrs==23.1.0",
            "iniconfig==2.0.0",
            "packaging==23.2",
            "pluggy==1.3.0",
            "py==1.11.0",
            "tomli==2.0.1",
            "exceptiongroup==1.1.3",
            "setuptools==68.2.2",
            "wheel==0.41.3",
            "setuptools-scm==7.1.0",
            "hypothesis==6.88.1",
            "xmlschema==2.5.0",
        ],
        "install_commands": [
            "uv pip install --python .venv/bin/python attrs==23.1.0 iniconfig==2.0.0 packaging==23.2 pluggy==1.3.0 py==1.11.0 tomli==2.0.1 exceptiongroup==1.1.3 setuptools==68.2.2 wheel==0.41.3 setuptools-scm==7.1.0 hypothesis==6.88.1 xmlschema==2.5.0"
        ],
        "build_commands": [
            "SETUPTOOLS_SCM_PRETEND_VERSION=7.2.0 uv pip install --python .venv/bin/python --no-deps --no-build-isolation -e ."
        ],
        "test_cmd": ".venv/bin/python -m pytest testing/test_mark_expression.py -q",
        "test_runner": "pytest",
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
        "language": "python",
        "python_version": rcfg["python_version"],
        "package_manager": "uv",
        "package_manager_version": "0.14",
        "roots": [
            {
                "dependency_root": ".",
                "package_manager": "uv",
                "target_subpath": ".venv",
                "install_commands": rcfg["install_commands"],
                "build_commands": rcfg["build_commands"],
                "extra_pip_packages": rcfg["extra_pip_packages"],
                "supports_incremental": True,
            }
        ],
        "test_runner": rcfg["test_runner"],
        "test_cmd": rcfg["test_cmd"],
        "source_dir": str(src_dir),
    }


def run_repo_suite(rcfg: dict) -> dict:
    owner, repo = rcfg["owner"], rcfg["repo"]
    fam = f"{owner}/{repo}"
    print(f"\n================ [{fam}] (python {rcfg['python_version']}) ================", flush=True)
    commits = rcfg["commits"]
    src_dirs = {}
    profiles = {}
    for sha in commits:
        sd = checkout_commit(owner, repo, sha)
        src_dirs[sha] = sd
        profiles[sha] = make_profile(rcfg, sha, sd)

    base_tmp = Path(f"/data/nodelite/runs/verify_py_{owner}__{repo}")
    shutil.rmtree(base_tmp, ignore_errors=True)
    base_tmp.mkdir(parents=True, exist_ok=True)
    budget = 20 * 1024 * 1024 * 1024
    # Share uv cache cleanly across B7 & NodeLite (after warm-up) so comparison is 100% fair!
    shared_pm_cache = Path("/data/nodelite/wmulti_polyglot/pm_cache_py")
    shared_pm_cache.mkdir(parents=True, exist_ok=True)

    results_by_commit: dict[str, dict] = {sha: {"commit": sha, "profile_id": f"{fam}@{sha[:8]}"} for sha in commits}

    # --- Mode 1: B7 Whole-Tree (with warm uv cache + fair ccache) ---
    print(f"  [Mode 1] B7 Whole-Tree (uv cache + ccache)...", flush=True)
    cfg_b7 = NodeLiteConfig.preset(
        "B7-OD",
        base_tmp / "store_b7",
        budget,
        backend_mode="overlay_priv",
        pm_cache_root=shared_pm_cache,
        use_ccache=True,
    )
    eng_b7 = NodeLiteEngine(cfg_b7)
    try:
        for sha in commits:
            plan = eng_b7.resolve_profile(profiles[sha], src_dirs[sha])
            try:
                h, _, wait_ms = eng_b7.acquire_sandbox(plan)
                er = eng_b7.exec_in_sandbox(h, rcfg["test_cmd"], timeout=180)
                node = eng_b7.rg.get_node(plan.ordered_node_ids[0])
                alloc = node.allocated_bytes if node else 0
                eng_b7.release_sandbox(h.sandbox_id)
                results_by_commit[sha]["b7_clean"] = {
                    "build_ms": round(wait_ms, 1),
                    "attach_ms": round(h.attach_ms, 1),
                    "test_ms": round(er.wall_ms, 1),
                    "rc": er.rc,
                    "allocated_bytes": alloc,
                    "stderr_tail": (er.stderr + "\n" + er.stdout)[-350:] if er.rc != 0 else "",
                }
                print(
                    f"    b7 {sha[:8]}: build={wait_ms/1000:.2f}s test={er.wall_ms/1000:.2f}s rc={er.rc} size={alloc/1048576:.1f}MB",
                    flush=True,
                )
            except Exception as exc:
                results_by_commit[sha]["b7_clean"] = {"error": str(exc)[:400]}
                print(f"    b7 {sha[:8]}: ERROR {exc}", flush=True)
    finally:
        eng_b7.close()
        shutil.rmtree(base_tmp / "store_b7", ignore_errors=True)

    good_commits = [s for s in commits if results_by_commit[s].get("b7_clean", {}).get("rc") == 0]
    if not good_commits:
        shutil.rmtree(base_tmp, ignore_errors=True)
        return {"repo": fam, "language": "python", "verified_commits": 0, "commits": list(results_by_commit.values())}

    # --- Mode 2: NodeLite V3 RG (.venv DEP_ROOT + Native-Ext BUILD_ARTIFACT) ---
    print(f"  [Mode 2] NodeLite V3 RG (.venv + BUILD_ARTIFACT)...", flush=True)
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
        pm_cache_root=shared_pm_cache,
        use_ccache=True,
    )
    eng_rg = NodeLiteEngine(cfg_rg)
    try:
        for sha in good_commits:
            plan = eng_rg.resolve_profile(profiles[sha], src_dirs[sha])
            builds_before = eng_rg.p2.metrics["total_builds"]
            inc_before = eng_rg.p2.metrics["incremental_builds"]
            h, hit, wait_ms = eng_rg.acquire_sandbox(plan)
            er = eng_rg.exec_in_sandbox(h, rcfg["test_cmd"], timeout=180)
            node_sizes = {
                nid: round((eng_rg.rg.get_node(nid).allocated_bytes if eng_rg.rg.get_node(nid) else 0) / 1048576.0, 2)
                for nid in plan.ordered_node_ids
            }
            eng_rg.release_sandbox(h.sandbox_id)
            builds_delta = eng_rg.p2.metrics["total_builds"] - builds_before
            inc_delta = eng_rg.p2.metrics["incremental_builds"] - inc_before
            eq = (er.rc == 0)
            results_by_commit[sha]["nodelite_rg"] = {
                "node_ids": list(plan.ordered_node_ids),
                "node_sizes_mb": node_sizes,
                "full_cache_hit": hit,
                "nodes_built": builds_delta,
                "inc_nodes_built": inc_delta,
                "build_ms": round(wait_ms, 1),
                "attach_ms": round(h.attach_ms, 1),
                "test_ms": round(er.wall_ms, 1),
                "rc": er.rc,
                "equivalent": eq,
                "stderr_tail": (er.stderr + "\n" + er.stdout)[-350:] if er.rc != 0 else "",
            }
            print(
                f"    rg {sha[:8]}: build={wait_ms/1000:.2f}s attach={h.attach_ms:.1f}ms test={er.wall_ms/1000:.2f}s rc={er.rc} eq={eq} built={builds_delta}(inc={inc_delta}) hit={hit} sizes={node_sizes}",
                flush=True,
            )

        b7_total_bytes = sum(results_by_commit[s]["b7_clean"]["allocated_bytes"] for s in good_commits)
        rg_total_bytes = eng_rg.rg.total_allocated_bytes()
        b7_total_ms = sum(results_by_commit[s]["b7_clean"]["build_ms"] for s in good_commits)
        rg_total_ms = sum(results_by_commit[s]["nodelite_rg"]["build_ms"] for s in good_commits)
    finally:
        eng_rg.close()
        shutil.rmtree(base_tmp / "store_rg", ignore_errors=True)
        shutil.rmtree(base_tmp, ignore_errors=True)

    summary = {
        "repo": fam,
        "language": "python",
        "source_dataset": rcfg["source_dataset"],
        "verified_commits": len(good_commits),
        "all_equivalent": all(results_by_commit[s]["nodelite_rg"]["equivalent"] for s in good_commits),
        "b7_total_build_s": round(b7_total_ms / 1000.0, 2),
        "nodelite_rg_total_build_s": round(rg_total_ms / 1000.0, 2),
        "speedup_rg_vs_b7": round(b7_total_ms / max(1.0, rg_total_ms), 2),
        "b7_total_allocated_mb": round(b7_total_bytes / 1048576.0, 2),
        "rg_total_allocated_mb": round(rg_total_bytes / 1048576.0, 2),
        "storage_ratio_rg_vs_b7": round(rg_total_bytes / max(1, b7_total_bytes), 3),
        "commits": [results_by_commit[s] for s in commits],
        "verified_profiles": [
            {
                **profiles[s],
                "clean_build_ms": results_by_commit[s]["b7_clean"]["build_ms"],
                "rg_build_ms": results_by_commit[s]["nodelite_rg"]["build_ms"],
                "test_ms": results_by_commit[s]["nodelite_rg"]["test_ms"],
                "b7_allocated_bytes": results_by_commit[s]["b7_clean"]["allocated_bytes"],
                "rg_node_ids": results_by_commit[s]["nodelite_rg"]["node_ids"],
                "rg_node_sizes_mb": results_by_commit[s]["nodelite_rg"]["node_sizes_mb"],
            }
            for s in good_commits
        ],
    }
    print(
        f"  ==> [{fam}] SUMMARY: verified={summary['verified_commits']}/4 eq={summary['all_equivalent']} | "
        f"B7={summary['b7_total_build_s']}s -> RG={summary['nodelite_rg_total_build_s']}s ({summary['speedup_rg_vs_b7']}x) | "
        f"disk: {summary['b7_total_allocated_mb']}MB -> {summary['rg_total_allocated_mb']}MB ({summary['storage_ratio_rg_vs_b7']*100:.1f}%)",
        flush=True,
    )
    return summary


def main() -> None:
    t0 = time.monotonic()
    SRC_ROOT.mkdir(parents=True, exist_ok=True)
    OUT_JSON.parent.mkdir(parents=True, exist_ok=True)
    repo_results = []
    for rcfg in PY_REPOS:
        repo_results.append(run_repo_suite(rcfg))

    payload = {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "elapsed_s": round(time.monotonic() - t0, 2),
        "repos": repo_results,
    }
    OUT_JSON.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    print(f"\n[DONE] Saved Python verification to {OUT_JSON} in {payload['elapsed_s']}s", flush=True)


if __name__ == "__main__":
    main()
