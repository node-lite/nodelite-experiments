#!/usr/bin/env python3
"""
Stage 0A (Fast OID-Deduplicated): Audit real multi-commit JS/TS datasets:
  1. ByteDance-Seed/Multi-SWE-bench (js/ and ts/)
  2. AmazonScience/SWE-PolyBench (test.csv)

Uses already-downloaded HF files + blobless git clones + `git ls-tree -r` OIDs +
deduplicated `git cat-file --batch` (fetching each unique blob OID at most ONCE!)
so all 13 real multi-commit JS/TS repositories complete in ~1-2 minutes.
"""

from __future__ import annotations

import csv
import hashlib
import json
import os
import re
import subprocess
import sys
import time
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

from huggingface_hub import hf_hub_download

OUT_DIR = Path("/data/nodelite/datasets/v3_audit")
GIT_DIR = OUT_DIR / "git_clones"
RESULT_JSON = Path("/data/nodelite/results/v3_stage0a_multicommit_audit.json")

MSB_FILES = [
    "js/Kong__insomnia_dataset.jsonl",
    "js/anuraghazra__github-readme-stats_dataset.jsonl",
    "js/axios__axios_dataset.jsonl",
    "js/expressjs__express_dataset.jsonl",
    "js/iamkun__dayjs_dataset.jsonl",
    "js/sveltejs__svelte_dataset.jsonl",
    "ts/darkreader__darkreader_dataset.jsonl",
    "ts/mui__material-ui_dataset.jsonl",
    "ts/vuejs__core_dataset.jsonl",
]

LOCK_CANDIDATES = ("pnpm-lock.yaml", "yarn.lock", "package-lock.json", "npm-shrinkwrap.json")
PM_CFG_CANDIDATES = (".npmrc", ".yarnrc", ".yarnrc.yml", ".pnpmfile.cjs", "pnpm-workspace.yaml", ".nvmrc", ".node-version")


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def ensure_datasets() -> tuple[list[Path], Path]:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    msb_paths: list[Path] = []
    for rel in MSB_FILES:
        p = OUT_DIR / "multi_swe_bench" / rel
        if not p.is_file():
            p = Path(
                hf_hub_download(
                    repo_id="ByteDance-Seed/Multi-SWE-bench",
                    repo_type="dataset",
                    filename=rel,
                    local_dir=str(OUT_DIR / "multi_swe_bench"),
                )
            )
        msb_paths.append(p)
    spb_path = OUT_DIR / "swe_polybench" / "test.csv"
    if not spb_path.is_file():
        spb_path = Path(
            hf_hub_download(
                repo_id="AmazonScience/SWE-PolyBench",
                repo_type="dataset",
                filename="test.csv",
                local_dir=str(OUT_DIR / "swe_polybench"),
            )
        )
    return msb_paths, spb_path


def parse_msb(msb_paths: list[Path]) -> dict[str, Any]:
    repos: dict[str, dict[str, Any]] = {}
    for p in msb_paths:
        lang = p.parent.name
        n_tasks = 0
        commits: list[str] = []
        repo_name = None
        with p.open("r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                n_tasks += 1
                org = obj.get("org", "")
                repo = obj.get("repo", "")
                if org and repo:
                    repo_name = f"{org}/{repo}"
                base = obj.get("base") or {}
                sha = base.get("sha") or obj.get("base_commit") or ""
                if sha:
                    commits.append(sha)
        if not repo_name:
            repo_name = p.stem.replace("_dataset", "").replace("__", "/")
        uniq = list(dict.fromkeys(commits))
        repos[repo_name] = {
            "dataset": "Multi-SWE-bench",
            "lang": lang,
            "n_tasks": n_tasks,
            "n_unique_commits": len(uniq),
            "commits": uniq,
            "all_task_commits": commits,
        }
    return repos


def parse_spb(spb_path: Path) -> dict[str, Any]:
    csv.field_size_limit(min(sys.maxsize, 2**30))
    lang_counts: Counter[str] = Counter()
    repos: dict[str, dict[str, Any]] = {}
    with spb_path.open("r", encoding="utf-8", errors="replace", newline="") as f:
        reader = csv.DictReader(f)
        for row in reader:
            lang = (row.get("language") or row.get("lang") or "").strip().lower()
            lang_counts[lang] += 1
            if lang not in ("javascript", "typescript", "js", "ts"):
                continue
            repo = (row.get("repo") or "").strip()
            sha = (row.get("base_commit") or "").strip()
            if not repo:
                continue
            entry = repos.setdefault(
                repo,
                {"dataset": "SWE-PolyBench", "lang": lang, "n_tasks": 0, "commits_list": []},
            )
            entry["n_tasks"] += 1
            if sha:
                entry["commits_list"].append(sha)
    out: dict[str, Any] = {}
    for repo, entry in sorted(repos.items(), key=lambda kv: -kv[1]["n_tasks"]):
        uniq = list(dict.fromkeys(entry["commits_list"]))
        out[repo] = {
            "dataset": "SWE-PolyBench",
            "lang": entry["lang"],
            "n_tasks": entry["n_tasks"],
            "n_unique_commits": len(uniq),
            "commits": uniq,
            "all_task_commits": entry["commits_list"],
        }
    return {"lang_counts": dict(lang_counts), "repos": out}


def run_git(repo_dir: Path, args: list[str], timeout: int = 180) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(repo_dir)] + args, capture_output=True, timeout=timeout)


def ensure_blobless_clone(repo: str) -> Path | None:
    GIT_DIR.mkdir(parents=True, exist_ok=True)
    slug = repo.replace("/", "__")
    dest = GIT_DIR / slug
    if dest.exists() and (dest / ".git").exists():
        # Verify repo isn't corrupted from interrupted clone
        chk = run_git(dest, ["rev-parse", "--git-dir"], timeout=15)
        if chk.returncode == 0:
            return dest
        subprocess.run(["rm", "-rf", str(dest)], check=False)
    url = f"https://github.com/{repo}.git"
    print(f"[git clone blobless] {url}", flush=True)
    try:
        res = subprocess.run(
            ["git", "clone", "--filter=blob:none", "--no-checkout", "--quiet", url, str(dest)],
            capture_output=True,
            text=True,
            timeout=240,
        )
        if res.returncode != 0:
            print(f"[git clone FAILED] {repo}: {res.stderr.strip()[:200]}", flush=True)
            return None
        return dest
    except Exception as e:
        print(f"[git clone EXC] {repo}: {e}", flush=True)
        return None


def git_ls_tree_oids(repo_dir: Path, commit: str) -> dict[str, str]:
    """Return {path: blob_oid} for a commit in a single git call (zero blob fetches!)."""
    res = run_git(repo_dir, ["ls-tree", "-r", commit], timeout=60)
    if res.returncode != 0:
        return {}
    out: dict[str, str] = {}
    for line in res.stdout.decode("utf-8", errors="replace").splitlines():
        # format: "<mode> <type> <oid>\t<path>"
        tab = line.find("\t")
        if tab < 0:
            continue
        meta = line[:tab].split()
        if len(meta) >= 3 and meta[1] == "blob":
            out[line[tab + 1 :]] = meta[2]
    return out


def git_batch_read_blobs(repo_dir: Path, oids: list[str]) -> dict[str, bytes]:
    """Pre-fetch all unique missing blob OIDs in ONE packfile request, then read locally via cat-file --batch."""
    uniq = sorted(set(o for o in oids if o))
    if not uniq:
        return {}
    # Single packfile fetch for all missing OIDs at once (avoids N separate TLS handshakes!)
    payload = ("\n".join(uniq) + "\n").encode("ascii")
    subprocess.run(
        [
            "git",
            "-C",
            str(repo_dir),
            "-c",
            "fetch.negotiationAlgorithm=noop",
            "fetch",
            "origin",
            "--no-tags",
            "--no-write-fetch-head",
            "--recurse-submodules=no",
            "--filter=blob:none",
            "--stdin",
        ],
        input=payload,
        capture_output=True,
        timeout=240,
    )
    proc = subprocess.Popen(
        ["git", "-C", str(repo_dir), "cat-file", "--batch"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    assert proc.stdin is not None and proc.stdout is not None
    proc.stdin.write(payload)
    proc.stdin.close()

    blobs: dict[str, bytes] = {}
    while True:
        hdr = proc.stdout.readline()
        if not hdr:
            break
        parts = hdr.decode("ascii", errors="replace").strip().split()
        if len(parts) < 3 or parts[1] == "missing":
            continue
        oid = parts[0]
        size = int(parts[2])
        data = proc.stdout.read(size)
        proc.stdout.read(1)  # trailing newline
        blobs[oid] = data
    proc.wait(timeout=180)
    return blobs


def parse_lockfile_packages(lock_name: str, raw: bytes) -> frozenset[str]:
    pkgs: set[str] = set()
    try:
        text = raw.decode("utf-8", errors="replace")
        if lock_name in ("package-lock.json", "npm-shrinkwrap.json"):
            data = json.loads(text)
            if isinstance(data.get("packages"), dict):
                for k, v in data["packages"].items():
                    if not k or not isinstance(v, dict):
                        continue
                    name = k.split("node_modules/")[-1]
                    ver = v.get("version", "")
                    if name and ver:
                        pkgs.add(f"{name}@{ver}")
            elif isinstance(data.get("dependencies"), dict):
                def walk(d: dict[str, Any]) -> None:
                    for name, v in d.items():
                        if isinstance(v, dict):
                            ver = v.get("version", "")
                            if ver:
                                pkgs.add(f"{name}@{ver}")
                            if isinstance(v.get("dependencies"), dict):
                                walk(v["dependencies"])
                walk(data["dependencies"])
        elif lock_name == "yarn.lock":
            cur_names: list[str] = []
            for line in text.splitlines():
                if not line or line.startswith("#"):
                    continue
                if not line.startswith(" ") and line.endswith(":"):
                    header = line[:-1].strip().strip('"')
                    first = header.split(",")[0].strip().strip('"')
                    m = re.match(r"^(@?[^@]+)@", first)
                    cur_names = [m.group(1)] if m else []
                elif cur_names and ("version " in line or "version:" in line):
                    m = re.search(r'version[:\s]+"?([^"\s]+)"?', line)
                    if m:
                        for n in cur_names:
                            pkgs.add(f"{n}@{m.group(1)}")
                        cur_names = []
        elif lock_name == "pnpm-lock.yaml":
            in_pkgs = False
            for line in text.splitlines():
                if line.startswith("packages:"):
                    in_pkgs = True
                    continue
                if in_pkgs:
                    if line and not line.startswith(" "):
                        in_pkgs = False
                        continue
                    m = re.match(r"^\s{2,4}'?/?(@?[^@:\s(]+@[^:\s(']+)", line)
                    if m:
                        pkgs.add(m.group(1))
    except Exception:
        pass
    return frozenset(pkgs)


def parse_manifest(pkg_raw: bytes | None, file_oids: dict[str, str]) -> dict[str, Any]:
    if not pkg_raw:
        return {
            "manifest_hash": "",
            "lifecycle_hash": "",
            "local_deps_hash": "",
            "dep_specs": frozenset(),
            "has_workspaces": False,
            "has_build_script": False,
        }
    try:
        data = json.loads(pkg_raw.decode("utf-8", errors="replace"))
    except Exception:
        data = {}

    scripts = data.get("scripts") if isinstance(data.get("scripts"), dict) else {}
    lifecycle = {k: scripts[k] for k in ("preinstall", "install", "postinstall", "prepare", "prepack") if k in scripts}
    # Use git blob OIDs directly for any local scripts referenced in lifecycle hooks (zero extra fetches!)
    lifecycle_oids: dict[str, str] = {}
    for _, cmd in sorted(lifecycle.items()):
        for tok in re.findall(r"[\w./-]+\.(?:js|cjs|mjs|ts|sh|py)", str(cmd)):
            rel = tok.lstrip("./")
            if rel in file_oids:
                lifecycle_oids[rel] = file_oids[rel]

    dep_fields = {}
    dep_specs: set[str] = set()
    local_deps: dict[str, str] = {}
    for sec in ("dependencies", "devDependencies", "optionalDependencies", "peerDependencies", "overrides", "resolutions"):
        d = data.get(sec)
        if isinstance(d, dict):
            dep_fields[sec] = d
            for name, spec in d.items():
                s = str(spec)
                dep_specs.add(f"{name}@{s}")
                if s.startswith(("file:", "link:", "workspace:", "portal:")):
                    local_deps[f"{sec}:{name}"] = s

    workspaces = data.get("workspaces")
    manifest_norm = json.dumps(
        {"deps": dep_fields, "engines": data.get("engines"), "packageManager": data.get("packageManager"), "workspaces": workspaces},
        sort_keys=True,
    ).encode("utf-8")
    lifecycle_norm = json.dumps({"scripts": lifecycle, "blob_oids": lifecycle_oids}, sort_keys=True).encode("utf-8")
    local_norm = json.dumps({"workspaces": workspaces, "local_deps": local_deps}, sort_keys=True).encode("utf-8")
    return {
        "manifest_hash": sha256_bytes(manifest_norm),
        "lifecycle_hash": sha256_bytes(lifecycle_norm),
        "local_deps_hash": sha256_bytes(local_norm),
        "dep_specs": frozenset(dep_specs),
        "has_workspaces": bool(workspaces),
        "has_build_script": any(k in scripts for k in ("build", "compile", "dist", "tsc")),
    }


def audit_repo_commits(repo: str, all_task_commits: list[str], max_unique_sample: int = 80) -> dict[str, Any]:
    t0 = time.time()
    repo_dir = ensure_blobless_clone(repo)
    if repo_dir is None:
        return {"repo": repo, "error": "clone_failed"}

    uniq_commits = list(dict.fromkeys(all_task_commits))
    # Batch get commit timestamps in ONE git call
    res = subprocess.run(
        ["git", "-C", str(repo_dir), "log", "--no-walk", "--format=%H %ct"] + uniq_commits,
        capture_output=True,
        text=True,
        timeout=60,
    )
    valid_commits: list[tuple[int, str]] = []
    seen_valid: set[str] = set()
    if res.returncode == 0:
        for ln in res.stdout.splitlines():
            parts = ln.strip().split()
            if len(parts) == 2 and parts[0] not in seen_valid:
                seen_valid.add(parts[0])
                valid_commits.append((int(parts[1]), parts[0]))
    if not valid_commits:
        # Fallback per-commit check if some SHAs don't exist
        for sha in uniq_commits:
            r = run_git(repo_dir, ["show", "-s", "--format=%ct", sha], timeout=15)
            if r.returncode == 0:
                valid_commits.append((int(r.stdout.decode().strip().splitlines()[0]), sha))

    valid_commits.sort(key=lambda x: x[0])
    total_valid_unique = len(valid_commits)
    if len(valid_commits) > max_unique_sample:
        step = len(valid_commits) / max_unique_sample
        sampled = [valid_commits[int(i * step)] for i in range(max_unique_sample)]
    else:
        sampled = valid_commits

    # Step 1: Collect file OID maps for all sampled commits (no blob downloads!)
    commit_trees: list[tuple[int, str, dict[str, str]]] = []
    oids_to_fetch: set[str] = set()
    for ts, sha in sampled:
        foids = git_ls_tree_oids(repo_dir, sha)
        if not foids:
            continue
        commit_trees.append((ts, sha, foids))
        if "package.json" in foids:
            oids_to_fetch.add(foids["package.json"])
        for lc in LOCK_CANDIDATES:
            if lc in foids:
                oids_to_fetch.add(foids[lc])
                break

    # Step 2: Fetch ONLY unique root package.json + root lockfile blobs in ONE batch!
    print(f"[fetch blobs] {repo}: commits={len(commit_trees)}, unique_root_blobs={len(oids_to_fetch)}", flush=True)
    blob_cache = git_batch_read_blobs(repo_dir, list(oids_to_fetch))
    # Parse each unique lockfile OID only ONCE
    lock_pkgs_cache: dict[tuple[str, str], frozenset[str]] = {}

    commit_records: list[dict[str, Any]] = []
    for ts, sha, foids in commit_trees:
        root_lock_name = None
        root_lock_oid = ""
        for lc in LOCK_CANDIDATES:
            if lc in foids:
                root_lock_name = lc
                root_lock_oid = foids[lc]
                break

        # pm configs hash directly from git blob OIDs (exact content hash without fetching!)
        pm_cfg_oids = {cfg: foids[cfg] for cfg in PM_CFG_CANDIDATES if cfg in foids}
        pm_configs_hash = sha256_bytes(json.dumps(pm_cfg_oids, sort_keys=True).encode())

        pkg_raw = blob_cache.get(foids.get("package.json", ""))
        root_sig = parse_manifest(pkg_raw, foids)

        # Sub-roots: use git blob OIDs of (sub/package.json, sub/lockfile) directly — 0 network fetches!
        sub_roots: dict[str, str] = {}
        for fpath, foid in foids.items():
            if fpath == "package.json" or not fpath.endswith("/package.json"):
                continue
            parts = fpath.split("/")
            if len(parts) > 3:
                continue
            if any(x in parts[:-1] for x in ("test", "tests", "__tests__", "fixtures", "fixture", "examples", "example", "benchmark", "docs")):
                continue
            sdir = "/".join(parts[:-1])
            slock_oid = ""
            for lc in LOCK_CANDIDATES:
                if f"{sdir}/{lc}" in foids:
                    slock_oid = foids[f"{sdir}/{lc}"]
                    break
            sub_roots[sdir] = f"{foid}:{slock_oid}:{pm_configs_hash[:12]}"

        if root_lock_name and root_lock_oid in blob_cache:
            ckey = (root_lock_name, root_lock_oid)
            if ckey not in lock_pkgs_cache:
                lock_pkgs_cache[ckey] = parse_lockfile_packages(root_lock_name, blob_cache[root_lock_oid])
            pkgs = lock_pkgs_cache[ckey]
        else:
            pkgs = root_sig["dep_specs"]

        full_closure_key = sha256_bytes(
            "|".join(
                [
                    root_lock_name or "nolock",
                    root_lock_oid,
                    root_sig["manifest_hash"],
                    pm_configs_hash,
                    root_sig["lifecycle_hash"],
                    root_sig["local_deps_hash"],
                ]
            ).encode()
        )[:24]
        lock_only_key = root_lock_oid[:24] if root_lock_oid else root_sig["manifest_hash"][:24]

        commit_records.append(
            {
                "commit": sha,
                "ts": ts,
                "lockfile": root_lock_name,
                "n_packages": len(pkgs),
                "pkgs": pkgs,
                "full_closure_key": full_closure_key,
                "lock_only_key": lock_only_key,
                "pm_configs_hash": pm_configs_hash,
                "lifecycle_hash": root_sig["lifecycle_hash"],
                "local_deps_hash": root_sig["local_deps_hash"],
                "has_workspaces": root_sig["has_workspaces"],
                "has_build_script": root_sig["has_build_script"],
                "sub_roots": sub_roots,
            }
        )

    if not commit_records:
        return {"repo": repo, "error": "no_valid_commits"}

    seen_full: set[str] = set()
    seen_lock: set[str] = set()
    exact_hits_unique = 0
    lock_only_hits_unique = 0
    miss_jaccards_all: list[float] = []
    miss_jaccards_safe: list[float] = []
    safe_incremental_eligible = 0
    safe_incremental_j35 = 0
    safe_incremental_j70 = 0
    safe_incremental_j90 = 0
    misses_with_prior = 0
    guard_blocks = Counter()
    seen_sub_roots: dict[str, set[str]] = defaultdict(set)
    sub_root_total_after_first = 0
    sub_root_exact_hits = 0

    prior_recs: list[dict[str, Any]] = []
    for idx, rec in enumerate(commit_records):
        fk = rec["full_closure_key"]
        lk = rec["lock_only_key"]
        if lk in seen_lock:
            lock_only_hits_unique += 1
        seen_lock.add(lk)

        if fk in seen_full:
            exact_hits_unique += 1
        else:
            seen_full.add(fk)
            if prior_recs:
                misses_with_prior += 1
                best_j_any = 0.0
                best_j_safe = -1.0
                any_safe = False
                fail_reason = None
                p_cur = rec["pkgs"]
                for prev in prior_recs:
                    p_prev = prev["pkgs"]
                    union = len(p_cur | p_prev)
                    j = (len(p_cur & p_prev) / union) if union else 1.0
                    if j > best_j_any:
                        best_j_any = j
                    same_cfg = rec["pm_configs_hash"] == prev["pm_configs_hash"]
                    same_lc = rec["lifecycle_hash"] == prev["lifecycle_hash"]
                    same_loc = rec["local_deps_hash"] == prev["local_deps_hash"]
                    if same_cfg and same_lc and same_loc:
                        any_safe = True
                        if j > best_j_safe:
                            best_j_safe = j
                    elif fail_reason is None:
                        rs = []
                        if not same_cfg:
                            rs.append("pm_cfg")
                        if not same_lc:
                            rs.append("lifecycle")
                        if not same_loc:
                            rs.append("local_deps")
                        fail_reason = "+".join(rs)
                miss_jaccards_all.append(best_j_any)
                if any_safe and best_j_safe >= 0:
                    safe_incremental_eligible += 1
                    miss_jaccards_safe.append(best_j_safe)
                    if best_j_safe >= 0.35:
                        safe_incremental_j35 += 1
                    if best_j_safe >= 0.70:
                        safe_incremental_j70 += 1
                    if best_j_safe >= 0.90:
                        safe_incremental_j90 += 1
                elif fail_reason:
                    guard_blocks[fail_reason] += 1

        for sdir, skey in rec["sub_roots"].items():
            if idx > 0 and sdir in seen_sub_roots:
                sub_root_total_after_first += 1
                if skey in seen_sub_roots[sdir]:
                    sub_root_exact_hits += 1
            seen_sub_roots[sdir].add(skey)
        prior_recs.append(rec)

    def summarize_dist(vals: list[float]) -> dict[str, Any]:
        if not vals:
            return {}
        s = sorted(vals)
        n = len(s)
        return {
            "count": n,
            "min": round(s[0], 4),
            "p25": round(s[int(0.25 * (n - 1))], 4),
            "median": round(s[int(0.50 * (n - 1))], 4),
            "mean": round(sum(s) / n, 4),
            "p75": round(s[int(0.75 * (n - 1))], 4),
            "max": round(s[-1], 4),
        }

    rec_by_sha = {r["commit"]: r for r in commit_records}
    task_seen_full: set[str] = set()
    task_total_sampled = 0
    task_exact_hits = 0
    for sha in all_task_commits:
        if sha not in rec_by_sha:
            continue
        task_total_sampled += 1
        fk = rec_by_sha[sha]["full_closure_key"]
        if fk in task_seen_full:
            task_exact_hits += 1
        else:
            task_seen_full.add(fk)

    n_sampled = len(commit_records)
    lock_types = Counter(r["lockfile"] or "none" for r in commit_records)
    pkg_counts = [r["n_packages"] for r in commit_records]

    summary = {
        "repo": repo,
        "audit_s": round(time.time() - t0, 2),
        "total_tasks": len(all_task_commits),
        "total_unique_commits_in_dataset": len(uniq_commits),
        "valid_unique_commits_in_git": total_valid_unique,
        "sampled_unique_commits": n_sampled,
        "unique_full_closures": len(seen_full),
        "unique_lock_only": len(seen_lock),
        "unique_commit_exact_dep_root_hit_rate": round(exact_hits_unique / max(1, n_sampled - 1), 4) if n_sampled > 1 else 0.0,
        "unique_commit_lock_only_hit_rate": round(lock_only_hits_unique / max(1, n_sampled - 1), 4) if n_sampled > 1 else 0.0,
        "task_level_exact_hit_rate": round(task_exact_hits / max(1, task_total_sampled - 1), 4) if task_total_sampled > 1 else 0.0,
        "misses_with_prior": misses_with_prior,
        "safe_incremental_eligible_rate": round(safe_incremental_eligible / max(1, misses_with_prior), 4),
        "safe_incremental_j35_rate": round(safe_incremental_j35 / max(1, misses_with_prior), 4),
        "safe_incremental_j70_rate": round(safe_incremental_j70 / max(1, misses_with_prior), 4),
        "safe_incremental_j90_rate": round(safe_incremental_j90 / max(1, misses_with_prior), 4),
        "miss_jaccard_all_dist": summarize_dist(miss_jaccards_all),
        "miss_jaccard_safe_dist": summarize_dist(miss_jaccards_safe),
        "guard_blocks": dict(guard_blocks),
        "avg_sub_roots_per_commit": round(sum(len(r["sub_roots"]) for r in commit_records) / n_sampled, 2),
        "sub_root_exact_hit_rate": round(sub_root_exact_hits / max(1, sub_root_total_after_first), 4) if sub_root_total_after_first else None,
        "sub_root_eval_count": sub_root_total_after_first,
        "lockfile_types": dict(lock_types),
        "median_packages": sorted(pkg_counts)[len(pkg_counts) // 2],
        "max_packages": max(pkg_counts),
        "has_workspaces_frac": round(sum(1 for r in commit_records if r["has_workspaces"]) / n_sampled, 3),
        "has_build_script_frac": round(sum(1 for r in commit_records if r["has_build_script"]) / n_sampled, 3),
        "sample_commits_detail": [
            {
                "commit": r["commit"],
                "ts": r["ts"],
                "lockfile": r["lockfile"],
                "n_packages": r["n_packages"],
                "full_closure_key": r["full_closure_key"],
                "n_sub_roots": len(r["sub_roots"]),
            }
            for r in commit_records[:30]
        ],
    }
    print(
        f"[AUDIT] {repo} ({summary['audit_s']}s): sampled={n_sampled}, uniq_closures={len(seen_full)}, "
        f"exact_hit={summary['unique_commit_exact_dep_root_hit_rate']*100:.1f}%, "
        f"miss_safe_j35={summary['safe_incremental_j35_rate']*100:.1f}%, "
        f"median_J={summary['miss_jaccard_safe_dist'].get('median', 'N/A')}, "
        f"sub_roots={summary['avg_sub_roots_per_commit']} (hit={summary['sub_root_exact_hit_rate']}), "
        f"locks={dict(lock_types)}",
        flush=True,
    )
    return summary


def main() -> None:
    t0 = time.time()
    msb_paths, spb_path = ensure_datasets()
    msb = parse_msb(msb_paths)
    spb = parse_spb(spb_path)

    audit_targets: dict[str, list[str]] = {}
    for repo, info in msb.items():
        if info["n_unique_commits"] >= 3:
            audit_targets[repo] = info["all_task_commits"]
    for repo, info in spb["repos"].items():
        if info["n_unique_commits"] >= 3:
            if repo not in audit_targets or len(info["all_task_commits"]) > len(audit_targets[repo]):
                audit_targets[repo] = info["all_task_commits"]

    print(f"[Stage 0A Fast] Auditing {len(audit_targets)} multi-commit JS/TS repos...", flush=True)
    audits: dict[str, Any] = {}
    for repo, commits in sorted(audit_targets.items(), key=lambda kv: -len(set(kv[1]))):
        audits[repo] = audit_repo_commits(repo, commits, max_unique_sample=80)

    valid_audits = [a for a in audits.values() if "error" not in a]
    total_sampled_transitions = sum(max(0, a["sampled_unique_commits"] - 1) for a in valid_audits)
    total_exact_hits = sum(
        int(round(a["unique_commit_exact_dep_root_hit_rate"] * max(0, a["sampled_unique_commits"] - 1)))
        for a in valid_audits
    )
    total_misses = sum(a["misses_with_prior"] for a in valid_audits)
    total_safe_j35 = sum(int(round(a["safe_incremental_j35_rate"] * a["misses_with_prior"])) for a in valid_audits)
    total_safe_j70 = sum(int(round(a["safe_incremental_j70_rate"] * a["misses_with_prior"])) for a in valid_audits)
    total_safe_j90 = sum(int(round(a["safe_incremental_j90_rate"] * a["misses_with_prior"])) for a in valid_audits)

    output = {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "elapsed_s": round(time.time() - t0, 2),
        "multi_swe_bench_summary": {
            repo: {k: v for k, v in info.items() if k not in ("commits", "all_task_commits")}
            for repo, info in msb.items()
        },
        "swe_polybench_lang_counts": spb["lang_counts"],
        "swe_polybench_js_ts_summary": {
            repo: {k: v for k, v in info.items() if k not in ("commits", "all_task_commits")}
            for repo, info in spb["repos"].items()
        },
        "global_audit_aggregate": {
            "n_repos_audited": len(valid_audits),
            "total_unique_commit_transitions": total_sampled_transitions,
            "total_exact_dep_root_hits": total_exact_hits,
            "overall_exact_dep_root_hit_rate": round(total_exact_hits / max(1, total_sampled_transitions), 4),
            "total_dep_root_misses_with_prior": total_misses,
            "overall_miss_safe_j35_rate": round(total_safe_j35 / max(1, total_misses), 4),
            "overall_miss_safe_j70_rate": round(total_safe_j70 / max(1, total_misses), 4),
            "overall_miss_safe_j90_rate": round(total_safe_j90 / max(1, total_misses), 4),
        },
        "repo_audits": audits,
    }
    RESULT_JSON.parent.mkdir(parents=True, exist_ok=True)
    RESULT_JSON.write_text(json.dumps(output, indent=2), encoding="utf-8")
    print(f"\n[DONE] Saved Stage 0A audit to {RESULT_JSON} in {output['elapsed_s']}s", flush=True)
    print(json.dumps(output["global_audit_aggregate"], indent=2), flush=True)


if __name__ == "__main__":
    main()
