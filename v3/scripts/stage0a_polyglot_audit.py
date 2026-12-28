#!/usr/bin/env python3
"""
Stage 0A Polyglot Audit (Plan B: Python + C + C++).

Audits ALL real multi-commit repositories across:
  1. princeton-nlp/SWE-bench_Verified (12 Python repos, 500 tasks)
  2. AmazonScience/SWE-PolyBench Python subset (6 Python repos, 199 tasks)
  3. ByteDance-Seed/Multi-SWE-bench C (3 repos) & C++ (5 repos)

Uses fast blobless clones + local `git ls-tree -r` OIDs (ZERO unnecessary blob downloads!)
to compute exact cross-commit reuse rates for:
  - Python: DEP_ROOT manifest/lockfile closure exact hit rate + C/Cython native extension
    BUILD_ARTIFACT unchanged hit rate
  - C/C++: build-config exact hit rate + source/header file-level reuse & public-header stability
"""

from __future__ import annotations

import csv
import hashlib
import json
import subprocess
import sys
import time
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

from huggingface_hub import hf_hub_download

OUT_DIR = Path("/data/nodelite/datasets/v3_audit")
GIT_DIR = OUT_DIR / "git_clones"
RESULT_JSON = Path("/data/nodelite/results/v3_stage0a_polyglot_audit.json")

MSB_C_CPP_FILES = [
    "c/facebook__zstd_dataset.jsonl",
    "c/jqlang__jq_dataset.jsonl",
    "c/ponylang__ponyc_dataset.jsonl",
    "cpp/catchorg__Catch2_dataset.jsonl",
    "cpp/fmtlib__fmt_dataset.jsonl",
    "cpp/nlohmann__json_dataset.jsonl",
    "cpp/simdjson__simdjson_dataset.jsonl",
    "cpp/yhirose__cpp-httplib_dataset.jsonl",
]

PY_DEP_PATTERNS = (
    "pyproject.toml",
    "setup.py",
    "setup.cfg",
    "requirements.txt",
    "requirements-dev.txt",
    "requirements_dev.txt",
    "environment.yml",
    "environment.yaml",
    "poetry.lock",
    "uv.lock",
    "Pipfile",
    "Pipfile.lock",
    "meson.build",
    "CMakeLists.txt",
)

PY_NATIVE_EXTS = (".pyx", ".pxd", ".pxi", ".c", ".cc", ".cpp", ".cxx", ".h", ".hpp", ".f", ".f90")
CPP_BUILD_NAMES = ("CMakeLists.txt", "Makefile", "Makefile.am", "configure.ac", "meson.build", "BUILD", "BUILD.bazel")
CPP_SRC_EXTS = (".c", ".cc", ".cpp", ".cxx", ".S", ".s")
CPP_HDR_EXTS = (".h", ".hh", ".hpp", ".hxx", ".inl")


def sha256_str(s: str) -> str:
    return hashlib.sha256(s.encode("utf-8")).hexdigest()


def run_git(repo_dir: Path, args: list[str], timeout: int = 180) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(repo_dir)] + args, capture_output=True, timeout=timeout)


def ensure_blobless_clone(repo: str) -> Path | None:
    GIT_DIR.mkdir(parents=True, exist_ok=True)
    slug = repo.replace("/", "__")
    dest = GIT_DIR / slug
    if dest.exists() and (dest / ".git").exists():
        chk = run_git(dest, ["rev-parse", "--git-dir"], timeout=15)
        if chk.returncode == 0:
            return dest
        subprocess.run(["rm", "-rf", str(dest)], check=False)
    url = f"https://github.com/{repo}.git"
    print(f"[clone] {url}", flush=True)
    try:
        res = subprocess.run(
            ["git", "clone", "--filter=blob:none", "--no-checkout", "--quiet", url, str(dest)],
            capture_output=True,
            text=True,
            timeout=240,
        )
        if res.returncode != 0:
            print(f"[clone FAILED] {repo}: {res.stderr.strip()[:200]}", flush=True)
            return None
        return dest
    except Exception as e:
        print(f"[clone EXC] {repo}: {e}", flush=True)
        return None


def git_ls_tree_oids(repo_dir: Path, commit: str) -> dict[str, str]:
    res = run_git(repo_dir, ["ls-tree", "-r", commit], timeout=60)
    if res.returncode != 0:
        return {}
    out: dict[str, str] = {}
    for line in res.stdout.decode("utf-8", errors="replace").splitlines():
        tab = line.find("\t")
        if tab < 0:
            continue
        meta = line[:tab].split()
        if len(meta) >= 3 and meta[1] == "blob":
            out[line[tab + 1 :]] = meta[2]
    return out


def sort_and_sample_commits(repo_dir: Path, all_commits: list[str], max_sample: int = 60) -> list[tuple[int, str]]:
    uniq = list(dict.fromkeys(all_commits))
    res = subprocess.run(
        ["git", "-C", str(repo_dir), "log", "--no-walk", "--format=%H %ct"] + uniq,
        capture_output=True,
        text=True,
        timeout=60,
    )
    valid: list[tuple[int, str]] = []
    seen: set[str] = set()
    if res.returncode == 0:
        for ln in res.stdout.splitlines():
            parts = ln.strip().split()
            if len(parts) == 2 and parts[0] not in seen:
                seen.add(parts[0])
                valid.append((int(parts[1]), parts[0]))
    if not valid:
        for sha in uniq:
            r = run_git(repo_dir, ["show", "-s", "--format=%ct", sha], timeout=15)
            if r.returncode == 0:
                valid.append((int(r.stdout.decode().strip().splitlines()[0]), sha))
    valid.sort(key=lambda x: x[0])
    if len(valid) > max_sample:
        step = len(valid) / max_sample
        return [valid[int(i * step)] for i in range(max_sample)]
    return valid


def load_swebench_verified() -> dict[str, list[str]]:
    from datasets import load_dataset
    print("[load] princeton-nlp/SWE-bench_Verified", flush=True)
    ds = load_dataset("princeton-nlp/SWE-bench_Verified", split="test")
    by_repo: dict[str, list[str]] = defaultdict(list)
    for row in ds:
        repo = row["repo"].strip()
        sha = row["base_commit"].strip()
        by_repo[repo].append(sha)
    return dict(by_repo)


def load_spb_python() -> dict[str, list[str]]:
    csv.field_size_limit(min(sys.maxsize, 2**30))
    spb_path = OUT_DIR / "swe_polybench" / "test.csv"
    by_repo: dict[str, list[str]] = defaultdict(list)
    with spb_path.open("r", encoding="utf-8", errors="replace", newline="") as f:
        for row in csv.DictReader(f):
            if (row.get("language") or "").strip().lower() == "python":
                repo = (row.get("repo") or "").strip()
                sha = (row.get("base_commit") or "").strip()
                if repo and sha:
                    by_repo[repo].append(sha)
    return dict(by_repo)


def load_msb_c_cpp() -> dict[str, tuple[str, list[str]]]:
    out: dict[str, tuple[str, list[str]]] = {}
    for rel in MSB_C_CPP_FILES:
        lang = rel.split("/")[0]
        p = OUT_DIR / "multi_swe_bench" / rel
        if not p.is_file():
            print(f"[download] Multi-SWE-bench/{rel}", flush=True)
            p = Path(
                hf_hub_download(
                    repo_id="ByteDance-Seed/Multi-SWE-bench",
                    repo_type="dataset",
                    filename=rel,
                    local_dir=str(OUT_DIR / "multi_swe_bench"),
                )
            )
        commits: list[str] = []
        repo_name = None
        with p.open("r", encoding="utf-8", errors="replace") as f:
            for ln in f:
                ln = ln.strip()
                if not ln:
                    continue
                try:
                    obj = json.loads(ln)
                except Exception:
                    continue
                if obj.get("org") and obj.get("repo"):
                    repo_name = f"{obj['org']}/{obj['repo']}"
                sha = (obj.get("base") or {}).get("sha") or obj.get("base_commit") or ""
                if sha:
                    commits.append(sha)
        if not repo_name:
            repo_name = p.stem.replace("_dataset", "").replace("__", "/")
        out[repo_name] = (lang, commits)
    return out


def audit_python_repo(repo: str, dataset_label: str, all_commits: list[str]) -> dict[str, Any]:
    t0 = time.time()
    repo_dir = ensure_blobless_clone(repo)
    if repo_dir is None:
        return {"repo": repo, "lang": "python", "dataset": dataset_label, "error": "clone_failed"}
    sampled = sort_and_sample_commits(repo_dir, all_commits, max_sample=60)
    if not sampled:
        return {"repo": repo, "lang": "python", "dataset": dataset_label, "error": "no_valid_commits"}

    seen_dep: set[str] = set()
    seen_native: set[str] = set()
    dep_hits = 0
    native_hits = 0
    native_counts: list[int] = []
    commit_details: list[dict[str, Any]] = []

    for ts, sha in sampled:
        foids = git_ls_tree_oids(repo_dir, sha)
        dep_map = {}
        native_map = {}
        for fp, oid in foids.items():
            base = fp.split("/")[-1]
            if base in PY_DEP_PATTERNS or (fp.startswith("requirements") and fp.endswith(".txt")):
                dep_map[fp] = oid
            if fp.endswith(PY_NATIVE_EXTS) and not any(x in fp.split("/") for x in ("doc", "docs", "benchmarks")):
                native_map[fp] = oid

        dep_key = sha256_str(json.dumps(dep_map, sort_keys=True))[:24]
        native_key = sha256_str(json.dumps(native_map, sort_keys=True))[:24] if native_map else ""
        native_counts.append(len(native_map))

        if dep_key in seen_dep:
            dep_hits += 1
        seen_dep.add(dep_key)

        if native_key:
            if native_key in seen_native:
                native_hits += 1
            seen_native.add(native_key)

        commit_details.append(
            {
                "commit": sha,
                "ts": ts,
                "dep_key": dep_key[:12],
                "native_key": native_key[:12] if native_key else "",
                "n_native_files": len(native_map),
                "n_dep_files": len(dep_map),
            }
        )

    n = len(sampled)
    has_native = max(native_counts) >= 5
    dep_hit_rate = round(dep_hits / max(1, n - 1), 4) if n > 1 else 0.0
    native_hit_rate = round(native_hits / max(1, n - 1), 4) if (n > 1 and has_native) else None
    summary = {
        "repo": repo,
        "lang": "python",
        "dataset": dataset_label,
        "audit_s": round(time.time() - t0, 2),
        "total_tasks": len(all_commits),
        "unique_commits_in_dataset": len(set(all_commits)),
        "sampled_unique_commits": n,
        "unique_dep_closures": len(seen_dep),
        "exact_dep_root_hit_rate": dep_hit_rate,
        "has_native_extensions": has_native,
        "median_native_ext_files": sorted(native_counts)[n // 2],
        "exact_native_ext_hit_rate": native_hit_rate,
        "recent_commits": commit_details[-10:],
    }
    print(
        f"[AUDIT PY]  {repo:32s} ({dataset_label:16s}) n={n:2d} uniq_dep={len(seen_dep):2d} "
        f"dep_hit={dep_hit_rate*100:5.1f}% native_files={summary['median_native_ext_files']:4d} "
        f"native_hit={(f'{native_hit_rate*100:5.1f}%' if native_hit_rate is not None else '  N/A')}",
        flush=True,
    )
    return summary


def audit_c_cpp_repo(repo: str, lang: str, all_commits: list[str]) -> dict[str, Any]:
    t0 = time.time()
    repo_dir = ensure_blobless_clone(repo)
    if repo_dir is None:
        return {"repo": repo, "lang": lang, "dataset": "Multi-SWE-bench", "error": "clone_failed"}
    sampled = sort_and_sample_commits(repo_dir, all_commits, max_sample=60)
    if not sampled:
        return {"repo": repo, "lang": lang, "dataset": "Multi-SWE-bench", "error": "no_valid_commits"}

    seen_bcfg: set[str] = set()
    seen_hdr: set[str] = set()
    bcfg_hits = 0
    hdr_hits = 0
    prior_src_sets: list[set[tuple[str, str]]] = []
    src_reuse_ratios: list[float] = []
    n_src_files_list: list[int] = []
    commit_details: list[dict[str, Any]] = []

    for ts, sha in sampled:
        foids = git_ls_tree_oids(repo_dir, sha)
        bcfg_map = {}
        hdr_map = {}
        src_pairs: set[tuple[str, str]] = set()
        for fp, oid in foids.items():
            base = fp.split("/")[-1]
            parts = fp.split("/")
            if base in CPP_BUILD_NAMES or fp.endswith(".cmake"):
                bcfg_map[fp] = oid
            if any(x in parts for x in ("test", "tests", "fuzz", "examples", "doc", "docs", "benchmarks")):
                continue
            if fp.endswith(CPP_HDR_EXTS):
                hdr_map[fp] = oid
            if fp.endswith(CPP_SRC_EXTS):
                src_pairs.add((fp, oid))

        bcfg_key = sha256_str(json.dumps(bcfg_map, sort_keys=True))[:24]
        hdr_key = sha256_str(json.dumps(hdr_map, sort_keys=True))[:24]
        if bcfg_key in seen_bcfg:
            bcfg_hits += 1
        seen_bcfg.add(bcfg_key)
        if hdr_key in seen_hdr:
            hdr_hits += 1
        seen_hdr.add(hdr_key)

        if prior_src_sets and src_pairs:
            best_ratio = max(len(src_pairs & prev) / len(src_pairs) for prev in prior_src_sets)
            src_reuse_ratios.append(best_ratio)
        prior_src_sets.append(src_pairs)
        n_src_files_list.append(len(src_pairs))

        commit_details.append(
            {
                "commit": sha,
                "ts": ts,
                "bcfg_key": bcfg_key[:12],
                "hdr_key": hdr_key[:12],
                "n_src_files": len(src_pairs),
                "n_hdr_files": len(hdr_map),
            }
        )

    n = len(sampled)
    bcfg_hit_rate = round(bcfg_hits / max(1, n - 1), 4) if n > 1 else 0.0
    hdr_hit_rate = round(hdr_hits / max(1, n - 1), 4) if n > 1 else 0.0
    med_src_reuse = round(sorted(src_reuse_ratios)[len(src_reuse_ratios) // 2], 4) if src_reuse_ratios else 0.0
    mean_src_reuse = round(sum(src_reuse_ratios) / len(src_reuse_ratios), 4) if src_reuse_ratios else 0.0

    summary = {
        "repo": repo,
        "lang": lang,
        "dataset": "Multi-SWE-bench",
        "audit_s": round(time.time() - t0, 2),
        "total_tasks": len(all_commits),
        "unique_commits_in_dataset": len(set(all_commits)),
        "sampled_unique_commits": n,
        "unique_build_cfgs": len(seen_bcfg),
        "exact_build_cfg_hit_rate": bcfg_hit_rate,
        "exact_public_headers_hit_rate": hdr_hit_rate,
        "median_unchanged_src_ratio": med_src_reuse,
        "mean_unchanged_src_ratio": mean_src_reuse,
        "median_src_files": sorted(n_src_files_list)[n // 2],
        "recent_commits": commit_details[-10:],
    }
    print(
        f"[AUDIT {lang.upper():3s}] {repo:32s} n={n:2d} bcfg_hit={bcfg_hit_rate*100:5.1f}% "
        f"hdr_hit={hdr_hit_rate*100:5.1f}% med_src_reuse={med_src_reuse*100:5.1f}% src_files={summary['median_src_files']:4d}",
        flush=True,
    )
    return summary


def main() -> None:
    t0 = time.time()
    py_audits: list[dict[str, Any]] = []
    cc_audits: list[dict[str, Any]] = []

    sv = load_swebench_verified()
    for repo, commits in sorted(sv.items(), key=lambda kv: -len(kv[1])):
        py_audits.append(audit_python_repo(repo, "SWE-bench_Verified", commits))

    spb_py = load_spb_python()
    for repo, commits in sorted(spb_py.items(), key=lambda kv: -len(kv[1])):
        if len(set(commits)) >= 3:
            py_audits.append(audit_python_repo(repo, "SWE-PolyBench", commits))

    msb_cc = load_msb_c_cpp()
    for repo, (lang, commits) in sorted(msb_cc.items(), key=lambda kv: (kv[1][0], -len(kv[1][1]))):
        if len(set(commits)) >= 2:
            cc_audits.append(audit_c_cpp_repo(repo, lang, commits))

    valid_py = [a for a in py_audits if "error" not in a]
    py_trans = sum(max(0, a["sampled_unique_commits"] - 1) for a in valid_py)
    py_dep_hits = sum(int(round(a["exact_dep_root_hit_rate"] * max(0, a["sampled_unique_commits"] - 1))) for a in valid_py)
    native_py = [a for a in valid_py if a.get("has_native_extensions") and a.get("exact_native_ext_hit_rate") is not None]
    py_nat_trans = sum(max(0, a["sampled_unique_commits"] - 1) for a in native_py)
    py_nat_hits = sum(int(round(a["exact_native_ext_hit_rate"] * max(0, a["sampled_unique_commits"] - 1))) for a in native_py)

    valid_cc = [a for a in cc_audits if "error" not in a]
    cc_trans = sum(max(0, a["sampled_unique_commits"] - 1) for a in valid_cc)
    cc_bcfg_hits = sum(int(round(a["exact_build_cfg_hit_rate"] * max(0, a["sampled_unique_commits"] - 1))) for a in valid_cc)
    cc_hdr_hits = sum(int(round(a["exact_public_headers_hit_rate"] * max(0, a["sampled_unique_commits"] - 1))) for a in valid_cc)

    out = {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "elapsed_s": round(time.time() - t0, 2),
        "python_aggregate": {
            "n_repos": len(valid_py),
            "total_transitions": py_trans,
            "exact_dep_root_hits": py_dep_hits,
            "exact_dep_root_hit_rate": round(py_dep_hits / max(1, py_trans), 4),
            "n_native_ext_repos": len(native_py),
            "native_ext_transitions": py_nat_trans,
            "exact_native_ext_hits": py_nat_hits,
            "exact_native_ext_hit_rate": round(py_nat_hits / max(1, py_nat_trans), 4),
        },
        "c_cpp_aggregate": {
            "n_repos": len(valid_cc),
            "total_transitions": cc_trans,
            "exact_build_cfg_hits": cc_bcfg_hits,
            "exact_build_cfg_hit_rate": round(cc_bcfg_hits / max(1, cc_trans), 4),
            "exact_public_headers_hits": cc_hdr_hits,
            "exact_public_headers_hit_rate": round(cc_hdr_hits / max(1, cc_trans), 4),
            "mean_of_repo_median_unchanged_src_ratio": round(
                sum(a["median_unchanged_src_ratio"] for a in valid_cc) / max(1, len(valid_cc)), 4
            ),
        },
        "python_audits": py_audits,
        "c_cpp_audits": cc_audits,
    }
    RESULT_JSON.parent.mkdir(parents=True, exist_ok=True)
    RESULT_JSON.write_text(json.dumps(out, indent=2), encoding="utf-8")
    print(f"\n[DONE] Polyglot Stage 0A audit saved to {RESULT_JSON} in {out['elapsed_s']}s", flush=True)
    print("PYTHON AGG:", json.dumps(out["python_aggregate"], indent=2), flush=True)
    print("C/C++  AGG:", json.dumps(out["c_cpp_aggregate"], indent=2), flush=True)


if __name__ == "__main__":
    main()
