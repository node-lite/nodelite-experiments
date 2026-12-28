#!/usr/bin/env python3
"""Local regression checks for the NodeLite V3 Rev. 2 experiment plan (from GPT review)."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
import tempfile

sys.dont_write_bytecode = True
MIB = 1024 * 1024


def write_json(path, data):
    path.write_text(json.dumps(data, sort_keys=True), encoding="utf-8")


def budget_case(root, policy, cap_mib, artifact_mib):
    from nodelite_v3.config import NodeLiteConfig
    from nodelite_v3.engine import NodeLiteEngine
    from nodelite_v3.models import BudgetExceededError, NodeKind, TaskRequest
    from nodelite_v3.storage_meter import measure_dir_usage

    src = root / "src"
    src.mkdir()
    write_json(src / "package.json", {"name": "pair", "version": "1.0.0",
                                     "scripts": {"build": "echo placeholder"}})
    cfg = NodeLiteConfig(
        root / "store", cap_mib * MIB, backend_mode="mock",
        fg_concurrency=1, bg_workers=2, enable_p2=True, enable_rg_exact=True,
        enable_rg_incremental=True, enable_costdb_parent_select=True,
        enable_costdb_dispatch=False, eviction_policy=policy,
        space_wait_timeout_s=2.0,
    )
    allocations = {}

    def builder(spec, work, *_):
        target = work / "layer"
        target.mkdir()
        n = 24 if spec.kind == NodeKind.DEP_ROOT else artifact_mib
        with (target / (spec.kind.name + ".bin")).open("wb") as fp:
            for _i in range(n):
                fp.write(b"Z" * MIB)
            fp.flush()
            os.fsync(fp.fileno())
        allocations[spec.kind.name] = measure_dir_usage(target).allocated_bytes
        return target, True

    engine = NodeLiteEngine(cfg, custom_builder=builder)
    profile = {
        "owner": "demo", "repo": "pair", "commit": "c1", "profile_id": "demo/pair@c1",
        "package_manager": "npm", "roots": [{"dependency_root": ".",
        "install_commands": ["npm install"], "build_commands": ["npm run build"]}],
    }
    rc, outcome = None, "unknown"
    try:
        plan = engine.resolve_profile(profile, src)
        task = TaskRequest(task_id="one", plan=plan,
                           test_cmd="test -f node_modules/DEP_ROOT.bin && test -f BUILD_ARTIFACT.bin")
        try:
            stream = engine.run_task_stream([task], window_size=16)
            rc = stream["records"][0]["exec_out"]["rc"]
            outcome = "completed" if rc == 0 else "test_failed"
        except BudgetExceededError:
            outcome = "budget_rejected"
    finally:
        engine.close()
    cap = cfg.cache_budget_bytes
    ledger = engine.p2.ledger
    ready = engine.rg.total_allocated_bytes()
    peak = ledger.peak_committed_bytes
    reserved = ledger.total_reserved_bytes()
    pins = engine.rg.total_active_pins()
    published = measure_dir_usage(cfg.store_root / "layers").allocated_bytes
    infeasible = (24 + artifact_mib) > cap_mib
    expected = "budget_rejected" if infeasible else "completed"
    valid = (max(peak, ready, published) <= cap and pins == 0 and reserved == 0
             and outcome == expected)
    return dict(check="hard_budget", policy=policy, cap_bytes=cap,
                requested_mib=[24, artifact_mib], written_bytes=allocations,
                peak_ledger_bytes=peak, ready_bytes=ready, layers_bytes=published,
                reserved_bytes=reserved, pins=pins, rc=rc, outcome=outcome,
                expected=expected, passed=valid)


def workspace_case(root, use_yaml):
    from nodelite_v3.config import NodeLiteConfig
    from nodelite_v3.fingerprinting import build_profile_specs
    from nodelite_v3.models import NodeKind

    src = root / "src"
    sub = src / "packages" / "shared"
    sub.mkdir(parents=True)
    manifest = {"name": "example", "private": True, "packageManager": "pnpm@8.4.0"}
    if use_yaml:
        (src / "pnpm-workspace.yaml").write_text("packages:\n  - 'packages/*'\n", encoding="utf-8")
    else:
        manifest["workspaces"] = ["packages/*"]
    write_json(src / "package.json", manifest)
    cfg = NodeLiteConfig(root / "store", 64 * MIB, backend_mode="mock",
                         enable_rg_exact=True, enable_costdb_dispatch=False)
    profile = {
        "owner": "demo", "repo": "ws", "commit": "c1", "profile_id": "demo/ws@c1",
        "package_manager": "pnpm", "roots": [{"dependency_root": ".",
        "install_commands": ["pnpm install"], "build_commands": ["pnpm run build"]}],
    }

    def keys():
        specs = build_profile_specs(profile, src, cfg)[1]
        dep = next(s for s in specs if s.kind == NodeKind.DEP_ROOT)
        art = next(s for s in specs if s.kind == NodeKind.BUILD_ARTIFACT)
        return dep.local_deps_hash, dep.node_id, art.node_id

    child = {"name": "@demo/shared", "version": "1.0.0", "dependencies": {"x": "1.0.0"}}
    write_json(sub / "package.json", child)
    original = keys()
    child["dependencies"]["x"] = "2.0.0"
    write_json(sub / "package.json", child)
    changed = keys()
    (src / "README.md").write_text("documentation only\n", encoding="utf-8")
    control = keys()
    changes = [a != b for a, b in zip(original, changed)]
    stable_dep = changed[:2] == control[:2]
    return dict(check="pnpm_yaml" if use_yaml else "package_json_workspaces_control",
                local_deps_hash_changed=changes[0], dep_root_changed=changes[1],
                artifact_changed=changes[2], readme_keeps_dep_root=stable_dep,
                passed=all(changes) and stable_dep)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repo", type=Path)
    args = parser.parse_args()
    base = args.repo.resolve()
    if (base / "v3" / "nodelite_v3").is_dir():
        base = base / "v3"
    if not (base / "nodelite_v3" / "engine.py").is_file():
        parser.error("Expected the repository root or v3/ with nodelite_v3/engine.py")
    sys.path.insert(0, str(base))
    checks = [(budget_case, (p, 64, 48)) for p in ("f11_e", "gdsf", "lru")]
    checks += [(budget_case, ("f11_e", 64, 32)), (budget_case, ("f11_e", 96, 48)),
               (workspace_case, (True,)), (workspace_case, (False,))]
    failures = 0
    for check, values in checks:
        with tempfile.TemporaryDirectory(prefix="nodelite-review-") as d:
            try:
                result = check(Path(d), *values)
            except Exception as exc:
                result = dict(check=check.__name__, args=values, passed=False,
                              error=type(exc).__name__, detail=str(exc)[:360])
        failures += int(not result["passed"])
        print(json.dumps(result, sort_keys=True), flush=True)
    print(json.dumps({"total": len(checks), "failed": failures, "passed": len(checks)-failures}))
    return int(failures > 0)


if __name__ == "__main__":
    sys.exit(main())
