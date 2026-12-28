#!/usr/bin/env python3
"""ICML 2027 Exp. 1 Table 1B-Static: True Physical Block Allocation Rescan (st_blocks * 512).

Replaces historical `du -sb` apparent-size numbers with exact unique-inode physical allocation
using `storage_meter.measure_dir_usage()` / `measure_paths_usage()`, strictly excluding
`rollouts/`, `pm_cache/`, and `costdb.sqlite`.
"""

from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

sys.path.insert(0, "/data/nodelite/work_icml2027/v3")

from nodelite_v3.storage_meter import measure_dir_usage, measure_paths_usage

ROOT = Path("/data/nodelite")
FROZEN_DIR = ROOT / "icml2027_frozen"
OUT_JSON = ROOT / "results/icml2027_final/exp1_static_storage.json"


def get_docker_root() -> Path:
    r = subprocess.run(["docker", "info", "--format", "{{.DockerRootDir}}"], capture_output=True, text=True)
    return Path(r.stdout.strip()) if r.returncode == 0 and r.stdout.strip() else Path("/var/lib/docker")


def main() -> None:
    OUT_JSON.parent.mkdir(parents=True, exist_ok=True)
    docker_root = get_docker_root()
    rows: list[dict[str, Any]] = []

    # 1. Rescan SWE-smith 64-repo physical block allocation (replaces legacy du -sb numbers!)
    exp1_64 = ROOT / "exp1_64"
    views_64 = ROOT / "views"
    src_64 = ROOT / "sources"
    tc_dir = ROOT / "toolchain"
    if views_64.is_dir() or exp1_64.is_dir():
        u_tc = measure_dir_usage(tc_dir)
        u_src = measure_dir_usage(src_64) if src_64.is_dir() else None
        u_views = measure_dir_usage(views_64) if views_64.is_dir() else None
        u_exp1 = measure_dir_usage(exp1_64) if exp1_64.is_dir() else None
        rows.append(
            {
                "workload": "SWE-smith JS/TS (64 repos) host scan",
                "toolchain_allocated_gb": round(u_tc.allocated_bytes / 1e9, 4),
                "toolchain_logical_gb": round(u_tc.logical_bytes / 1e9, 4),
                "sources_allocated_gb": round(u_src.allocated_bytes / 1e9, 4) if u_src else None,
                "views_allocated_gb": round(u_views.allocated_bytes / 1e9, 4) if u_views else None,
                "exp1_64_allocated_gb": round(u_exp1.allocated_bytes / 1e9, 4) if u_exp1 else None,
                "docker_root": str(docker_root),
                "docker_overlay2_allocated_gb": round(measure_dir_usage(docker_root / "overlay2").allocated_bytes / 1e9, 4)
                if (docker_root / "overlay2").is_dir()
                else None,
            }
        )

    # 2. Frozen tri-language working sets (exact allocated_bytes from manifest.json + source/toolchain)
    manifest_p = FROZEN_DIR / "manifest.json"
    if manifest_p.is_file():
        manifest = json.loads(manifest_p.read_text())
        for eco, cat_key, n_tasks in (("js", "js", 87), ("python", "python", 24), ("cpp", "cpp", 24)):
            if eco not in manifest.get("budgets_by_ecosystem", {}):
                continue
            binfo = manifest["budgets_by_ecosystem"][eco]
            cat = json.loads(Path(manifest["catalogs"][cat_key]).read_text())["profiles"]
            src_paths = [Path(p["source_dir"]) for p in cat if Path(p["source_dir"]).is_dir()]
            src_usage = measure_paths_usage(src_paths)
            tc_sub = {
                "js": [tc_dir / "node", tc_dir / "pm"],
                "python": [tc_dir / "python"],
                "cpp": [],
            }[eco]
            tc_usage = measure_paths_usage([p for p in tc_sub if p.exists()])
            for method, env_b in (("B7 (Whole-Tree)", binfo["b7_ws_bytes"]), ("NodeLite V3 (RG DAG)", binfo["rg_ws_bytes"])):
                tot = src_usage.allocated_bytes + tc_usage.allocated_bytes + env_b
                rows.append(
                    {
                        "workload": f"Wmulti-{eco}",
                        "method": method,
                        "profiles": len(cat),
                        "tasks": n_tasks,
                        "source_allocated_gb": round(src_usage.allocated_bytes / 1e9, 4),
                        "toolchain_allocated_gb": round(tc_usage.allocated_bytes / 1e9, 4),
                        "env_cache_allocated_gb": round(env_b / 1e9, 4),
                        "total_allocated_gb": round(tot / 1e9, 4),
                        "mb_per_task": round((tot / 1e6) / n_tasks, 2),
                    }
                )

    out = {"generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "rows": rows}
    OUT_JSON.write_text(json.dumps(out, indent=2))
    print(json.dumps(out, indent=2))


if __name__ == "__main__":
    main()
