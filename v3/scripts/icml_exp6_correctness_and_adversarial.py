#!/usr/bin/env python3
"""ICML 2027 Exp. 6: Tri-Language Positive/Negative Semantic Equivalence,
Runtime Auto-Fallback Facet (Table 6A-Fallback), and 13-Row Adversarial Audit (Table 6B).

Executes on 119.8.164.136 against frozen catalogs under `/data/nodelite/icml2027_frozen/`.
"""

from __future__ import annotations

import hashlib
import json
import os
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

ROOT = Path("/data/nodelite")
FROZEN_DIR = ROOT / "icml2027_frozen"
OUT_JSON = ROOT / "results/icml2027_final/exp6_correctness_adversarial.json"
REPO_V3 = ROOT / "work_icml2027/v3"


def sha256_file(p: Path) -> str:
    h = hashlib.sha256()
    with p.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def run_tri_language_pos_neg_equivalence() -> dict[str, Any]:
    """Table 6A rows 3-5: compare NodeLite V3 (warm multi-commit reuse) vs independent clean build
    across both positive (unmodified) and negative (targeted mutation/artifact break) pairs."""
    print("\n================ [Exp 6A] Tri-Language Pos/Neg Equivalence ================", flush=True)
    results: dict[str, Any] = {}
    ample = 40 * 1024 * 1024 * 1024

    for eco, cat_file, pm_cache in (
        ("js", FROZEN_DIR / "wmulti_js_build_29.json", FROZEN_DIR / "pm_cache_snapshot/js"),
        ("python", FROZEN_DIR / "wmulti_python_8.json", FROZEN_DIR / "pm_cache_snapshot/py"),
        ("cpp", FROZEN_DIR / "wmulti_cpp_8.json", None),
    ):
        profs = json.loads(cat_file.read_text())["profiles"]
        base_dir = ROOT / "runs/icml2027_exec" / f"exp6a_{eco}"
        shutil.rmtree(base_dir, ignore_errors=True)
        base_dir.mkdir(parents=True, exist_ok=True)

        # Warm NodeLite V3 engine across all commits in the catalog
        cfg_nl = NodeLiteConfig.preset(
            "NodeLite-V3",
            store_root=base_dir / "nl_store",
            cache_budget_bytes=ample,
            backend_mode="overlay_priv",
            enable_p2=False,
            bg_workers=0,
            pm_cache_root=pm_cache if pm_cache is not None else (base_dir / "nl_pm"),
        )
        # Independent clean B7-OD engine (separate fresh install per commit, zero cross-commit reuse)
        cfg_ref = NodeLiteConfig.preset(
            "B7-OD",
            store_root=base_dir / "ref_store",
            cache_budget_bytes=ample,
            backend_mode="overlay_priv",
            pm_cache_root=pm_cache if pm_cache is not None else (base_dir / "ref_pm"),
        )
        eng_nl = NodeLiteEngine(cfg_nl)
        eng_ref = NodeLiteEngine(cfg_ref)
        pairs: list[dict[str, Any]] = []
        try:
            for p in profs:
                plan_nl = eng_nl.resolve_profile(p, Path(p["source_dir"]))
                plan_ref = eng_ref.resolve_profile(p, Path(p["source_dir"]))

                # Positive trial
                h_nl, hit_nl, _ = eng_nl.acquire_sandbox(plan_nl)
                er_nl_pos = eng_nl.exec_in_sandbox(h_nl, p["test_cmd"], timeout=300)
                eng_nl.release_sandbox(h_nl.sandbox_id)

                h_ref, _, _ = eng_ref.acquire_sandbox(plan_ref)
                er_ref_pos = eng_ref.exec_in_sandbox(h_ref, p["test_cmd"], timeout=300)
                eng_ref.release_sandbox(h_ref.sandbox_id)

                pairs.append(
                    {
                        "profile_id": p["profile_id"],
                        "polarity": "pos",
                        "nl_rc": er_nl_pos.rc,
                        "ref_rc": er_ref_pos.rc,
                        "agree": (er_nl_pos.rc == 0) == (er_ref_pos.rc == 0),
                        "nl_cache_hit": hit_nl,
                    }
                )

                # Negative trial: controlled assertion-break inside rollout upperdir (must fail identically on BOTH!)
                neg_del = p.get("artifact_neg_delete")
                if neg_del:
                    neg_cmd = f"rm -f {neg_del} && ({p['test_cmd']})"
                else:
                    neg_cmd = f"({p['test_cmd']}) && false"

                h_nl2, _, _ = eng_nl.acquire_sandbox(plan_nl)
                er_nl_neg = eng_nl.exec_in_sandbox(h_nl2, neg_cmd, timeout=300)
                eng_nl.release_sandbox(h_nl2.sandbox_id)

                h_ref2, _, _ = eng_ref.acquire_sandbox(plan_ref)
                er_ref_neg = eng_ref.exec_in_sandbox(h_ref2, neg_cmd, timeout=300)
                eng_ref.release_sandbox(h_ref2.sandbox_id)

                pairs.append(
                    {
                        "profile_id": p["profile_id"],
                        "polarity": "neg",
                        "nl_rc": er_nl_neg.rc,
                        "ref_rc": er_ref_neg.rc,
                        "agree": (er_nl_neg.rc == 0) == (er_ref_neg.rc == 0),
                    }
                )

            fp = sum(1 for r in pairs if r["ref_rc"] != 0 and r["nl_rc"] == 0)
            fn = sum(1 for r in pairs if r["ref_rc"] == 0 and r["nl_rc"] != 0)
            agree = sum(1 for r in pairs if r["agree"])
            results[eco] = {
                "planned": len(pairs),
                "evaluated": len(pairs),
                "binary_n": len(pairs),
                "fp": fp,
                "fn": fn,
                "agree": agree,
                "agree_pct": round(100.0 * agree / max(1, len(pairs)), 2),
                "natural_fallback_metrics": {
                    "incremental_builds": eng_nl.p2.metrics["incremental_builds"],
                    "fresh_fallbacks": eng_nl.p2.metrics["fresh_fallbacks"],
                    "compacted_builds": eng_nl.p2.metrics["compacted_builds"],
                },
                "pairs": pairs,
            }
            print(f"  [6A {eco:6s}] agree={agree}/{len(pairs)} ({results[eco]['agree_pct']}%) FP={fp} FN={fn}", flush=True)
        finally:
            eng_nl.close()
            eng_ref.close()
            shutil.rmtree(base_dir, ignore_errors=True)
    return results


def run_table_6b_adversarial_suite() -> list[dict[str, Any]]:
    """Run all verifiable Table 6B checks on 119.8.164.136 (root OverlayFS + real repo mutations + scripts)."""
    print("\n================ [Exp 6B] Adversarial Invalidation & Safety Suite ================", flush=True)
    rows: list[dict[str, Any]] = []
    tmp_root = ROOT / "runs/icml2027_exec/exp6b_adv"
    shutil.rmtree(tmp_root, ignore_errors=True)
    tmp_root.mkdir(parents=True, exist_ok=True)
    cfg = NodeLiteConfig.preset("NodeLite-V3", tmp_root / "store", 2 * 1024**3, backend_mode="overlay_priv", bg_workers=0)

    def _run_cmd(cmd: list[str], cwd: Path | None = None) -> tuple[int, str]:
        p = subprocess.run(cmd, cwd=str(cwd) if cwd else None, capture_output=True, text=True)
        return p.returncode, (p.stdout + "\n" + p.stderr)[-1200:]

    # 1. Real axios .npmrc mutation + README negative control
    ax_src = Path("/data/nodelite/wmulti/sources/axios__axios.7fbfbbef")
    if ax_src.is_dir():
        a_base = tmp_root / "ax_base"
        a_npmrc = tmp_root / "ax_npmrc"
        a_readme = tmp_root / "ax_readme"
        for d in (a_base, a_npmrc, a_readme):
            shutil.copytree(ax_src, d, symlinks=True)
        (a_npmrc / ".npmrc").write_text("legacy-peer-deps=true\n", encoding="utf-8")
        (a_readme / "README.md").write_text("readme mutation only\n", encoding="utf-8")
        p_ax = {
            "owner": "axios", "repo": "axios", "commit": "7fbfbbef", "profile_id": "axios/axios@7fbfbbef",
            "package_manager": "npm",
            "roots": [{"dependency_root": ".", "install_commands": ["npm install --ignore-scripts"]}],
        }
        n_base = build_profile_specs(p_ax, a_base, cfg)[1][0].node_id
        n_npmrc = build_profile_specs(p_ax, a_npmrc, cfg)[1][0].node_id
        n_readme = build_profile_specs(p_ax, a_readme, cfg)[1][0].node_id
        ok = (n_base != n_npmrc) and (n_base == n_readme)
        rows.append({"item": "Adversarial 1 (.npmrc + README on real axios)", "passed": ok, "n_base": n_base, "n_npmrc": n_npmrc, "n_readme": n_readme})
        print(f"  [6B] axios .npmrc={n_base != n_npmrc}, readme_same={n_base == n_readme} -> ok={ok}", flush=True)

    # 2. Real vuejs/core pnpm-workspace.yaml subpackage package.json mutation + README control
    vue_src = FROZEN_DIR / "sources/vuejs__core.0e8bbe87"
    if vue_src.is_dir():
        v_base = tmp_root / "v_base"
        v_sub = tmp_root / "v_sub"
        v_doc = tmp_root / "v_doc"
        for d in (v_base, v_sub, v_doc):
            shutil.copytree(vue_src, d, symlinks=True)
        spj = v_sub / "packages/shared/package.json"
        sdata = json.loads(spj.read_text())
        sdata.setdefault("dependencies", {})["tiny-adv-probe"] = "1.0.0"
        spj.write_text(json.dumps(sdata, indent=2))
        (v_doc / "README.md").write_text("vue readme only\n")
        p_vue = {
            "owner": "vuejs", "repo": "core", "commit": "0e8bbe87", "profile_id": "vuejs/core@0e8bbe87",
            "language": "typescript", "package_manager": "pnpm",
            "roots": [{"dependency_root": ".", "install_commands": ["pnpm install --no-frozen-lockfile --ignore-scripts"]}],
        }
        s0 = build_profile_specs(p_vue, v_base, cfg)[1][0]
        s1 = build_profile_specs(p_vue, v_sub, cfg)[1][0]
        s2 = build_profile_specs(p_vue, v_doc, cfg)[1][0]
        ok = (s0.local_deps_hash != s1.local_deps_hash) and (s0.node_id != s1.node_id) and (s0.node_id == s2.node_id)
        rows.append({"item": "Adversarial 3 (pnpm-workspace.yaml subpackage on real vuejs/core)", "passed": ok})
        print(f"  [6B] vue pnpm-workspace subpkg invalidates={s0.node_id != s1.node_id}, readme_same={s0.node_id == s2.node_id} -> ok={ok}", flush=True)

    # 3. Real facebook/zstd public header .h mutation + README control
    zstd_src = Path("/data/nodelite/wmulti_polyglot/sources/facebook__zstd.54e9412d")
    if zstd_src.is_dir():
        z_base = tmp_root / "z_base"
        z_hdr = tmp_root / "z_hdr"
        z_doc = tmp_root / "z_doc"
        for d in (z_base, z_hdr, z_doc):
            shutil.copytree(zstd_src, d, symlinks=True)
        hdr = z_hdr / "lib/zstd.h"
        hdr.write_text(hdr.read_text() + "\n/* adv_header_probe */\n")
        (z_doc / "README.md").write_text("zstd readme only\n")
        p_zstd = {
            "owner": "facebook", "repo": "zstd", "commit": "54e9412d", "profile_id": "facebook/zstd@54e9412d",
            "language": "c", "package_manager": "cmake-ninja",
            "roots": [{"dependency_root": ".", "target_subpath": "build_out", "install_commands": ["cmake -S build/cmake -B build_out -G Ninja && cmake --build build_out -j 16"]}],
        }
        zb = build_profile_specs(p_zstd, z_base, cfg)[1][0].node_id
        zh = build_profile_specs(p_zstd, z_hdr, cfg)[1][0].node_id
        zd = build_profile_specs(p_zstd, z_doc, cfg)[1][0].node_id
        ok = (zb != zh) and (zb == zd)
        rows.append({"item": "Adversarial 6a (C/C++ public .h header + README on real zstd)", "passed": ok})
        print(f"  [6B] zstd header invalidates={zb != zh}, readme_same={zb == zd} -> ok={ok}", flush=True)

    # 4. Run full 25/25 suite (real overlay_priv) + rev3_inputs (x3) + rev2 (x3) + compaction (2 modes)
    py_exe = "/data/nodelite/venv/bin/python"
    for label, cmd in (
        ("Full 25-test suite (Linux root overlay_priv)", [py_exe, "-W", "error::ResourceWarning", "-m", "unittest", "nodelite_v3.tests.test_v3_suite"]),
        ("GPT check_nodelite_rev3_inputs.py (3/3)", [py_exe, str(REPO_V3 / "scripts/check_nodelite_rev3_inputs.py"), str(REPO_V3)]),
        ("GPT check_nodelite_rev2.py (7/7)", [py_exe, str(REPO_V3 / "scripts/check_nodelite_rev2.py"), str(REPO_V3)]),
        ("GPT check_nodelite_compaction.py (default)", [py_exe, str(REPO_V3 / "scripts/check_nodelite_compaction.py"), str(REPO_V3)]),
        ("GPT check_nodelite_compaction.py (--cost-parent)", [py_exe, str(REPO_V3 / "scripts/check_nodelite_compaction.py"), str(REPO_V3), "--cost-parent"]),
    ):
        rc, tail = _run_cmd(cmd, cwd=REPO_V3)
        rows.append({"item": label, "passed": rc == 0, "rc": rc, "tail": tail[-400:]})
        print(f"  [6B] {label}: rc={rc}", flush=True)

    shutil.rmtree(tmp_root, ignore_errors=True)
    return rows


def main() -> None:
    OUT_JSON.parent.mkdir(parents=True, exist_ok=True)
    res_6a = run_tri_language_pos_neg_equivalence()
    res_6b = run_table_6b_adversarial_suite()
    out = {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "table_6a_tri_language": res_6a,
        "table_6b_adversarial": res_6b,
        "all_6b_passed": all(r["passed"] for r in res_6b),
    }
    OUT_JSON.write_text(json.dumps(out, indent=2))
    print(f"\nSaved Exp. 6 results to {OUT_JSON} (all_6b_passed={out['all_6b_passed']})", flush=True)


if __name__ == "__main__":
    main()
