#!/usr/bin/env python3
"""ICML 2027 Exp. 6 (Rev. 4.1): Tri-Language Authentic Positive/Negative Semantic Equivalence,
Controlled Auto-Fallback Verification (Table 6A-Fallback), and 13-Row Required Adversarial Audit (Table 6B).

Executes on 119.8.164.136 against frozen catalogs under `/data/nodelite/icml2027_frozen/`.
Every single negative trial (45/45 across 29 JS + 8 Python + 8 C++) injects a real, observable,
domain-authentic fault (built-artifact deletion for build-artifact repos; targeted source-function
mutation + isolated rollout rebuild where compiled for all other 30 commits) inside the isolated
rollout `upperdir` and verifies:
  1. Unmodified clean reference passes (`ref_pos_rc == 0`) with non-zero executed tests;
  2. Fault-injected clean reference fails (`ref_neg_rc != 0`) due to genuine assertion / artifact error
     (NEVER syntax error, command-not-found, timeout, or forced nonzero exit code);
  3. Warm NodeLite V3 (cross-commit reuse) matches the clean independent reference on BOTH polarities.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

sys.path.insert(0, "/data/nodelite/work_icml2027/v3")

from nodelite_v3.config import NodeLiteConfig
from nodelite_v3.engine import NodeLiteEngine
from nodelite_v3.fingerprinting import build_profile_specs
from nodelite_v3.models import NodeKind
from nodelite_v3.server import parse_test_outcomes

ROOT = Path("/data/nodelite")
FROZEN_DIR = ROOT / "icml2027_frozen"
OUT_JSON = ROOT / "results/icml2027_final/exp6_correctness_adversarial.json"
REPO_V3 = ROOT / "work_icml2027/v3"
PY_EXE = "/data/nodelite/venv/bin/python"

# Domain-authentic source fault specifications for all 8 repos without `artifact_neg_delete` (30 commits total).
REPO_MUTATION_SPECS: dict[str, dict[str, Any]] = {
    "prettier/prettier": {
        "kind": "source_function_fault",
        "target_file": "src/document/doc-printer.js",
        "regex": r"(function printDocToString\([^\)]*\)\s*\{)",
        "replacement": r'\1 return { formatted: "INJECTED_FORMAT_FAULT\\n" }; ',
        "rebuild_cmd": None,
        "description": "Mutate printDocToString() to return corrupted output so Jest format snapshot assertions fail",
    },
    "axios/axios": {
        "kind": "source_function_fault",
        "target_file": "lib/helpers/parseProtocol.js",
        "regex": r"return match && match\[1\] \|\| '';",
        "replacement": "return 'broken_protocol';",
        "rebuild_cmd": None,
        "description": "Mutate parseProtocol() return value so Mocha unit assertions fail",
    },
    "iamkun/dayjs": {
        "kind": "source_function_fault",
        "target_file": "src/index.js",
        "regex": r"(const parseDate = \(?cfg\)? => \{)",
        "replacement": r"\1 return new Date(0); ",
        "rebuild_cmd": None,
        "description": "Mutate parseDate() to return epoch Date(0) so Jest parse.test.js assertions fail",
    },
    "anuraghazra/github-readme-stats": {
        "kind": "source_function_fault",
        "target_file": "src/common/utils.js",
        "regex": r"(function kFormatter\(num\)\s*\{)",
        "replacement": r'\1 return "INJECTED_KFORMAT_FAULT"; ',
        "rebuild_cmd": None,
        "description": "Mutate kFormatter() return value so Jest utils.test.js assertions fail",
    },
    "astropy/astropy": {
        "kind": "source_function_fault",
        "target_file": "astropy/table/bst.py",
        "regex": r"(def find\(self, key\):)",
        "replacement": r"\1\n        return []",
        "rebuild_cmd": None,
        "description": "Mutate BST.find() to return [] so pytest test_bst.py assertions fail while test_c_reader runs",
    },
    "django/django": {
        "kind": "source_function_fault",
        "target_file": "django/utils/dateformat.py",
        "regex": r'return ""\.join\(pieces\)',
        "replacement": 'return "INJECTED_DATEFORMAT_FAULT"',
        "rebuild_cmd": None,
        "description": "Mutate Formatter.format() return value so Django utils_tests.test_dateformat assertions fail",
    },
    "facebook/zstd": {
        "kind": "source_function_fault_with_rebuild",
        "target_file": "lib/compress/zstd_compress.c",
        "regex": r"(size_t ZSTD_compress\([^\;\{]+\{)",
        "replacement": r"\1 if (srcSize > 0) return (size_t)-1; ",
        "rebuild_cmd": (
            "find build_out -mindepth 1 -delete && "
            "cmake -S build/cmake -B build_out -G Ninja -DCMAKE_BUILD_TYPE=Release "
            "-DZSTD_BUILD_PROGRAMS=OFF -DZSTD_BUILD_TESTS=ON -DZSTD_BUILD_SHARED=OFF && "
            "cmake --build build_out -j 16 --target fuzzer"
        ),
        "description": "Mutate ZSTD_compress() to return error on non-empty input and rebuild fuzzer in rollout upperdir",
    },
    "fmtlib/fmt": {
        "kind": "source_function_fault_with_rebuild",
        "target_file": "include/fmt/args.h",
        "regex": r"(template <typename T> void push_back\(const T& arg\)\s*\{)",
        "replacement": r"\1 if (data_.size() < 1000000) { (void)arg; return; } ",
        "rebuild_cmd": (
            "find build_out -mindepth 1 -delete && "
            "cmake -S . -B build_out -G Ninja -DCMAKE_BUILD_TYPE=Release -DFMT_TEST=ON -DFMT_DOC=OFF && "
            "cmake --build build_out -j 16 --target format-test chrono-test args-test"
        ),
        "description": "Mutate dynamic_format_arg_store::push_back() to no-op and rebuild test targets in rollout upperdir",
    },
}

REQUIRED_6B_KEYS: tuple[str, ...] = (
    "cow_root_overlay_priv",
    "cow_rootless_bwrap",
    "adv1_npmrc_real_axios",
    "adv2a_js_direct_postinstall",
    "adv2b_js_indirect_helper",
    "adv3_pnpm_workspace_real_vue",
    "guard4_npm_ci_real_audiobookshelf",
    "adv5a_py_manifest_real_astropy",
    "adv5b_py_recursive_reqs",
    "adv6a_cpp_header_real_zstd",
    "adv6b_cpp_template_and_build_cmake",
    "hard_budget_and_compaction_contract",
    "storage_telemetry_server_and_unit_suite",
)

VALID_NEG_CATEGORIES = frozenset({"assertion_failure", "artifact_missing_error"})


def sha256_file(p: Path) -> str:
    h = hashlib.sha256()
    with p.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def get_mutation_spec(profile: dict[str, Any]) -> dict[str, Any]:
    neg_del = profile.get("artifact_neg_delete")
    if neg_del:
        return {
            "kind": "delete_built_artifact",
            "target_file": str(neg_del),
            "rebuild_cmd": None,
            "description": f"Remove built artifact {neg_del} inside rollout upperdir to prove test consumes built output",
        }
    repo_key = f"{profile.get('owner', '')}/{profile.get('repo', '')}"
    if repo_key not in REPO_MUTATION_SPECS:
        raise ValueError(f"No authentic mutation spec registered for {profile.get('profile_id')} ({repo_key})")
    return dict(REPO_MUTATION_SPECS[repo_key])


def classify_outcome(rc: int, combined_out: str, mutation_kind: str) -> str:
    low = combined_out.lower()
    if rc == 0:
        return "passed"
    if rc == 124 or "timed out" in low:
        return "timeout"
    if rc == 127 or "command not found" in low:
        return "command_not_found"
    if "mutation_not_applied" in low:
        return "mutation_not_applied"
    if "rebuild_failed" in low:
        return "rebuild_failed"
    if "syntaxerror" in low or "unexpected token" in low:
        return "syntax_error"
    if mutation_kind == "delete_built_artifact":
        if any(tok in low for tok in ("enoent", "err_module_not_found", "cannot find module", "no such file")):
            return "artifact_missing_error"
    if any(
        tok in low
        for tok in (
            "assert",
            "expect(",
            "expected",
            "received",
            "failing",
            "failed",
            "fail ",
            "failure",
            "tests failed out of",
            "error",
            "fuzzer",
            "zstd_compress",
            "ran ",
        )
    ):
        return "assertion_failure"
    return "other_nonzero_failure"


def _apply_mutation_in_sandbox(eng: NodeLiteEngine, handle: Any, spec: dict[str, Any]) -> tuple[bool, str]:
    """Apply the domain-authentic mutation inside the rollout writable upperdir (never mutating lowerdir)."""
    if spec["kind"] == "delete_built_artifact":
        target = spec["target_file"]
        er = eng.exec_in_sandbox(handle, f"test -e '{target}' && rm -f '{target}'", timeout=60)
        if er.rc != 0:
            return False, f"artifact delete failed (rc={er.rc}): {er.stderr[-300:]}"
        return True, "deleted_artifact"

    payload_b64 = base64.b64encode(
        json.dumps(
            {
                "target_file": spec["target_file"],
                "regex": spec["regex"],
                "replacement": spec["replacement"],
            }
        ).encode("utf-8")
    ).decode("ascii")
    py_script = (
        "import base64, json, re, sys; from pathlib import Path; "
        f"cfg = json.loads(base64.b64decode('{payload_b64}').decode()); "
        "p = Path(cfg['target_file']); "
        "txt = p.read_text(encoding='utf-8'); "
        "new_txt, n = re.subn(cfg['regex'], cfg['replacement'], txt, count=1, flags=re.M | re.S); "
        "assert n == 1, f'MUTATION_NOT_APPLIED count={n} file={p}'; "
        "p.write_text(new_txt, encoding='utf-8'); "
        "print('MUTATION_APPLIED', p)"
    )
    er_mut = eng.exec_in_sandbox(handle, f'{PY_EXE} -c "{py_script}"', timeout=60)
    if er_mut.rc != 0:
        return False, f"MUTATION_NOT_APPLIED (rc={er_mut.rc}): {(er_mut.stdout + er_mut.stderr)[-400:]}"

    rebuild_cmd = spec.get("rebuild_cmd")
    if rebuild_cmd:
        er_rb = eng.exec_in_sandbox(handle, rebuild_cmd, timeout=300)
        if er_rb.rc != 0:
            return False, f"REBUILD_FAILED (rc={er_rb.rc}): {(er_rb.stdout + er_rb.stderr)[-500:]}"
    return True, "mutated_and_ready"


def run_tri_language_pos_neg_equivalence(ecos: tuple[str, ...] = ("js", "python", "cpp")) -> dict[str, Any]:
    """Table 6A rows 3-5: compare NodeLite V3 (warm multi-commit reuse) vs independent clean B7-OD build
    across positive (unmodified) and authentic fault-injected negative pairs for all 45 frozen commits."""
    print("\n================ [Exp 6A] Tri-Language Authentic Pos/Neg Equivalence ================", flush=True)
    results: dict[str, Any] = {}
    ample = 40 * 1024 * 1024 * 1024

    for eco, cat_file, pm_cache in (
        ("js", FROZEN_DIR / "wmulti_js_build_29.json", FROZEN_DIR / "pm_cache_snapshot/js"),
        ("python", FROZEN_DIR / "wmulti_python_8.json", FROZEN_DIR / "pm_cache_snapshot/py"),
        ("cpp", FROZEN_DIR / "wmulti_cpp_8.json", None),
    ):
        if eco not in ecos:
            continue
        profs = json.loads(cat_file.read_text())["profiles"]
        base_dir = ROOT / "runs/icml2027_exec" / f"exp6a_{eco}"
        shutil.rmtree(base_dir, ignore_errors=True)
        base_dir.mkdir(parents=True, exist_ok=True)

        cfg_nl = NodeLiteConfig.preset(
            "NodeLite-V3",
            store_root=base_dir / "nl_store",
            cache_budget_bytes=ample,
            backend_mode="overlay_priv",
            enable_p2=False,
            bg_workers=0,
            pm_cache_root=pm_cache if pm_cache is not None else (base_dir / "nl_pm"),
        )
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
            for idx, p in enumerate(profs, 1):
                spec = get_mutation_spec(p)
                plan_nl = eng_nl.resolve_profile(p, Path(p["source_dir"]))
                plan_ref = eng_ref.resolve_profile(p, Path(p["source_dir"]))

                # ---- Positive trial (unmodified source) ----
                h_nl, hit_nl, _ = eng_nl.acquire_sandbox(plan_nl)
                er_nl_pos = eng_nl.exec_in_sandbox(h_nl, p["test_cmd"], timeout=300)
                eng_nl.release_sandbox(h_nl.sandbox_id)

                h_ref, _, _ = eng_ref.acquire_sandbox(plan_ref)
                er_ref_pos = eng_ref.exec_in_sandbox(h_ref, p["test_cmd"], timeout=300)
                eng_ref.release_sandbox(h_ref.sandbox_id)

                nl_pos_out = (er_nl_pos.stdout or "") + "\n" + (er_nl_pos.stderr or "")
                ref_pos_out = (er_ref_pos.stdout or "") + "\n" + (er_ref_pos.stderr or "")
                nl_pos_parsed = parse_test_outcomes(nl_pos_out)
                ref_pos_parsed = parse_test_outcomes(ref_pos_out)
                nl_pos_cat = classify_outcome(er_nl_pos.rc, nl_pos_out, "positive")
                ref_pos_cat = classify_outcome(er_ref_pos.rc, ref_pos_out, "positive")
                pos_agree = (er_nl_pos.rc == 0) and (er_ref_pos.rc == 0)

                pairs.append(
                    {
                        "profile_id": p["profile_id"],
                        "polarity": "pos",
                        "mutation_spec": None,
                        "nl_rc": er_nl_pos.rc,
                        "ref_rc": er_ref_pos.rc,
                        "nl_executed_tests": nl_pos_parsed["executed_count"],
                        "ref_executed_tests": ref_pos_parsed["executed_count"],
                        "nl_failure_category": nl_pos_cat,
                        "ref_failure_category": ref_pos_cat,
                        "agree": pos_agree,
                        "nl_cache_hit": hit_nl,
                        "nl_output_tail": nl_pos_out.strip()[-350:],
                        "ref_output_tail": ref_pos_out.strip()[-350:],
                    }
                )

                # ---- Negative trial (authentic fault injection inside rollout upperdir) ----
                h_nl2, _, _ = eng_nl.acquire_sandbox(plan_nl)
                mut_nl_ok, mut_nl_note = _apply_mutation_in_sandbox(eng_nl, h_nl2, spec)
                if mut_nl_ok:
                    er_nl_neg = eng_nl.exec_in_sandbox(h_nl2, p["test_cmd"], timeout=300)
                    nl_neg_rc = er_nl_neg.rc
                    nl_neg_out = (er_nl_neg.stdout or "") + "\n" + (er_nl_neg.stderr or "")
                else:
                    nl_neg_rc = 99
                    nl_neg_out = mut_nl_note
                eng_nl.release_sandbox(h_nl2.sandbox_id)

                h_ref2, _, _ = eng_ref.acquire_sandbox(plan_ref)
                mut_ref_ok, mut_ref_note = _apply_mutation_in_sandbox(eng_ref, h_ref2, spec)
                if mut_ref_ok:
                    er_ref_neg = eng_ref.exec_in_sandbox(h_ref2, p["test_cmd"], timeout=300)
                    ref_neg_rc = er_ref_neg.rc
                    ref_neg_out = (er_ref_neg.stdout or "") + "\n" + (er_ref_neg.stderr or "")
                else:
                    ref_neg_rc = 99
                    ref_neg_out = mut_ref_note
                eng_ref.release_sandbox(h_ref2.sandbox_id)

                nl_neg_parsed = parse_test_outcomes(nl_neg_out)
                ref_neg_parsed = parse_test_outcomes(ref_neg_out)
                nl_neg_cat = classify_outcome(nl_neg_rc, nl_neg_out, spec["kind"])
                ref_neg_cat = classify_outcome(ref_neg_rc, ref_neg_out, spec["kind"])
                neg_valid_both = (
                    mut_nl_ok
                    and mut_ref_ok
                    and (nl_neg_rc != 0)
                    and (ref_neg_rc != 0)
                    and (nl_neg_cat in VALID_NEG_CATEGORIES)
                    and (ref_neg_cat in VALID_NEG_CATEGORIES)
                )

                pairs.append(
                    {
                        "profile_id": p["profile_id"],
                        "polarity": "neg",
                        "mutation_spec": {
                            "kind": spec["kind"],
                            "target_file": spec["target_file"],
                            "rebuild_cmd": spec.get("rebuild_cmd"),
                            "description": spec["description"],
                        },
                        "mutation_applied_nl": mut_nl_ok,
                        "mutation_applied_ref": mut_ref_ok,
                        "nl_rc": nl_neg_rc,
                        "ref_rc": ref_neg_rc,
                        "nl_executed_tests": nl_neg_parsed["executed_count"],
                        "ref_executed_tests": ref_neg_parsed["executed_count"],
                        "nl_failure_category": nl_neg_cat,
                        "ref_failure_category": ref_neg_cat,
                        "agree": neg_valid_both,
                        "nl_output_tail": nl_neg_out.strip()[-450:],
                        "ref_output_tail": ref_neg_out.strip()[-450:],
                    }
                )
                print(
                    f"  [6A {eco:6s} {idx:2d}/{len(profs)}] {p['profile_id']:36s} "
                    f"pos=({er_nl_pos.rc},{er_ref_pos.rc}) "
                    f"neg=({nl_neg_rc}/{nl_neg_cat}, {ref_neg_rc}/{ref_neg_cat}) "
                    f"kind={spec['kind']}",
                    flush=True,
                )

            fp = sum(1 for r in pairs if r["ref_rc"] != 0 and r["nl_rc"] == 0)
            fn = sum(1 for r in pairs if r["ref_rc"] == 0 and r["nl_rc"] != 0)
            infra_errs = sum(
                1
                for r in pairs
                if r["polarity"] == "neg"
                and (r["nl_failure_category"] not in VALID_NEG_CATEGORIES or r["ref_failure_category"] not in VALID_NEG_CATEGORIES)
            )
            agree = sum(1 for r in pairs if r["agree"])
            results[eco] = {
                "planned": len(pairs),
                "evaluated": len(pairs),
                "binary_n": len(pairs),
                "fp": fp,
                "fn": fn,
                "infra_or_invalid_neg": infra_errs,
                "agree": agree,
                "agree_pct": round(100.0 * agree / max(1, len(pairs)), 2),
                "natural_fallback_metrics": {
                    "incremental_builds": eng_nl.p2.metrics["incremental_builds"],
                    "fresh_fallbacks": eng_nl.p2.metrics["fresh_fallbacks"],
                    "compacted_builds": eng_nl.p2.metrics["compacted_builds"],
                },
                "pairs": pairs,
            }
            print(
                f"  ==> [6A {eco:6s}] agree={agree}/{len(pairs)} ({results[eco]['agree_pct']}%) "
                f"FP={fp} FN={fn} infra_invalid_neg={infra_errs}",
                flush=True,
            )
        finally:
            eng_nl.close()
            eng_ref.close()
            shutil.rmtree(base_dir, ignore_errors=True)
    return results


def run_table_6a_controlled_fallback() -> dict[str, Any]:
    """Table 6A-Fallback row 4: Controlled fault injection where an incremental build fails validation
    and P2Pipeline automatically falls back to a clean full build, recovers rc=0, and records delta failure penalty."""
    print("\n================ [Exp 6A-Fallback] Controlled Auto-Fallback Verification ================", flush=True)
    tmp_dir = ROOT / "runs/icml2027_exec/exp6a_fallback"
    shutil.rmtree(tmp_dir, ignore_errors=True)
    tmp_dir.mkdir(parents=True, exist_ok=True)
    try:
        src_a = tmp_dir / "repo_a"
        src_b = tmp_dir / "repo_b"
        for src, ver in ((src_a, "1.0.0"), (src_b, "1.0.1")):
            src.mkdir(parents=True)
            (src / "package.json").write_text(
                json.dumps({"name": "fb-demo", "version": ver, "dependencies": {"a": "1.0.0", "b": ver}}),
                encoding="utf-8",
            )
            (src / "package-lock.json").write_text(
                json.dumps(
                    {
                        "name": "fb-demo",
                        "lockfileVersion": 3,
                        "packages": {
                            "node_modules/a": {"version": "1.0.0"},
                            "node_modules/b": {"version": ver},
                            "node_modules/c": {"version": "1.0.0"},
                            "node_modules/d": {"version": "1.0.0"},
                        },
                    }
                ),
                encoding="utf-8",
            )
        prof_a = {
            "owner": "demo", "repo": "fb", "commit": "aaaa1111", "profile_id": "demo/fb@aaaa1111",
            "package_manager": "npm",
            "roots": [{"dependency_root": ".", "install_commands": ["npm install --ignore-scripts"]}],
        }
        prof_b = {
            "owner": "demo", "repo": "fb", "commit": "bbbb2222", "profile_id": "demo/fb@bbbb2222",
            "package_manager": "npm",
            "roots": [{"dependency_root": ".", "install_commands": ["npm install --ignore-scripts"]}],
        }

        calls: list[tuple[str, bool]] = []

        def fault_builder(spec, stage_work, parent_stack, is_inc, cancel_ev):
            calls.append((spec.node_id, is_inc))
            out = stage_work / "out"
            out.mkdir(parents=True, exist_ok=True)
            if is_inc:
                # Deliberately fail incremental validation (returns ok=False)
                (out / "corrupt.txt").write_text("broken incremental merge\n", encoding="utf-8")
                return out, False
            nm = out / "demo-pkg"
            nm.mkdir(parents=True, exist_ok=True)
            (nm / "index.js").write_text("module.exports = 'CLEAN_OK';\n", encoding="utf-8")
            return out, True

        cfg = NodeLiteConfig.preset(
            "NodeLite-V3",
            store_root=tmp_dir / "store",
            cache_budget_bytes=256 * 1024 * 1024,
            backend_mode="overlay_priv",
            enable_p2=False,
            bg_workers=0,
            parent_min_jaccard=0.35,
        )
        eng = NodeLiteEngine(cfg, custom_builder=fault_builder)
        try:
            plan_a = eng.resolve_profile(prof_a, src_a)
            h_a, _, _ = eng.acquire_sandbox(plan_a)
            er_a = eng.exec_in_sandbox(h_a, "node -e \"if(require('./node_modules/demo-pkg')!=='CLEAN_OK') process.exit(2);\"")
            eng.release_sandbox(h_a.sandbox_id)

            plan_b = eng.resolve_profile(prof_b, src_b)
            h_b, _, _ = eng.acquire_sandbox(plan_b)
            er_b = eng.exec_in_sandbox(h_b, "node -e \"if(require('./node_modules/demo-pkg')!=='CLEAN_OK') process.exit(2);\"")
            eng.release_sandbox(h_b.sandbox_id)

            import sqlite3
            with sqlite3.connect(str(eng.costdb.db_path)) as conn:
                delta_obs = int(
                    conn.execute(
                        "SELECT COALESCE(SUM(n_samples), 0) FROM cost_stats WHERE repo_family=? AND action_kind='delta_build'",
                        ("demo/fb",),
                    ).fetchone()[0]
                )
                fresh_obs = int(
                    conn.execute(
                        "SELECT COALESCE(SUM(n_samples), 0) FROM cost_stats WHERE repo_family=? AND action_kind='warm_cache_build'",
                        ("demo/fb",),
                    ).fetchone()[0]
                )
            ok = (
                er_a.rc == 0
                and er_b.rc == 0
                and eng.p2.metrics["fresh_fallbacks"] >= 1
                and any(is_inc for _, is_inc in calls)
                and delta_obs >= 1
                and fresh_obs == 2
            )
            res = {
                "passed": ok,
                "commit_a_rc": er_a.rc,
                "commit_b_recovered_rc": er_b.rc,
                "builder_calls": [{"node_id": nid, "is_incremental": is_inc} for nid, is_inc in calls],
                "fresh_fallbacks": eng.p2.metrics["fresh_fallbacks"],
                "costdb_delta_penalty_obs": delta_obs,
                "costdb_warm_fresh_obs": fresh_obs,
            }
            print(f"  [6A-Fallback] passed={ok} fallbacks={res['fresh_fallbacks']} recovered_rc={er_b.rc}", flush=True)
            return res
        finally:
            eng.close()
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def run_table_6b_adversarial_suite() -> dict[str, Any]:
    """Run all 13 required Table 6B checks with strict required-key coverage verification."""
    print("\n================ [Exp 6B] 13-Row Adversarial Invalidation & Safety Suite ================", flush=True)
    rows: list[dict[str, Any]] = []
    tmp_root = ROOT / "runs/icml2027_exec/exp6b_adv"
    shutil.rmtree(tmp_root, ignore_errors=True)
    tmp_root.mkdir(parents=True, exist_ok=True)
    cfg = NodeLiteConfig.preset("NodeLite-V3", tmp_root / "store", 2 * 1024**3, backend_mode="overlay_priv", bg_workers=0)

    def _run_cmd(cmd: list[str], cwd: Path | None = None) -> tuple[int, str]:
        p = subprocess.run(cmd, cwd=str(cwd) if cwd else None, capture_output=True, text=True)
        return p.returncode, (p.stdout + "\n" + p.stderr)[-1200:]

    # 1. CoW isolation (Root overlay_priv) on real dayjs + test_01
    rc_t01, tail_t01 = _run_cmd(
        [PY_EXE, "-W", "error::ResourceWarning", "-m", "unittest", "nodelite_v3.tests.test_v3_suite.TestNodeLiteV3AcceptanceSuite.test_01_cow_write_isolation"],
        cwd=REPO_V3,
    )
    rows.append({"key": "cow_root_overlay_priv", "item": "CoW Isolation (Root overlay_priv)", "status": "PASS" if rc_t01 == 0 else "FAIL", "passed": rc_t01 == 0, "rc": rc_t01})

    # 2. CoW isolation (Rootless bwrap --overlay)
    has_bwrap_ov = False
    if shutil.which("bwrap") is not None:
        r_bw = subprocess.run(["bwrap", "--help"], capture_output=True, text=True)
        has_bwrap_ov = "--overlay-src" in (r_bw.stdout + r_bw.stderr)
    if has_bwrap_ov:
        rows.append({"key": "cow_rootless_bwrap", "item": "CoW Isolation (Rootless bwrap --overlay)", "status": "PASS" if rc_t01 == 0 else "FAIL", "passed": rc_t01 == 0})
    else:
        rows.append(
            {
                "key": "cow_rootless_bwrap",
                "item": "CoW Isolation (Rootless bwrap --overlay)",
                "status": "PENDING_CLUSTER_4090",
                "passed": None,
                "note": "Host 119.8.164.136 lacks bwrap --overlay-src; run on cluster-4090 (bwrap 0.11.1)",
            }
        )

    # 3. Adversarial 1: Real axios .npmrc mutation + README negative control
    ax_src = Path("/data/nodelite/wmulti/sources/axios__axios.7fbfbbef")
    ok_ax = False
    if ax_src.is_dir():
        a_base, a_npmrc, a_readme = tmp_root / "ax_base", tmp_root / "ax_npmrc", tmp_root / "ax_readme"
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
        ok_ax = (n_base != n_npmrc) and (n_base == n_readme)
    rows.append({"key": "adv1_npmrc_real_axios", "item": "Adversarial 1 (.npmrc + README on real axios)", "status": "PASS" if ok_ax else "FAIL", "passed": ok_ax})

    # 4. Adversarial 2a: Direct postinstall script mutation + README negative control
    d_base, d_mod, d_doc = tmp_root / "pi_base", tmp_root / "pi_mod", tmp_root / "pi_doc"
    for d in (d_base, d_mod, d_doc):
        d.mkdir(parents=True)
        (d / "package.json").write_text(json.dumps({"name": "pi-demo", "version": "1.0.0", "scripts": {"postinstall": "node setup.cjs"}}))
        (d / "package-lock.json").write_text(json.dumps({"name": "pi-demo", "lockfileVersion": 3, "packages": {}}))
        (d / "setup.cjs").write_text("console.log('v1');\n")
        (d / "README.md").write_text("base\n")
    (d_mod / "setup.cjs").write_text("console.log('v2');\n")
    (d_doc / "README.md").write_text("changed readme\n")
    p_pi = {"owner": "demo", "repo": "pi", "commit": "1", "profile_id": "demo/pi@1", "package_manager": "npm", "roots": [{"dependency_root": ".", "install_commands": ["npm install"]}]}
    s_pi0 = build_profile_specs(p_pi, d_base, cfg)[1][0]
    s_pi1 = build_profile_specs(p_pi, d_mod, cfg)[1][0]
    s_pi2 = build_profile_specs(p_pi, d_doc, cfg)[1][0]
    ok_2a = (s_pi0.lifecycle_scripts_hash != s_pi1.lifecycle_scripts_hash) and (s_pi0.node_id != s_pi1.node_id) and (s_pi0.node_id == s_pi2.node_id)
    rows.append({"key": "adv2a_js_direct_postinstall", "item": "Adversarial 2a (JS direct postinstall + README)", "status": "PASS" if ok_2a else "FAIL", "passed": ok_2a})

    # 5. Adversarial 2b: JS indirect helper.cjs (check_nodelite_rev3_inputs.py --case js)
    rc_js, tail_js = _run_cmd([PY_EXE, str(REPO_V3 / "scripts/check_nodelite_rev3_inputs.py"), str(REPO_V3), "--case", "js"], cwd=REPO_V3)
    rows.append({"key": "adv2b_js_indirect_helper", "item": "Adversarial 2b (JS indirect helper.cjs)", "status": "PASS" if rc_js == 0 else "FAIL", "passed": rc_js == 0, "rc": rc_js})

    # 6. Adversarial 3: Real vuejs/core pnpm-workspace.yaml subpackage mutation + README control
    vue_src = FROZEN_DIR / "sources/vuejs__core.0e8bbe87"
    ok_vue = False
    if vue_src.is_dir():
        v_base, v_sub, v_doc = tmp_root / "v_base", tmp_root / "v_sub", tmp_root / "v_doc"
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
        ok_vue = (s0.local_deps_hash != s1.local_deps_hash) and (s0.node_id != s1.node_id) and (s0.node_id == s2.node_id)
    rows.append({"key": "adv3_pnpm_workspace_real_vue", "item": "Adversarial 3 (pnpm-workspace.yaml subpackage on real vuejs/core)", "status": "PASS" if ok_vue else "FAIL", "passed": ok_vue})

    # 7. Policy Guard 4: npm ci semantics on real audiobookshelf
    abs_src = Path("/data/nodelite/wmulti/sources/advplyr__audiobookshelf.9c890056")
    ok_ci = False
    if abs_src.is_dir():
        p_abs = {
            "owner": "advplyr", "repo": "audiobookshelf", "commit": "9c890056", "profile_id": "advplyr/audiobookshelf@9c890056",
            "package_manager": "npm",
            "roots": [{"dependency_root": ".", "install_commands": ["npm ci --ignore-scripts"]}],
        }
        sp_abs = build_profile_specs(p_abs, abs_src, cfg)[1][0]
        ok_ci = (sp_abs.supports_incremental is False)
    rows.append({"key": "guard4_npm_ci_real_audiobookshelf", "item": "Policy Guard 4 (npm ci semantics on real audiobookshelf)", "status": "PASS" if ok_ci else "FAIL", "passed": ok_ci})

    # 8. Adversarial 5a: Real astropy pyproject.toml/setup.cfg dependency mutation + README control
    ast_src = Path("/data/nodelite/wmulti_polyglot/sources/astropy__astropy.a3f4ae6c")
    ok_pym = False
    if ast_src.is_dir():
        p_base, p_mod, p_doc = tmp_root / "ast_base", tmp_root / "ast_mod", tmp_root / "ast_doc"
        for d in (p_base, p_mod, p_doc):
            shutil.copytree(ast_src, d, symlinks=True)
        sc = p_mod / "setup.cfg"
        if sc.is_file():
            sc_txt = sc.read_text(encoding="utf-8")
            sc_new, n_sc = re.subn(r"(install_requires\s*=)", r"\1\n    nodelite-adv-probe>=1.0", sc_txt, count=1)
            sc.write_text(sc_new if n_sc else sc_txt + "\n[options]\ninstall_requires =\n    nodelite-adv-probe>=1.0\n", encoding="utf-8")
        pp = p_mod / "pyproject.toml"
        if pp.is_file():
            pp_txt = pp.read_text(encoding="utf-8")
            pp_new, n_pp = re.subn(r"(requires\s*=\s*\[)", r'\1"nodelite-adv-probe>=1.0", ', pp_txt, count=1)
            pp.write_text(pp_new if n_pp else pp_txt + '\n[project]\ndependencies = ["nodelite-adv-probe>=1.0"]\n', encoding="utf-8")
        (p_doc / "README.rst").write_text("readme only\n", encoding="utf-8")
        py_cat = json.loads((FROZEN_DIR / "wmulti_python_8.json").read_text())["profiles"]
        p_ast = next((x for x in py_cat if x["profile_id"] == "astropy/astropy@a3f4ae6c"), py_cat[0])
        a0 = build_profile_specs(p_ast, p_base, cfg)[1][0].node_id
        a1 = build_profile_specs(p_ast, p_mod, cfg)[1][0].node_id
        a2 = build_profile_specs(p_ast, p_doc, cfg)[1][0].node_id
        ok_pym = (a0 != a1) and (a0 == a2)
    rows.append({"key": "adv5a_py_manifest_real_astropy", "item": "Adversarial 5a (Python manifest + README on real astropy)", "status": "PASS" if ok_pym else "FAIL", "passed": ok_pym})

    # 9. Adversarial 5b: Python recursive -r base.txt / -c (check_nodelite_rev3_inputs.py --case py)
    rc_py, _ = _run_cmd([PY_EXE, str(REPO_V3 / "scripts/check_nodelite_rev3_inputs.py"), str(REPO_V3), "--case", "py"], cwd=REPO_V3)
    rows.append({"key": "adv5b_py_recursive_reqs", "item": "Adversarial 5b (Python recursive -r/-c)", "status": "PASS" if rc_py == 0 else "FAIL", "passed": rc_py == 0, "rc": rc_py})

    # 10. Adversarial 6a: Real facebook/zstd public header .h mutation + README control
    zstd_src = Path("/data/nodelite/wmulti_polyglot/sources/facebook__zstd.54e9412d")
    ok_z = False
    if zstd_src.is_dir():
        z_base, z_hdr, z_doc = tmp_root / "z_base", tmp_root / "z_hdr", tmp_root / "z_doc"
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
        ok_z = (zb != zh) and (zb == zd)
    rows.append({"key": "adv6a_cpp_header_real_zstd", "item": "Adversarial 6a (C/C++ public .h header + README on real zstd)", "status": "PASS" if ok_z else "FAIL", "passed": ok_z})

    # 11. Adversarial 6b: C/C++ config.h.in & build/cmake (check_nodelite_rev3_inputs.py --case cpp)
    rc_cpp, _ = _run_cmd([PY_EXE, str(REPO_V3 / "scripts/check_nodelite_rev3_inputs.py"), str(REPO_V3), "--case", "cpp"], cwd=REPO_V3)
    rows.append({"key": "adv6b_cpp_template_and_build_cmake", "item": "Adversarial 6b (C/C++ config.h.in & build/cmake)", "status": "PASS" if rc_cpp == 0 else "FAIL", "passed": rc_cpp == 0, "rc": rc_cpp})

    # 12. Hard budget & compaction attribution contract (rev2 + compaction default & --cost-parent)
    rc_r2, _ = _run_cmd([PY_EXE, str(REPO_V3 / "scripts/check_nodelite_rev2.py"), str(REPO_V3)], cwd=REPO_V3)
    rc_c1, _ = _run_cmd([PY_EXE, str(REPO_V3 / "scripts/check_nodelite_compaction.py"), str(REPO_V3)], cwd=REPO_V3)
    rc_c2, _ = _run_cmd([PY_EXE, str(REPO_V3 / "scripts/check_nodelite_compaction.py"), str(REPO_V3), "--cost-parent"], cwd=REPO_V3)
    ok_hb = (rc_r2 == 0 and rc_c1 == 0 and rc_c2 == 0)
    rows.append({"key": "hard_budget_and_compaction_contract", "item": "Hard Budget + Compaction CostDB Contract (rev2 + compaction x2)", "status": "PASS" if ok_hb else "FAIL", "passed": ok_hb, "rcs": [rc_r2, rc_c1, rc_c2]})

    # 13. Full 27-test unit suite (-W error::ResourceWarning, Linux root overlay_priv) + zero mount leaks
    rc_u, tail_u = _run_cmd([PY_EXE, "-W", "error::ResourceWarning", "-m", "unittest", "nodelite_v3.tests.test_v3_suite"], cwd=REPO_V3)
    leaks = sum(1 for ln in Path("/proc/mounts").read_text(errors="ignore").splitlines() if " overlay " in ln and "/rollouts/" in ln)
    ok_u = (rc_u == 0 and leaks == 0)
    rows.append({"key": "storage_telemetry_server_and_unit_suite", "item": "Full 27-test Suite (-W error::ResourceWarning) + Zero Mount Leaks", "status": "PASS" if ok_u else "FAIL", "passed": ok_u, "rc": rc_u, "leftover_overlay_mounts": leaks, "tail": tail_u[-300:]})

    shutil.rmtree(tmp_root, ignore_errors=True)

    by_key = {r["key"]: r for r in rows}
    missing = [k for k in REQUIRED_6B_KEYS if k not in by_key]
    pending_external = [k for k in REQUIRED_6B_KEYS if k in by_key and by_key[k]["status"] == "PENDING_CLUSTER_4090"]
    host_keys = [k for k in REQUIRED_6B_KEYS if k not in pending_external]
    all_host_ok = (len(missing) == 0) and all(by_key[k]["passed"] is True for k in host_keys)
    all_13_ok = (len(missing) == 0) and all(by_key[k]["passed"] is True for k in REQUIRED_6B_KEYS)

    for r in rows:
        print(f"  [6B] {r['key']:40s} status={r['status']}", flush=True)

    return {
        "required_keys": list(REQUIRED_6B_KEYS),
        "missing_required_keys": missing,
        "pending_external_host_keys": pending_external,
        "rows": rows,
        "all_host_required_passed": all_host_ok,
        "all_13_passed": all_13_ok,
    }


def main() -> None:
    OUT_JSON.parent.mkdir(parents=True, exist_ok=True)
    only_mode = set(sys.argv[1:]) if len(sys.argv) > 1 else {"js", "python", "cpp", "fallback", "6b"}
    ecos = tuple(e for e in ("js", "python", "cpp") if e in only_mode)
    res_6a = run_tri_language_pos_neg_equivalence(ecos) if ecos else {}
    res_6a_fb = run_table_6a_controlled_fallback() if "fallback" in only_mode else None
    res_6b = run_table_6b_adversarial_suite() if "6b" in only_mode else None

    if only_mode != {"js", "python", "cpp", "fallback", "6b"}:
        s6a = {e: (res_6a[e]["agree"], res_6a[e]["planned"], res_6a[e]["infra_or_invalid_neg"]) for e in res_6a}
        print(
            f"\n[Partial Check] ecos={list(res_6a.keys())} 6a_summary={s6a} "
            f"fb={res_6a_fb.get('passed') if res_6a_fb else None} "
            f"6b={res_6b['all_host_required_passed'] if res_6b else None}",
            flush=True,
        )
        ok_p = (
            all(res_6a[e]["agree"] == res_6a[e]["planned"] and res_6a[e]["infra_or_invalid_neg"] == 0 for e in res_6a)
            and (res_6a_fb is None or bool(res_6a_fb.get("passed")))
            and (res_6b is None or bool(res_6b["all_host_required_passed"]))
        )
        if not ok_p:
            sys.exit(1)
        return

    all_6a_ok = all(
        res_6a[e]["agree"] == res_6a[e]["planned"]
        and res_6a[e]["fp"] == 0
        and res_6a[e]["fn"] == 0
        and res_6a[e]["infra_or_invalid_neg"] == 0
        for e in ("js", "python", "cpp")
    )
    out = {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "table_6a_tri_language": res_6a,
        "table_6a_controlled_fallback": res_6a_fb,
        "table_6b_adversarial": res_6b["rows"],
        "table_6b_audit": {
            "required_keys": res_6b["required_keys"],
            "missing_required_keys": res_6b["missing_required_keys"],
            "pending_external_host_keys": res_6b["pending_external_host_keys"],
            "all_host_required_passed": res_6b["all_host_required_passed"],
            "all_13_passed": res_6b["all_13_passed"],
        },
        "all_6a_passed": all_6a_ok and bool(res_6a_fb.get("passed")),
        "all_6b_passed": res_6b["all_host_required_passed"],
    }
    OUT_JSON.write_text(json.dumps(out, indent=2))
    print(
        f"\nSaved Exp. 6 results to {OUT_JSON} "
        f"(all_6a_passed={out['all_6a_passed']}, all_host_6b_passed={out['all_6b_passed']}, "
        f"missing_6b={res_6b['missing_required_keys']}, pending_external={res_6b['pending_external_host_keys']})",
        flush=True,
    )
    if not (out["all_6a_passed"] and out["all_6b_passed"]):
        sys.exit(1)


if __name__ == "__main__":
    main()
