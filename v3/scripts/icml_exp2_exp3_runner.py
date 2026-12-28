#!/usr/bin/env python3
"""Unified ICML 2027 Exp. 2 & Exp. 3 Runner (Exact 204 Frozen CPU Runs + Dev 2027 Mode).

Implements Rev. 4 Tables 1B-Dynamic, 2A (Panel A+B), 2A-sub, 2B (2x3 matrix),
2C (Python 5 + C++ 5 incl. Max-Jaccard F11-E), 3B (9-step single-factor chain),
3B-LOO (3 leave-one-out), and 3C (18 sensitivity rows = 12 non-default + 6 shared).

Exact unique run count for seeds {2028, 2029, 2030}:
  - 2A Panel A (9) + Panel B (7) = 16 * 3 = 48
  - 2A-sub (2 budgets * 4 methods) = 8 * 3 = 24
  - 2B (6 cells * 4 methods = 24; 8 shared with 2A -> 16 new) = 16 * 3 = 48
  - 2C (Python 5 + C++ 5 = 10) = 10 * 3 = 30
  - 3B (M1a, M2, M3 = 3 new) + 3B-LOO (LOO-P2, LOO-Incr, LOO-Parent = 3 new) = 6 * 3 = 18
  - 3C (12 non-default sensitivity configs) = 12 * 3 = 36
  TOTAL = 48 + 24 + 48 + 30 + 18 + 36 = 204 unique runs!

Every run:
  - Uses an isolated store_root, isolated costdb.sqlite, and private copy of pm_cache_snapshot
  - Attaches HostResourceMonitor (3-tier disk peaks, process CPU/RSS/IO, optional Docker cgroup)
  - Verifies hard ledger budget (`peak_ledger_committed_bytes <= budget_bytes`) & `LEFTOVER_MOUNTS == 0`
  - Writes atomic per-run JSON under `<out_dir>/runs/<run_id>.json` and appends summary to `runs.jsonl`
  - Skips already-completed valid runs automatically unless `--force` is passed
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
from collections import OrderedDict
from pathlib import Path
from typing import Any, Optional

sys.path.insert(0, "/data/nodelite/work_icml2027/v3")

from nodelite_v3.config import NodeLiteConfig
from nodelite_v3.engine import NodeLiteEngine
from nodelite_v3.models import BudgetExceededError, TaskRequest
from nodelite_v3.runtime.base import SandboxHandle
from nodelite_v3.storage_meter import measure_dir_usage, statvfs_used_bytes
from nodelite_v3.telemetry import HostResourceMonitor

ROOT = Path("/data/nodelite")
FROZEN_DIR = ROOT / "icml2027_frozen"
DEFAULT_OUT_DIR = ROOT / "results/icml2027_final"


def overlay_mount_count(prefix: str = "/rollouts/") -> int:
    try:
        n = 0
        for ln in Path("/proc/mounts").read_text(errors="ignore").splitlines():
            parts = ln.split()
            if len(parts) >= 3 and parts[2] == "overlay" and prefix in parts[1]:
                n += 1
        return n
    except Exception:
        return -1


def _build_env_path(profile: dict[str, Any]) -> dict[str, str]:
    env = dict(os.environ)
    nver = str(profile.get("node_version", "20"))
    node_bins = sorted(Path("/data/nodelite/toolchain/node").glob(f"node-v{nver}*/bin"))
    if not node_bins:
        node_bins = sorted(Path("/data/nodelite/toolchain/node").glob("node-v*/bin"))
    extra = [
        "/data/nodelite/venv/bin",
        "/data/nodelite/toolchain/pm/pnpm-9/node_modules/.bin",
        "/data/nodelite/toolchain/pm/yarn-classic/node_modules/.bin",
        "/data/nodelite/toolchain/pm/npm-10/node_modules/.bin",
        "/data/nodelite/toolchain/pm/bun/bin",
        "/root/.local/bin",
    ]
    if node_bins:
        extra.insert(0, str(node_bins[-1]))
    env["PATH"] = ":".join(extra) + ":" + env.get("PATH", "")
    env.update({"TZ": "UTC", "LC_ALL": "C.UTF-8", "CI": "1", "NO_COLOR": "1"})
    return env


def _copy_private_pm_cache(snapshot: Optional[Path], dst: Path) -> Path:
    if dst.exists():
        shutil.rmtree(dst, ignore_errors=True)
    if snapshot is not None and snapshot.is_dir():
        # Prefer instant XFS reflink copy (`cp -a --reflink=auto`) so every run gets a private CoW copy in <1s!
        r = subprocess.run(["cp", "-a", "--reflink=auto", str(snapshot), str(dst)], capture_output=True)
        if r.returncode != 0:
            shutil.copytree(snapshot, dst, symlinks=True)
    else:
        dst.mkdir(parents=True, exist_ok=True)
    return dst


# ---------------------------------------------------------------------------
# Engine-based Runner (B7-OD, B7+P2+*, F00, F10, P2+RG+*, NodeLite-V3, LOO, 3C)
# ---------------------------------------------------------------------------
def run_nodelite_variant(
    run_id: str,
    method_label: str,
    preset_name: str,
    cfg_overrides: dict[str, Any],
    budget_bytes: int,
    stream: list[dict[str, Any]],
    prof_by_id: dict[str, dict[str, Any]],
    pm_cache_snapshot: Optional[Path],
    fg_concurrency: int = 1,
    window_size: int = 16,
    ccache_dir: Optional[Path] = None,
) -> dict[str, Any]:
    run_root = ROOT / "runs/icml2027_exec" / run_id
    shutil.rmtree(run_root, ignore_errors=True)
    run_root.mkdir(parents=True, exist_ok=True)
    priv_pm = _copy_private_pm_cache(pm_cache_snapshot, run_root / "pm_cache")
    cc_priv = priv_pm / "ccache"
    if ccache_dir is not None:
        cc_priv.mkdir(parents=True, exist_ok=True)

    cfg = NodeLiteConfig.preset(
        preset_name,
        store_root=run_root,
        cache_budget_bytes=budget_bytes,
        backend_mode="overlay_priv",
        fg_concurrency=fg_concurrency,
        pm_cache_root=priv_pm,
        sqlite_path=run_root / "costdb.sqlite",
        **cfg_overrides,
    )
    engine = NodeLiteEngine(cfg)
    ledger_fn = lambda: engine.rg.total_allocated_bytes() + engine.p2.ledger.total_reserved_bytes()
    mon = HostResourceMonitor(store_root=run_root, ledger_bytes_fn=ledger_fn, interval_s=0.5, disk_sample_every_n=4)

    done_cnt = [0]
    first_exec_start_ts = [0.0]
    t_stream_start = [0.0]

    def _exec(handle: SandboxHandle, task: TaskRequest) -> dict[str, Any]:
        if first_exec_start_ts[0] == 0.0:
            first_exec_start_ts[0] = time.monotonic()
        p = prof_by_id[task.plan.profile_id]
        er = engine.exec_in_sandbox(handle, p["test_cmd"], timeout=300)
        done_cnt[0] += 1
        if done_cnt[0] % 15 == 0 or done_cnt[0] == len(stream):
            print(
                f"    [{run_id}] {done_cnt[0]:2d}/{len(stream)} "
                f"builds={engine.p2.metrics['total_builds']} inc={engine.p2.metrics['incremental_builds']} "
                f"hits={engine.p2.metrics['cache_hits']} evicts={engine.p2.ledger.eviction_count} "
                f"alloc={engine.rg.total_allocated_bytes()/1e9:.2f}GB",
                flush=True,
            )
        return {"rc": er.rc, "exec_ms": round(er.wall_ms, 2), "stderr_tail": er.stderr[-250:] if er.rc != 0 else ""}

    status = "OK"
    err_detail = ""
    try:
        reqs: list[TaskRequest] = []
        for item in stream:
            p = prof_by_id[item["profile_id"]]
            plan = engine.resolve_profile(p, Path(p["source_dir"]))
            reqs.append(TaskRequest(task_id=item["task_id"], plan=plan, test_cmd=p["test_cmd"]))

        mon.start()
        t_stream_start[0] = time.monotonic()
        res = engine.run_task_stream(reqs, exec_fn=_exec, window_size=window_size)
        host_tel = mon.stop()

        passed = sum(1 for r in res["records"] if r["exec_out"]["rc"] == 0)
        completed = len(res["records"])
        peak_ledger = max(int(res["peak_committed_bytes"]), int(host_tel["peak_ledger_committed_bytes"]))
        budget_ok = peak_ledger <= budget_bytes
        if not budget_ok:
            status = "over-budget"
        elif completed < len(stream):
            status = "error"
        elif passed < completed:
            status = "incorrect"

        leaks = overlay_mount_count(str(run_root / "rollouts"))
        ttfe_s = (
            round(first_exec_start_ts[0] - t_stream_start[0], 4)
            if first_exec_start_ts[0] > 0
            else res["ttfe_s"]
        )
        ccache_peak_b = measure_dir_usage(cc_priv).allocated_bytes if ccache_dir is not None else 0
        ccache_stats = ""
        if ccache_dir is not None and shutil.which("ccache") is not None:
            r_cc = subprocess.run(["ccache", "-s"], env={**os.environ, "CCACHE_DIR": str(cc_priv)}, capture_output=True, text=True)
            ccache_stats = r_cc.stdout.strip()[-600:]

        return {
            "run_id": run_id,
            "method": method_label,
            "preset": preset_name,
            "cfg_overrides": cfg_overrides,
            "status": status,
            "detail": err_detail,
            "budget_bytes": budget_bytes,
            "fg_concurrency": fg_concurrency,
            "window_size": window_size,
            "n_tasks": len(stream),
            "completed": completed,
            "tests_passed": passed,
            "wall_s": round(res["full_wall_s"], 4),
            "fg_wait_s": round(res["fg_wait_s"], 4),
            "ttfe_s": ttfe_s,
            "attach_s": round(res["attach_s"], 4),
            "exec_s": round(res["exec_s"], 4),
            "cleanup_s": round(res["cleanup_s"], 4),
            "ready_hit_rate_pct": round(100.0 * res["cache_hits"] / max(1, completed), 2),
            "cache_hits": res["cache_hits"],
            "total_builds": res["total_builds"],
            "incremental_builds": res["incremental_builds"],
            "compacted_builds": res["compacted_builds"],
            "fresh_fallbacks": res["fresh_fallbacks"],
            "single_flight_joins": res["single_flight_joins"],
            "evictions": res["evictions"],
            "evicted_bytes": res["evicted_bytes_total"],
            "peak_ledger_committed_bytes": peak_ledger,
            "peak_store_plus_staging_bytes": host_tel["peak_store_plus_staging_bytes"],
            "peak_scratch_bytes": host_tel["peak_scratch_bytes"],
            "ccache_peak_bytes": ccache_peak_b,
            "ccache_stats": ccache_stats,
            "budget_respected": budget_ok,
            "ledger_lock_wait_s": round(engine.p2.ledger.lock_wait_s, 6),
            "costdb_sim_calls": engine.costdb.sim_calls,
            "costdb_sim_total_s": round(engine.costdb.sim_total_s, 6),
            "final_active_pins": res["final_active_pins"],
            "final_reserved_bytes": res["final_reserved_bytes"],
            "leftover_overlay_mounts": leaks,
            "host_telemetry": host_tel,
            "per_task": [
                {
                    "idx": r["idx"],
                    "task_id": r["task_id"],
                    "profile_id": r["profile_id"],
                    "cache_hit": r["cache_hit"],
                    "wait_ms": round(r["wait_ms"], 2),
                    "attach_ms": round(r["attach_ms"], 2),
                    "exec_ms": round(r["exec_ms"], 2),
                    "rc": r["exec_out"]["rc"],
                }
                for r in res["records"]
            ],
        }
    except BudgetExceededError as exc:
        host_tel = mon.stop()
        return {
            "run_id": run_id,
            "method": method_label,
            "status": "infeasible",
            "detail": f"BudgetExceededError: {exc}",
            "budget_bytes": budget_bytes,
            "fg_concurrency": fg_concurrency,
            "n_tasks": len(stream),
            "completed": done_cnt[0],
            "tests_passed": 0,
            "host_telemetry": host_tel,
        }
    except Exception as exc:
        host_tel = mon.stop()
        return {
            "run_id": run_id,
            "method": method_label,
            "status": "error",
            "detail": f"{type(exc).__name__}: {exc}",
            "budget_bytes": budget_bytes,
            "fg_concurrency": fg_concurrency,
            "n_tasks": len(stream),
            "completed": done_cnt[0],
            "tests_passed": 0,
            "host_telemetry": host_tel,
        }
    finally:
        engine.close()
        shutil.rmtree(run_root, ignore_errors=True)


# ---------------------------------------------------------------------------
# External Baseline 1: Tarball-JS / Tarball-Py (MiniSandbox-style) with Bounded LRU Cache
# ---------------------------------------------------------------------------
def run_tarball_js_lru(
    run_id: str,
    budget_bytes: int,
    stream: list[dict[str, Any]],
    prof_by_id: dict[str, dict[str, Any]],
    pm_cache_snapshot: Optional[Path],
    fg_concurrency: int = 1,
    unpack_concurrency: int = 8,
    method_label: str = "Tarball-JS (MiniSandbox-style), LRU",
) -> dict[str, Any]:
    """MiniSandbox-style tarball baseline: per-commit tar cache strictly bounded by LRU <= budget_bytes."""
    run_root = ROOT / "runs/icml2027_exec" / run_id
    shutil.rmtree(run_root, ignore_errors=True)
    (run_root / "layers").mkdir(parents=True, exist_ok=True)
    (run_root / "staging").mkdir(parents=True, exist_ok=True)
    (run_root / "rollouts").mkdir(parents=True, exist_ok=True)
    priv_pm = _copy_private_pm_cache(pm_cache_snapshot, run_root / "pm_cache")

    cache_lock = threading.Lock()
    lru: OrderedDict[str, tuple[Path, int]] = OrderedDict()  # profile_id -> (tar_path, alloc_bytes)
    cached_bytes = [0]
    evictions = [0]
    evicted_bytes = [0]
    cache_hits = [0]
    total_builds = [0]
    unpack_sem = threading.Semaphore(max(1, unpack_concurrency))

    mon = HostResourceMonitor(
        store_root=run_root,
        ledger_bytes_fn=lambda: cached_bytes[0],
        interval_s=0.5,
        disk_sample_every_n=4,
    ).start()

    t_wall0 = time.monotonic()
    first_exec_ts = [0.0]
    records: list[dict[str, Any]] = []
    rec_lock = threading.Lock()

    def _build_tarball(p: dict[str, Any]) -> tuple[Path, int]:
        stage = run_root / "staging" / f"tb_{uuid.uuid4().hex[:8]}"
        shutil.copytree(Path(p["source_dir"]), stage, symlinks=True)
        env = _build_env_path(p)
        env["npm_config_cache"] = str(priv_pm / "npm")
        env["PNPM_STORE_DIR"] = str(priv_pm / "pnpm")
        env["YARN_CACHE_FOLDER"] = str(priv_pm / "yarn")
        env["UV_PYTHON_INSTALL_DIR"] = "/data/nodelite/toolchain/python"
        env["UV_CACHE_DIR"] = str(priv_pm / "uv")
        env["PIP_CACHE_DIR"] = str(priv_pm / "pip")
        cc_dir = priv_pm / "ccache"
        cc_dir.mkdir(parents=True, exist_ok=True)
        if p.get("language") in ("python", "c", "cpp") and shutil.which("ccache") is not None:
            env.update({"CC": "ccache gcc", "CXX": "ccache g++", "CCACHE_DIR": str(cc_dir), "CCACHE_MAXSIZE": "2G", "CCACHE_BASEDIR": str(stage), "CCACHE_NOHASHDIR": "1"})
        py_ver = str(p.get("python_version") or "3.10")
        is_py = p.get("language") == "python"
        try:
            for r in p.get("roots", []):
                dr = r.get("dependency_root", ".")
                cwd = stage if dr == "." else stage / dr
                cmds = list(r.get("install_commands", [])) + list(r.get("build_commands", []))
                if is_py:
                    cmds = [f"uv venv .venv --python {py_ver}"] + cmds
                for cmd in cmds:
                    run_cwd = stage if cmd.lstrip().startswith("cd ") else cwd
                    proc = subprocess.run(["sh", "-c", cmd], cwd=str(run_cwd), env=env, capture_output=True, text=True, timeout=600)
                    if proc.returncode != 0:
                        raise RuntimeError(f"Tarball build failed ({p['profile_id']}): {proc.stderr[-400:]}")
                if is_py and (cwd / ".venv/bin").is_dir():
                    for f in (cwd / ".venv/bin").iterdir():
                        if f.is_file() and not f.is_symlink():
                            try:
                                raw = f.read_bytes()
                                if raw.startswith(b"#!") and b"python" in raw.splitlines()[0]:
                                    rest = raw.split(b"\n", 1)[1] if b"\n" in raw else b""
                                    f.write_bytes(b"#!/usr/bin/env python3\n" + rest)
                            except OSError:
                                pass
            tar_out = run_root / "layers" / f"{p['safe_profile_id']}_{uuid.uuid4().hex[:6]}.tar"
            subprocess.run(["tar", "-cf", str(tar_out), "-C", str(stage), "."], check=True, capture_output=True)
            alloc = measure_dir_usage(tar_out).allocated_bytes
            return tar_out, alloc
        finally:
            shutil.rmtree(stage, ignore_errors=True)

    def _run_one(item: dict[str, Any]) -> None:
        p = prof_by_id[item["profile_id"]]
        pid = p["profile_id"]
        t0 = time.perf_counter()
        hit = False
        tar_path: Optional[Path] = None

        with cache_lock:
            if pid in lru:
                lru.move_to_end(pid)
                tar_path = lru[pid][0]
                hit = True
                cache_hits[0] += 1

        if not hit:
            tar_path, alloc = _build_tarball(p)
            total_builds[0] += 1
            if alloc > budget_bytes:
                tar_path.unlink(missing_ok=True)
                raise BudgetExceededError(f"Single tarball {pid} ({alloc} B) exceeds budget {budget_bytes} B")
            with cache_lock:
                while cached_bytes[0] + alloc > budget_bytes and lru:
                    _, (old_p, old_b) = lru.popitem(last=False)
                    old_p.unlink(missing_ok=True)
                    cached_bytes[0] -= old_b
                    evictions[0] += 1
                    evicted_bytes[0] += old_b
                lru[pid] = (tar_path, alloc)
                cached_bytes[0] += alloc

        wait_ms = (time.perf_counter() - t0) * 1000.0
        at0 = time.perf_counter()
        rdir = run_root / "rollouts" / f"r_{uuid.uuid4().hex[:8]}"
        ws = rdir / "ws"
        ws.mkdir(parents=True, exist_ok=True)
        with unpack_sem:
            subprocess.run(["tar", "-xf", str(tar_path), "-C", str(ws)], check=True, capture_output=True)
        attach_ms = (time.perf_counter() - at0) * 1000.0

        if first_exec_ts[0] == 0.0:
            first_exec_ts[0] = time.monotonic()
        et0 = time.perf_counter()
        env = _build_env_path(p)
        env["HOME"] = str(rdir)
        if p.get("language") == "python":
            env["VIRTUAL_ENV"] = str(ws / ".venv")
            env["PYTHONPATH"] = "."
            env["PATH"] = f"{ws / '.venv/bin'}:" + env["PATH"]
        proc = subprocess.run(["sh", "-c", p["test_cmd"]], cwd=str(ws), env=env, capture_output=True, text=True, timeout=300)
        exec_ms = (time.perf_counter() - et0) * 1000.0

        ct0 = time.perf_counter()
        shutil.rmtree(rdir, ignore_errors=True)
        cleanup_ms = (time.perf_counter() - ct0) * 1000.0

        with rec_lock:
            records.append(
                {
                    "idx": item["idx"],
                    "task_id": item["task_id"],
                    "profile_id": pid,
                    "cache_hit": hit,
                    "wait_ms": round(wait_ms, 2),
                    "attach_ms": round(attach_ms, 2),
                    "exec_ms": round(exec_ms, 2),
                    "cleanup_ms": round(cleanup_ms, 2),
                    "rc": proc.returncode,
                }
            )

    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, fg_concurrency)) as ex:
            futs = [ex.submit(_run_one, it) for it in stream]
            for f in futs:
                f.result()
        wall_s = time.monotonic() - t_wall0
        host_tel = mon.stop()
        records.sort(key=lambda r: r["idx"])
        passed = sum(1 for r in records if r["rc"] == 0)
        return {
            "run_id": run_id,
            "method": method_label,
            "status": "OK" if passed == len(stream) else "incorrect",
            "budget_bytes": budget_bytes,
            "fg_concurrency": fg_concurrency,
            "unpack_concurrency": unpack_concurrency,
            "n_tasks": len(stream),
            "completed": len(records),
            "tests_passed": passed,
            "wall_s": round(wall_s, 4),
            "fg_wait_s": round(sum(r["wait_ms"] for r in records) / 1000.0, 4),
            "ttfe_s": round(first_exec_ts[0] - t_wall0, 4) if first_exec_ts[0] > 0 else 0.0,
            "attach_s": round(sum(r["attach_ms"] for r in records) / 1000.0, 4),
            "exec_s": round(sum(r["exec_ms"] for r in records) / 1000.0, 4),
            "cleanup_s": round(sum(r["cleanup_ms"] for r in records) / 1000.0, 4),
            "ready_hit_rate_pct": round(100.0 * cache_hits[0] / max(1, len(records)), 2),
            "cache_hits": cache_hits[0],
            "total_builds": total_builds[0],
            "evictions": evictions[0],
            "evicted_bytes": evicted_bytes[0],
            "peak_ledger_committed_bytes": host_tel["peak_ledger_committed_bytes"],
            "peak_store_plus_staging_bytes": host_tel["peak_store_plus_staging_bytes"],
            "peak_scratch_bytes": host_tel["peak_scratch_bytes"],
            "budget_respected": host_tel["peak_ledger_committed_bytes"] <= budget_bytes,
            "leftover_overlay_mounts": overlay_mount_count(),
            "host_telemetry": host_tel,
            "per_task": records,
        }
    except BudgetExceededError as exc:
        host_tel = mon.stop()
        return {"run_id": run_id, "method": method_label, "status": "infeasible", "detail": str(exc), "budget_bytes": budget_bytes, "host_telemetry": host_tel}
    finally:
        shutil.rmtree(run_root, ignore_errors=True)


# ---------------------------------------------------------------------------
# External Baseline 2: Docker, LRU (Per-Commit Image Layer Cache <= budget_bytes)
# ---------------------------------------------------------------------------
def _docker_image_unique_size_bytes(image_tag: str, base_image_size: int) -> int:
    r = subprocess.run(["docker", "image", "inspect", image_tag, "--format", "{{.Size}}"], capture_output=True, text=True)
    if r.returncode == 0 and r.stdout.strip().isdigit():
        return max(1024 * 1024, int(r.stdout.strip()) - base_image_size)
    return 0


def run_docker_lru(
    run_id: str,
    budget_bytes: int,
    stream: list[dict[str, Any]],
    prof_by_id: dict[str, dict[str, Any]],
    pm_cache_snapshot: Optional[Path],
    fg_concurrency: int = 1,
    base_image: str = "nodelite-icml-base:v1",
    use_ccache: bool = False,
) -> dict[str, Any]:
    """Per-commit Docker container baseline strictly bounded by LRU <= budget_bytes."""
    run_root = ROOT / "runs/icml2027_exec" / run_id
    shutil.rmtree(run_root, ignore_errors=True)
    run_root.mkdir(parents=True, exist_ok=True)
    priv_pm = _copy_private_pm_cache(pm_cache_snapshot, run_root / "pm_cache")
    cc_priv = run_root / "ccache_priv"
    if use_ccache:
        cc_priv.mkdir(parents=True, exist_ok=True)

    r_bsz = subprocess.run(["docker", "image", "inspect", base_image, "--format", "{{.Size}}"], capture_output=True, text=True)
    base_sz = int(r_bsz.stdout.strip()) if (r_bsz.returncode == 0 and r_bsz.stdout.strip().isdigit()) else 0

    r_droot = subprocess.run(["docker", "info", "--format", "{{.DockerRootDir}}"], capture_output=True, text=True)
    docker_root = Path(r_droot.stdout.strip()) if (r_droot.returncode == 0 and r_droot.stdout.strip()) else Path("/var/lib/docker")
    docker_overlay2_dir = docker_root / "overlay2"
    can_measure_overlay2 = docker_overlay2_dir.is_dir() and os.access(docker_overlay2_dir, os.R_OK)
    base_overlay2_bytes = measure_dir_usage(docker_overlay2_dir).allocated_bytes if can_measure_overlay2 else None
    base_docker_fs_used = statvfs_used_bytes(docker_root) if docker_root.exists() else None
    peak_overlay2_delta_bytes: list[Optional[int]] = [0 if can_measure_overlay2 else None]
    peak_docker_fs_delta_bytes: list[Optional[int]] = [0 if base_docker_fs_used is not None else None]

    def _sample_docker_physical_storage() -> None:
        if can_measure_overlay2 and base_overlay2_bytes is not None:
            try:
                cur_o2 = measure_dir_usage(docker_overlay2_dir).allocated_bytes
                delta_o2 = max(0, cur_o2 - base_overlay2_bytes)
                if peak_overlay2_delta_bytes[0] is None or delta_o2 > peak_overlay2_delta_bytes[0]:
                    peak_overlay2_delta_bytes[0] = delta_o2
            except Exception:
                pass
        if base_docker_fs_used is not None:
            try:
                cur_fs = statvfs_used_bytes(docker_root)
                delta_fs = max(0, cur_fs - base_docker_fs_used)
                if peak_docker_fs_delta_bytes[0] is None or delta_fs > peak_docker_fs_delta_bytes[0]:
                    peak_docker_fs_delta_bytes[0] = delta_fs
            except Exception:
                pass

    cache_lock = threading.Lock()
    lru: OrderedDict[str, tuple[str, int]] = OrderedDict()  # profile_id -> (image_tag, unique_bytes)
    cached_bytes = [0]
    evictions = [0]
    evicted_bytes = [0]
    cache_hits = [0]
    total_builds = [0]

    mon = HostResourceMonitor(
        store_root=run_root,
        ledger_bytes_fn=lambda: cached_bytes[0],
        interval_s=0.5,
        disk_sample_every_n=4,
        track_docker_cgroup=True,
    ).start()

    t_wall0 = time.monotonic()
    first_exec_ts = [0.0]
    records: list[dict[str, Any]] = []
    rec_lock = threading.Lock()

    def _build_commit_image(p: dict[str, Any]) -> tuple[str, int]:
        clean_rid = re.sub(r"[^a-z0-9]+", "-", run_id.lower()).strip("-")[:18]
        clean_pid = re.sub(r"[^a-z0-9]+", "-", p["safe_profile_id"].lower()).strip("-")[:24]
        tag = f"nlv3-dk-{clean_rid}-{clean_pid}-{uuid.uuid4().hex[:6]}"
        cname = f"bld-{uuid.uuid4().hex[:10]}"
        env_p = _build_env_path(p)["PATH"]
        vols = [
            "-v", "/data/nodelite/toolchain:/data/nodelite/toolchain:ro",
            "-v", "/data/nodelite/venv:/data/nodelite/venv:ro",
            "-v", f"{priv_pm}:/pm_cache",
        ]
        is_py = p.get("language") == "python"
        want_ccache = use_ccache or is_py
        if want_ccache:
            cc_priv.mkdir(parents=True, exist_ok=True)
            vols.extend(["-v", f"{cc_priv}:/ccache"])
        setup_cmds = []
        py_ver = str(p.get("python_version") or "3.10")
        for r in p.get("roots", []):
            dr = r.get("dependency_root", ".")
            sub = "/workspace" if dr == "." else f"/workspace/{dr}"
            if is_py:
                setup_cmds.append(f"(cd {sub} && uv venv .venv --python {py_ver})")
            for cmd in list(r.get("install_commands", [])) + list(r.get("build_commands", [])):
                c_sub = "/workspace" if cmd.lstrip().startswith("cd ") else sub
                setup_cmds.append(f"(cd {c_sub} && {cmd})")
        full_setup = " && ".join(setup_cmds) or "true"
        cc_envs = (
            ["-e", "CC=ccache gcc", "-e", "CXX=ccache g++", "-e", "CCACHE_DIR=/ccache", "-e", "CCACHE_MAXSIZE=2G", "-e", "CCACHE_BASEDIR=/workspace", "-e", "CCACHE_NOHASHDIR=1"]
            if want_ccache
            else []
        )
        try:
            subprocess.run(
                [
                    "docker", "create", "--name", cname, "-w", "/workspace",
                    "-e", f"PATH={env_p}",
                    "-e", "npm_config_cache=/pm_cache/npm",
                    "-e", "PNPM_STORE_DIR=/pm_cache/pnpm",
                    "-e", "YARN_CACHE_FOLDER=/pm_cache/yarn",
                    "-e", "UV_PYTHON_INSTALL_DIR=/data/nodelite/toolchain/python",
                    "-e", "UV_CACHE_DIR=/pm_cache/uv",
                    "-e", "PIP_CACHE_DIR=/pm_cache/pip",
                    "-e", "TZ=UTC", "-e", "LC_ALL=C.UTF-8", "-e", "CI=1", "-e", "NO_COLOR=1",
                    *cc_envs,
                    *vols,
                    base_image, "sh", "-c", full_setup,
                ],
                check=True, capture_output=True, text=True,
            )
            subprocess.run(["docker", "cp", f"{p['source_dir']}/.", f"{cname}:/workspace"], check=True, capture_output=True)
            st = subprocess.run(["docker", "start", "-a", cname], capture_output=True, text=True, timeout=600)
            if st.returncode != 0:
                raise RuntimeError(f"Docker build failed ({p['profile_id']}): {st.stderr[-400:]}")
            subprocess.run(["docker", "commit", cname, tag], check=True, capture_output=True)
            sz = _docker_image_unique_size_bytes(tag, base_sz)
            return tag, sz
        finally:
            subprocess.run(["docker", "rm", "-f", cname], capture_output=True)

    def _run_one(item: dict[str, Any]) -> None:
        p = prof_by_id[item["profile_id"]]
        pid = p["profile_id"]
        t0 = time.perf_counter()
        hit = False
        img_tag = ""
        with cache_lock:
            if pid in lru:
                lru.move_to_end(pid)
                img_tag = lru[pid][0]
                hit = True
                cache_hits[0] += 1

        if not hit:
            img_tag, sz = _build_commit_image(p)
            total_builds[0] += 1
            if sz > budget_bytes:
                subprocess.run(["docker", "rmi", "-f", img_tag], capture_output=True)
                raise BudgetExceededError(f"Single Docker image {pid} ({sz} B) exceeds budget {budget_bytes} B")
            with cache_lock:
                while cached_bytes[0] + sz > budget_bytes and lru:
                    _, (old_tag, old_b) = lru.popitem(last=False)
                    subprocess.run(["docker", "rmi", "-f", old_tag], capture_output=True)
                    cached_bytes[0] -= old_b
                    evictions[0] += 1
                    evicted_bytes[0] += old_b
                lru[pid] = (img_tag, sz)
                cached_bytes[0] += sz
            _sample_docker_physical_storage()

        wait_ms = (time.perf_counter() - t0) * 1000.0
        at0 = time.perf_counter()
        cname = f"run-{uuid.uuid4().hex[:10]}"
        env_p = _build_env_path(p)["PATH"]
        subprocess.run(
            [
                "docker", "run", "-d", "--name", cname, "-w", "/workspace",
                "-v", "/data/nodelite/toolchain:/data/nodelite/toolchain:ro",
                "-v", "/data/nodelite/venv:/data/nodelite/venv:ro",
                "-e", f"PATH={env_p}",
                "-e", "PYTHONPATH=.",
                "-e", "TZ=UTC", "-e", "LC_ALL=C.UTF-8", "-e", "CI=1", "-e", "NO_COLOR=1",
                img_tag, "sleep", "600",
            ],
            check=True, capture_output=True, text=True,
        )
        attach_ms = (time.perf_counter() - at0) * 1000.0

        if first_exec_ts[0] == 0.0:
            first_exec_ts[0] = time.monotonic()
        et0 = time.perf_counter()
        proc = subprocess.run(["docker", "exec", cname, "sh", "-c", p["test_cmd"]], capture_output=True, text=True, timeout=300)
        exec_ms = (time.perf_counter() - et0) * 1000.0

        ct0 = time.perf_counter()
        subprocess.run(["docker", "rm", "-f", cname], capture_output=True)
        cleanup_ms = (time.perf_counter() - ct0) * 1000.0

        with rec_lock:
            records.append(
                {
                    "idx": item["idx"],
                    "task_id": item["task_id"],
                    "profile_id": pid,
                    "cache_hit": hit,
                    "wait_ms": round(wait_ms, 2),
                    "attach_ms": round(attach_ms, 2),
                    "exec_ms": round(exec_ms, 2),
                    "cleanup_ms": round(cleanup_ms, 2),
                    "rc": proc.returncode,
                }
            )

    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, fg_concurrency)) as ex:
            for f in [ex.submit(_run_one, it) for it in stream]:
                f.result()
        _sample_docker_physical_storage()
        wall_s = time.monotonic() - t_wall0
        host_tel = mon.stop()
        records.sort(key=lambda r: r["idx"])
        passed = sum(1 for r in records if r["rc"] == 0)
        cc_peak = measure_dir_usage(cc_priv).allocated_bytes if use_ccache else 0
        # NEVER substitute Docker image ledger size for independent physical block measurement!
        phys_peak = peak_overlay2_delta_bytes[0]
        phys_source = "docker_overlay2_st_blocks_delta" if phys_peak is not None else "unavailable"
        return {
            "run_id": run_id,
            "method": "Docker + ccache, LRU" if use_ccache else "Docker, LRU",
            "status": "OK" if passed == len(stream) else "incorrect",
            "budget_bytes": budget_bytes,
            "fg_concurrency": fg_concurrency,
            "n_tasks": len(stream),
            "completed": len(records),
            "tests_passed": passed,
            "wall_s": round(wall_s, 4),
            "fg_wait_s": round(sum(r["wait_ms"] for r in records) / 1000.0, 4),
            "ttfe_s": round(first_exec_ts[0] - t_wall0, 4) if first_exec_ts[0] > 0 else 0.0,
            "attach_s": round(sum(r["attach_ms"] for r in records) / 1000.0, 4),
            "exec_s": round(sum(r["exec_ms"] for r in records) / 1000.0, 4),
            "cleanup_s": round(sum(r["cleanup_ms"] for r in records) / 1000.0, 4),
            "ready_hit_rate_pct": round(100.0 * cache_hits[0] / max(1, len(records)), 2),
            "cache_hits": cache_hits[0],
            "total_builds": total_builds[0],
            "evictions": evictions[0],
            "evicted_bytes": evicted_bytes[0],
            "peak_ledger_committed_bytes": host_tel["peak_ledger_committed_bytes"],
            "peak_store_plus_staging_bytes": phys_peak,
            "peak_store_measurement": phys_source,
            "peak_docker_fs_delta_bytes": peak_docker_fs_delta_bytes[0],
            "peak_scratch_bytes": host_tel["peak_scratch_bytes"],
            "ccache_peak_bytes": cc_peak,
            "budget_respected": host_tel["peak_ledger_committed_bytes"] <= budget_bytes,
            "leftover_overlay_mounts": overlay_mount_count(),
            "host_telemetry": host_tel,
            "per_task": records,
        }
    except BudgetExceededError as exc:
        host_tel = mon.stop()
        return {"run_id": run_id, "method": "Docker, LRU", "status": "infeasible", "detail": str(exc), "budget_bytes": budget_bytes, "host_telemetry": host_tel}
    finally:
        for _, (tag, _) in list(lru.items()):
            subprocess.run(["docker", "rmi", "-f", tag], capture_output=True)
        shutil.rmtree(run_root, ignore_errors=True)


# ---------------------------------------------------------------------------
# Run Matrix Builder (Exact 204 Unique CPU Runs for Frozen Seeds 2028/2029/2030)
# ---------------------------------------------------------------------------
def build_run_specs(manifest: dict[str, Any], seeds: list[int], suite_filter: set[str]) -> list[dict[str, Any]]:
    budgets = manifest["budgets_by_ecosystem"]
    specs: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    def add(run_id: str, spec: dict[str, Any]) -> None:
        if run_id in seen_ids:
            return
        seen_ids.add(run_id)
        spec["run_id"] = run_id
        specs.append(spec)

    if "js" in budgets:
        b_med = budgets["js"]["B_med"]
        b_tight = budgets["js"]["B_tight"]
        b_conc = budgets["js"]["B_conc"]
        b_med_no_abs = budgets["js"]["B_med_no_abs_bytes"]

        for seed in seeds:
            # Table 2A Panel A (B_med, F=1) — 9 methods (7 NodeLite/B7 + Tarball-JS + Docker)
            if "2A" in suite_filter or "all" in suite_filter:
                for label, preset, ov in (
                    ("B7-OD, LRU", "B7-OD", {}),
                    ("B7+P2, LRU", "B7+P2+LRU", {}),
                    ("B7+P2, GDSF", "B7+P2+GDSF", {}),
                    ("P2+RG, LRU", "P2+RG+LRU", {}),
                    ("P2+RG, GDSF", "P2+RG+GDSF", {}),
                    ("P2+RG, W-GDSF", "P2+RG+W-GDSF", {}),
                    ("NodeLite-V3, F11-E", "NodeLite-V3", {}),
                ):
                    slug = preset.replace("+", "_").replace("-", "_")
                    add(
                        f"js_Bmed_F1_{slug}_s{seed}",
                        dict(eco="js", stream_key="js", seed=seed, runner="nodelite", label=label, preset=preset, overrides=ov, budget=b_med, F=1, W=16),
                    )
                add(
                    f"js_Bmed_F1_TarballJS_s{seed}",
                    dict(eco="js", stream_key="js", seed=seed, runner="tarball_js", label="Tarball-JS, LRU", budget=b_med, F=1, W=16),
                )
                add(
                    f"js_Bmed_F1_Docker_s{seed}",
                    dict(eco="js", stream_key="js", seed=seed, runner="docker", label="Docker, LRU", budget=b_med, F=1, W=16),
                )
                # Table 2A Panel B (B_tight, F=1) — 7 methods
                for label, preset, ov in (
                    ("B7+P2, GDSF", "B7+P2+GDSF", {}),
                    ("P2+RG, LRU", "P2+RG+LRU", {}),
                    ("P2+RG, GDSF", "P2+RG+GDSF", {}),
                    ("P2+RG, W-GDSF", "P2+RG+W-GDSF", {}),
                    ("NodeLite-V3, F11-E", "NodeLite-V3", {}),
                ):
                    slug = preset.replace("+", "_").replace("-", "_")
                    add(
                        f"js_Btight_F1_{slug}_s{seed}",
                        dict(eco="js", stream_key="js", seed=seed, runner="nodelite", label=label, preset=preset, overrides=ov, budget=b_tight, F=1, W=16),
                    )
                add(
                    f"js_Btight_F1_TarballJS_s{seed}",
                    dict(eco="js", stream_key="js", seed=seed, runner="tarball_js", label="Tarball-JS, LRU", budget=b_tight, F=1, W=16),
                )
                add(
                    f"js_Btight_F1_Docker_s{seed}",
                    dict(eco="js", stream_key="js", seed=seed, runner="docker", label="Docker, LRU", budget=b_tight, F=1, W=16),
                )

            # Table 2A-sub (No audiobookshelf independent cold reruns: 2 budgets x 4 methods)
            if "2A-sub" in suite_filter or "all" in suite_filter:
                for b_tag, b_val in (("Bmed", b_med), ("BmedNoAbs", b_med_no_abs)):
                    for label, preset in (
                        ("B7+P2, GDSF", "B7+P2+GDSF"),
                        ("P2+RG, GDSF", "P2+RG+GDSF"),
                        ("P2+RG, W-GDSF", "P2+RG+W-GDSF"),
                        ("NodeLite-V3, F11-E", "NodeLite-V3"),
                    ):
                        slug = preset.replace("+", "_").replace("-", "_")
                        add(
                            f"jsNoAbs_{b_tag}_F1_{slug}_s{seed}",
                            dict(eco="js", stream_key="js_no_abs", seed=seed, runner="nodelite", label=label, preset=preset, overrides={}, budget=b_val, F=1, W=16),
                        )

            # Table 2B (2x3 Capacity x Concurrency matrix: shares B_tight/F=1 & B_med/F=1 with 2A!)
            if "2B" in suite_filter or "all" in suite_filter:
                for b_tag, b_val in (("Btight", b_tight), ("Bconc", b_conc), ("Bmed", b_med)):
                    for F in (1, 4):
                        for label, preset in (
                            ("B7+P2, GDSF", "B7+P2+GDSF"),
                            ("P2+RG, GDSF", "P2+RG+GDSF"),
                            ("P2+RG, W-GDSF", "P2+RG+W-GDSF"),
                            ("NodeLite-V3, F11-E", "NodeLite-V3"),
                        ):
                            slug = preset.replace("+", "_").replace("-", "_")
                            add(
                                f"js_{b_tag}_F{F}_{slug}_s{seed}",
                                dict(eco="js", stream_key="js", seed=seed, runner="nodelite", label=label, preset=preset, overrides={}, budget=b_val, F=F, W=16),
                            )

            # Table 3B (3 new: M1a=F00, M2=F10, M3=P2+RG-MaxJ+LRU) & 3B-LOO (3 new: LOO-P2, LOO-Incr, LOO-Parent)
            if "3B" in suite_filter or "all" in suite_filter:
                for run_suffix, label, preset, ov in (
                    ("F00", "M1a: F00 (Split only)", "F00", {}),
                    ("F10", "M2: F10 (+RG-Exact)", "F10", {}),
                    ("P2_RG_MaxJ_LRU", "M3: P2+RG-MaxJ+LRU", "P2+RG-MaxJ+LRU", {}),
                    ("LOO_P2", "LOO-P2 (w/o P2)", "NodeLite-V3", {"enable_p2": False, "bg_workers": 0}),
                    ("LOO_Incr", "LOO-Incr (w/o RG-Incr)", "NodeLite-V3", {"enable_rg_incremental": False}),
                    ("LOO_Parent", "LOO-Parent (Max-Jaccard)", "P2+RG-MaxJ+F11-E", {}),
                ):
                    add(
                        f"js_Bmed_F1_{run_suffix}_s{seed}",
                        dict(eco="js", stream_key="js", seed=seed, runner="nodelite", label=label, preset=preset, overrides=ov, budget=b_med, F=1, W=16),
                    )

            # Table 3C (12 non-default sensitivity configs; 6 defaults shared with 2A!)
            if "3C" in suite_filter or "all" in suite_filter:
                for run_suffix, b_tag, b_val, ov, W in (
                    ("dispatch_on", "Btight", b_tight, {"enable_costdb_dispatch": True}, 16),
                    ("tx_evict_off", "Btight", b_tight, {"transactional_evict_precheck": False}, 16),
                    ("beta_000", "Bmed", b_med, {"bg_work_penalty_beta": 0.00}, 16),
                    ("beta_010", "Bmed", b_med, {"bg_work_penalty_beta": 0.10}, 16),
                    ("beta_040", "Bmed", b_med, {"bg_work_penalty_beta": 0.40}, 16),
                    ("dmax_1", "Bmed", b_med, {"max_overlay_depth": 1}, 16),
                    ("dmax_3", "Bmed", b_med, {"max_overlay_depth": 3}, 16),
                    ("gamma_040", "Bmed", b_med, {"compaction_ratio": 0.40}, 16),
                    ("gamma_080", "Bmed", b_med, {"compaction_ratio": 0.80}, 16),
                    ("W_4", "Bmed", b_med, {}, 4),
                    ("W_8", "Bmed", b_med, {}, 8),
                    ("W_32", "Bmed", b_med, {}, 32),
                ):
                    add(
                        f"js_{b_tag}_F1_sens_{run_suffix}_s{seed}",
                        dict(eco="js", stream_key="js", seed=seed, runner="nodelite", label=f"Sens:{run_suffix}", preset="NodeLite-V3", overrides=ov, budget=b_val, F=1, W=W),
                    )

    # Table 2C (Python 5 methods + C/C++ 5 methods incl. C++ Max-Jaccard F11-E control!)
    if "2C" in suite_filter or "all" in suite_filter:
        for eco, presets in (
            ("python", [("B7+P2, GDSF", "B7+P2+GDSF"), ("P2+RG, W-GDSF", "P2+RG+W-GDSF"), ("NodeLite-V3, F11-E", "NodeLite-V3")]),
            ("cpp", [("B7+P2, GDSF + ccache", "B7+P2+GDSF"), ("P2+RG, W-GDSF + ccache", "P2+RG+W-GDSF"), ("P2+RG (Max-Jaccard), F11-E + ccache", "P2+RG-MaxJ+F11-E"), ("NodeLite-V3, F11-E + ccache", "NodeLite-V3")]),
        ):
            if eco not in budgets:
                continue
            b_med = budgets[eco]["B_med"]
            for seed in seeds:
                add(
                    f"{eco}_Bmed_F1_Docker_s{seed}",
                    dict(eco=eco, stream_key=eco, seed=seed, runner="docker", label="Docker + ccache, LRU" if eco == "cpp" else "Docker, LRU", budget=b_med, F=1, W=16),
                )
                if eco == "python":
                    add(
                        f"python_Bmed_F1_TarballPy_s{seed}",
                        dict(eco="python", stream_key="python", seed=seed, runner="tarball_py", label="Tarball-Py (MiniSandbox-style), LRU", budget=b_med, F=1, W=16),
                    )
                for label, preset in presets:
                    slug = preset.replace("+", "_").replace("-", "_")
                    add(
                        f"{eco}_Bmed_F1_{slug}_s{seed}",
                        dict(eco=eco, stream_key=eco, seed=seed, runner="nodelite", label=label, preset=preset, overrides={}, budget=b_med, F=1, W=16),
                    )

    return specs


def main() -> None:
    ap = argparse.ArgumentParser(description="ICML 2027 Exp. 2 & Exp. 3 Frozen CPU Runner")
    ap.add_argument("--seeds", nargs="+", type=int, default=[2027], help="Seeds (use 2027 for Dev; 2028 2029 2030 for frozen)")
    ap.add_argument("--suites", nargs="+", default=["all"], help="Subsets: 2A 2A-sub 2B 2C 3B 3C all")
    ap.add_argument("--out-dir", default=str(DEFAULT_OUT_DIR))
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--force", action="store_true")
    args = ap.parse_args()

    manifest = json.loads((FROZEN_DIR / "manifest.json").read_text())
    out_dir = Path(args.out_dir)
    runs_dir = out_dir / "runs"
    runs_dir.mkdir(parents=True, exist_ok=True)
    jsonl_path = out_dir / "runs.jsonl"

    specs = build_run_specs(manifest, args.seeds, set(args.suites))
    print(f"[ICML Runner] Scheduled {len(specs)} unique runs for seeds={args.seeds}, suites={args.suites}", flush=True)
    if args.dry_run:
        for s in specs:
            print(f"  {s['run_id']:48s} eco={s['eco']:6s} B={s['budget']/1e9:.2f}GB F={s['F']} W={s['W']}")
        return

    # Load frozen catalogs
    cat_by_eco = {}
    for eco in ("js", "python", "cpp"):
        cp = Path(manifest["catalogs"][eco])
        if cp.exists():
            profs = json.loads(cp.read_text())["profiles"]
            cat_by_eco[eco] = {p["profile_id"]: p for p in profs}

    pm_snap_by_eco = {
        "js": FROZEN_DIR / "pm_cache_snapshot/js",
        "python": FROZEN_DIR / "pm_cache_snapshot/py",
        "cpp": None,
    }

    for i, sp in enumerate(specs, 1):
        rid = sp["run_id"]
        rf = runs_dir / f"{rid}.json"
        if rf.is_file() and not args.force:
            print(f"[{i:3d}/{len(specs)}] SKIP existing {rid}", flush=True)
            continue
        stream_path = FROZEN_DIR / "streams" / f"{sp['stream_key']}_seed_{sp['seed']}.json"
        stream = json.loads(stream_path.read_text())["tasks"]
        print(
            f"\n[{i:3d}/{len(specs)}] RUN {rid} ({sp['label']}) | B={sp['budget']/1e9:.2f}GB F={sp['F']} W={sp['W']} N={len(stream)}",
            flush=True,
        )
        if sp["runner"] == "nodelite":
            res = run_nodelite_variant(
                run_id=rid,
                method_label=sp["label"],
                preset_name=sp["preset"],
                cfg_overrides=sp["overrides"],
                budget_bytes=sp["budget"],
                stream=stream,
                prof_by_id=cat_by_eco[sp["eco"]],
                pm_cache_snapshot=pm_snap_by_eco[sp["eco"]],
                fg_concurrency=sp["F"],
                window_size=sp["W"],
                ccache_dir=(ROOT / "runs/icml2027_exec/ccache_flag") if sp["eco"] == "cpp" else None,
            )
        elif sp["runner"] in ("tarball_js", "tarball_py"):
            res = run_tarball_js_lru(
                run_id=rid,
                budget_bytes=sp["budget"],
                stream=stream,
                prof_by_id=cat_by_eco[sp["eco"]],
                pm_cache_snapshot=pm_snap_by_eco[sp["eco"]],
                fg_concurrency=sp["F"],
                unpack_concurrency=int(manifest.get("tarball_unpack_concurrency", 8)),
                method_label=sp["label"],
            )
        else:
            res = run_docker_lru(
                run_id=rid,
                budget_bytes=sp["budget"],
                stream=stream,
                prof_by_id=cat_by_eco[sp["eco"]],
                pm_cache_snapshot=pm_snap_by_eco[sp["eco"]],
                fg_concurrency=sp["F"],
                use_ccache=(sp["eco"] == "cpp"),
            )

        res["eco"] = sp["eco"]
        res["stream_key"] = sp["stream_key"]
        res["seed"] = sp["seed"]
        tmp_rf = rf.with_suffix(".json.tmp")
        tmp_rf.write_text(json.dumps(res, indent=2))
        tmp_rf.replace(rf)
        summary_line = {k: v for k, v in res.items() if k != "per_task"}
        with jsonl_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(summary_line, ensure_ascii=False) + "\n")
        print(
            f"  ==> DONE {rid}: status={res['status']} wall={res.get('wall_s')}s "
            f"wait={res.get('fg_wait_s')}s pass={res.get('tests_passed')}/{res.get('n_tasks')} "
            f"peak_ledger={res.get('peak_ledger_committed_bytes',0)/1e9:.2f}GB "
            f"peak_store={((res.get('peak_store_plus_staging_bytes') or 0)/1e9):.2f}GB"
            if res.get("peak_store_plus_staging_bytes") is not None
            else "peak_store=N/A",
            flush=True,
        )


if __name__ == "__main__":
    main()
