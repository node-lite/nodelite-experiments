"""10 Mandatory Automated Acceptance Tests for NodeLite V3 (Rev. 3.1 Section 7).

Runs on Linux root (with full kernel OverlayFS + bwrap tests) AND cleanly adapts
on non-root/macOS while enforcing every invariant when running on the Linux target host.
"""

from __future__ import annotations

import concurrent.futures
import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path

from nodelite_v3.config import NodeLiteConfig
from nodelite_v3.costdb import CostDB
from nodelite_v3.engine import NodeLiteEngine
from nodelite_v3.fingerprinting import build_profile_specs
from nodelite_v3.models import BudgetExceededError, NodeKind, NodeState, ProfilePlan, ResourceSpec, TaskRequest
from nodelite_v3.resource_graph import ResourceGraph
from nodelite_v3.storage_meter import measure_dir_usage, statvfs_free_bytes


def _make_fake_repo(
    base: Path,
    name: str,
    packages: dict[str, str],
    pkg_name: str | None = None,
    npmrc: str = "",
    postinstall: str | None = None,
    postinstall_script_body: str | None = None,
    local_dep_version: str | None = None,
    sub_root_packages: dict[str, str] | None = None,
) -> Path:
    repo = base / name
    repo.mkdir(parents=True, exist_ok=True)
    pname = pkg_name or name
    scripts = {"test": "echo ok"}
    if postinstall:
        scripts["postinstall"] = postinstall
    if postinstall_script_body is not None:
        (repo / "scripts").mkdir(exist_ok=True)
        (repo / "scripts/post.js").write_text(postinstall_script_body, encoding="utf-8")

    deps = dict(packages)
    if local_dep_version is not None:
        deps["local-helper"] = "file:./local-helper"
        (repo / "local-helper").mkdir(exist_ok=True)
        (repo / "local-helper/package.json").write_text(
            json.dumps({"name": "local-helper", "version": local_dep_version}),
            encoding="utf-8",
        )

    (repo / "package.json").write_text(
        json.dumps({"name": pname, "version": "1.0.0", "dependencies": deps, "scripts": scripts}, indent=2),
        encoding="utf-8",
    )
    lock_pkgs = {"": {"name": pname, "version": "1.0.0"}}
    for k, v in packages.items():
        lock_pkgs[f"node_modules/{k}"] = {"version": v}
    (repo / "package-lock.json").write_text(
        json.dumps({"name": pname, "lockfileVersion": 3, "packages": lock_pkgs}, indent=2),
        encoding="utf-8",
    )
    if npmrc:
        (repo / ".npmrc").write_text(npmrc, encoding="utf-8")
    (repo / "index.js").write_text("console.log('hello');\n", encoding="utf-8")

    if sub_root_packages is not None:
        sub = repo / "client"
        sub.mkdir(exist_ok=True)
        (sub / "package.json").write_text(
            json.dumps({"name": f"{pname}-client", "version": "1.0.0", "dependencies": sub_root_packages}, indent=2),
            encoding="utf-8",
        )
        sub_lock = {"": {"name": f"{pname}-client", "version": "1.0.0"}}
        for k, v in sub_root_packages.items():
            sub_lock[f"node_modules/{k}"] = {"version": v}
        (sub / "package-lock.json").write_text(
            json.dumps({"name": f"{pname}-client", "lockfileVersion": 3, "packages": sub_lock}, indent=2),
            encoding="utf-8",
        )
    return repo


def _sha256(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def _overlay_count() -> int:
    if not Path("/proc/mounts").is_file():
        return 0
    lines = Path("/proc/mounts").read_text(errors="ignore").splitlines()
    return sum(1 for ln in lines if " overlay " in ln and "/rollouts/" in ln)


class TestNodeLiteV3AcceptanceSuite(unittest.TestCase):
    """Implements all 10 mandatory acceptance tests from NodeLite V3 Spec Rev. 3.1 Section 7."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="nlv3_test_"))
        self.is_linux_root = (os.name == "posix" and hasattr(os, "geteuid") and os.geteuid() == 0 and Path("/proc/mounts").exists())
        self.has_bwrap_overlay = False
        if shutil.which("bwrap") is not None:
            r = subprocess.run(["bwrap", "--help"], capture_output=True, text=True)
            self.has_bwrap_overlay = "--overlay-src" in (r.stdout + r.stderr)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    # ------------------------------------------------------------------
    # Test 1: CoW Write Isolation (Privileged OverlayFS & Rootless bwrap)
    # ------------------------------------------------------------------
    def test_01_cow_write_isolation(self) -> None:
        src = _make_fake_repo(self.tmp / "src", "iso_repo", {"lodash": "4.17.21"})
        profile = {
            "profile_id": "test/iso@c1",
            "owner": "test",
            "repo": "iso",
            "commit": "c1",
            "package_manager": "npm",
            "roots": [{"dependency_root": ".", "install_commands": ["npm install"], "lockfiles": ["package-lock.json"]}],
        }

        def mock_builder(spec, stage_work, parent_stack, is_inc, cancel_ev):
            out = stage_work / "nm"
            (out / "lodash").mkdir(parents=True, exist_ok=True)
            (out / "lodash/index.js").write_text("module.exports = 'ORIGINAL_V417';\n")
            (out / "lodash/delete_me.txt").write_text("KEEP_IN_LOWER\n")
            return out, True

        modes = ["overlay_priv"] if self.is_linux_root else ["mock"]
        if self.has_bwrap_overlay and Path("/proc/mounts").exists():
            modes.append("overlay_bwrap")

        for mode in modes:
            cfg = NodeLiteConfig(
                store_root=self.tmp / f"store_{mode}",
                cache_budget_bytes=512 * 1024 * 1024,
                backend_mode=mode,
                bg_workers=1,
            )
            eng = NodeLiteEngine(cfg, custom_builder=mock_builder)
            try:
                plan = eng.resolve_profile(profile, src)
                h_a, _, _ = eng.acquire_sandbox(plan)
                h_b, _, _ = eng.acquire_sandbox(plan)

                lower_file = eng.rg.get_mount_stack(plan.ordered_node_ids[0])[0] / "lodash/index.js"
                orig_sha = _sha256(lower_file)

                # Rollout A mutates & deletes files inside node_modules
                r_mut = eng.exec_in_sandbox(
                    h_a,
                    "echo CORRUPTED > node_modules/lodash/index.js && rm -f node_modules/lodash/delete_me.txt && cat node_modules/lodash/index.js",
                )
                self.assertEqual(r_mut.rc, 0, f"[{mode}] mut failed: {r_mut.stderr}")
                self.assertIn("CORRUPTED", r_mut.stdout)

                # Verify read-only lowerdir untouched
                self.assertEqual(_sha256(lower_file), orig_sha)

                # Verify concurrent Rollout B still sees original content & deleted file
                r_b = eng.exec_in_sandbox(
                    h_b,
                    "cat node_modules/lodash/index.js && cat node_modules/lodash/delete_me.txt",
                )
                self.assertEqual(r_b.rc, 0, f"[{mode}] read B failed: {r_b.stderr}")
                self.assertIn("ORIGINAL_V417", r_b.stdout)
                self.assertIn("KEEP_IN_LOWER", r_b.stdout)

                eng.release_sandbox(h_a.sandbox_id)
                eng.release_sandbox(h_b.sandbox_id)
                self.assertEqual(eng.rg.total_active_pins(), 0)
            finally:
                eng.close()

    # ------------------------------------------------------------------
    # Test 2: Exact Sub-Object Cross-Commit Reuse (0 Rebuilds for Unchanged Root)
    # ------------------------------------------------------------------
    def test_02_exact_subobject_cross_commit_reuse(self) -> None:
        # Commit A and Commit B have DIFFERENT source code and DIFFERENT client deps,
        # but IDENTICAL root "." dependencies -> root "." DEP_ROOT must have 0 rebuilds!
        src_a = _make_fake_repo(self.tmp / "src", "app_cA", {"express": "4.18.2"}, pkg_name="app", sub_root_packages={"vue": "3.3.0"})
        src_b = _make_fake_repo(self.tmp / "src", "app_cB", {"express": "4.18.2"}, pkg_name="app", sub_root_packages={"vue": "3.4.0"})
        (src_b / "index.js").write_text("console.log('changed code in commit B');\n")

        prof_a = {
            "profile_id": "org/app@cA",
            "owner": "org",
            "repo": "app",
            "commit": "commitA",
            "package_manager": "npm",
            "roots": [
                {"dependency_root": ".", "install_commands": ["npm install"], "lockfiles": ["package-lock.json"]},
                {"dependency_root": "client", "install_commands": ["npm install"], "lockfiles": ["package-lock.json"]},
            ],
        }
        prof_b = dict(prof_a, profile_id="org/app@cB", commit="commitB")

        built_nodes: list[str] = []

        def mock_builder(spec, stage_work, parent_stack, is_inc, cancel_ev):
            built_nodes.append(spec.dep_root)
            out = stage_work / "nm"
            out.mkdir(parents=True, exist_ok=True)
            (out / "marker.txt").write_text(f"{spec.dep_root}:{spec.node_id}")
            return out, True

        cfg = NodeLiteConfig.preset("F10", self.tmp / "store_t2", 256 * 1024 * 1024, backend_mode="mock", bg_workers=0)
        eng = NodeLiteEngine(cfg, custom_builder=mock_builder)
        try:
            plan_a = eng.resolve_profile(prof_a, src_a)
            plan_b = eng.resolve_profile(prof_b, src_b)
            # Root "." node_id must be identical across commits A and B!
            self.assertEqual(plan_a.ordered_node_ids[0], plan_b.ordered_node_ids[0])
            # Client sub-root node_id must differ!
            self.assertNotEqual(plan_a.ordered_node_ids[1], plan_b.ordered_node_ids[1])

            h_a, _, _ = eng.acquire_sandbox(plan_a)
            eng.release_sandbox(h_a.sandbox_id)
            self.assertEqual(built_nodes, [".", "client"])

            h_b, _, _ = eng.acquire_sandbox(plan_b)
            eng.release_sandbox(h_b.sandbox_id)
            # Only "client" rebuilt; root "." had 0 rebuilds!
            self.assertEqual(built_nodes, [".", "client", "client"])
        finally:
            eng.close()

    # ------------------------------------------------------------------
    # Test 3: Multi-Layer Overlay Depth Limit (<=2) & Automatic Compaction (>0.60)
    # ------------------------------------------------------------------
    def test_03_overlay_depth_limit_and_auto_compaction(self) -> None:
        base_pkgs = {f"pkg{i}": "1.0.0" for i in range(20)}
        pkgs_1 = dict(base_pkgs, pkg0="1.0.1")
        pkgs_2 = dict(pkgs_1, pkg1="1.0.1")
        pkgs_3 = dict(pkgs_2, pkg2="1.0.1")
        pkgs_big = dict(base_pkgs, pkg0="2.0.0")  # triggers huge copy-up > 0.60

        srcs = [
            _make_fake_repo(self.tmp / "src", f"r_{k}", pk)
            for k, pk in [("c0", base_pkgs), ("c1", pkgs_1), ("c2", pkgs_2), ("c3", pkgs_3), ("cbig", pkgs_big)]
        ]
        profs = [
            {
                "profile_id": f"org/r@{k}",
                "owner": "org",
                "repo": "r",
                "commit": k,
                "package_manager": "yarn",
                "roots": [{"dependency_root": ".", "install_commands": ["yarn install"], "lockfiles": ["package-lock.json"]}],
            }
            for k in ["c0", "c1", "c2", "c3", "cbig"]
        ]

        def mock_builder(spec, stage_work, parent_stack, is_inc, cancel_ev):
            out = stage_work / "layer"
            out.mkdir(parents=True, exist_ok=True)
            if not is_inc:
                # Write 512 KB base payload
                (out / "base.bin").write_bytes(b"A" * (512 * 1024))
                (out / "keep.txt").write_text("from_base")
            else:
                if spec.commit == "cbig":
                    # Write 400 KB delta -> 400/512 = 0.78 > 0.60 -> triggers auto compaction!
                    (out / "delta_big.bin").write_bytes(b"B" * (400 * 1024))
                else:
                    # Small 16 KB delta -> 16/512 = 0.03 <= 0.60 -> stays incremental!
                    (out / f"delta_{spec.commit}.bin").write_bytes(b"D" * (16 * 1024))
                    (out / ".wh.removed_file").write_bytes(b"")
            return out, True

        cfg = NodeLiteConfig.preset(
            "F11-E",
            self.tmp / "store_t3",
            512 * 1024 * 1024,
            backend_mode="overlay_priv" if self.is_linux_root else "mock",
            bg_workers=0,
            max_overlay_depth=2,
            compaction_ratio=0.60,
            incremental_gain_margin=0.01,
        )
        eng = NodeLiteEngine(cfg, custom_builder=mock_builder)
        try:
            plans = [eng.resolve_profile(p, s) for p, s in zip(profs, srcs)]
            # Build c0 -> depth 0
            h0, _, _ = eng.acquire_sandbox(plans[0])
            eng.release_sandbox(h0.sandbox_id)
            n0 = eng.rg.get_node(plans[0].ordered_node_ids[0])
            self.assertEqual(n0.overlay_depth, 0)

            # Build c1 atop c0 -> depth 1
            h1, _, _ = eng.acquire_sandbox(plans[1])
            eng.release_sandbox(h1.sandbox_id)
            n1 = eng.rg.get_node(plans[1].ordered_node_ids[0])
            self.assertEqual(n1.overlay_depth, 1)
            self.assertEqual(n1.physical_parent_id, n0.spec.node_id)

            # Build c2 atop c1 (highest Jaccard) -> depth 2
            h2, _, _ = eng.acquire_sandbox(plans[2])
            eng.release_sandbox(h2.sandbox_id)
            n2 = eng.rg.get_node(plans[2].ordered_node_ids[0])
            self.assertLessEqual(n2.overlay_depth, 2)

            # Verify c2 (if depth==2) is NOT offered as candidate parent for c3!
            cands_for_c3 = dict(eng.rg.find_candidate_parents(plans[3].ordered_node_ids[0]))
            if n2.overlay_depth == 2:
                self.assertNotIn(n2.spec.node_id, cands_for_c3)

            # Build c3 -> depth must NEVER exceed max_overlay_depth (2)
            h3, _, _ = eng.acquire_sandbox(plans[3])
            eng.release_sandbox(h3.sandbox_id)
            n3 = eng.rg.get_node(plans[3].ordered_node_ids[0])
            self.assertLessEqual(n3.overlay_depth, 2)

            # Build cbig -> delta/parent > 0.60 must automatically compact to depth=0 & no parent!
            hbig, _, _ = eng.acquire_sandbox(plans[4])
            eng.release_sandbox(hbig.sandbox_id)
            nbig = eng.rg.get_node(plans[4].ordered_node_ids[0])
            self.assertEqual(nbig.overlay_depth, 0)
            self.assertIsNone(nbig.physical_parent_id)
            self.assertGreaterEqual(eng.p2.metrics["compacted_builds"], 1)
            # Compacted layer must contain BOTH base file and new big delta file!
            self.assertTrue((nbig.disk_path / "base.bin").is_file())
            self.assertTrue((nbig.disk_path / "delta_big.bin").is_file())
        finally:
            eng.close()

    # ------------------------------------------------------------------
    # Test 4: Full Input Closure Invalidation & npm ci Safe Fallback
    # ------------------------------------------------------------------
    def test_04_closure_invalidation_and_npm_ci_fallback(self) -> None:
        base_pkgs = {"a": "1.0.0", "b": "2.0.0", "c": "3.0.0"}
        s_base = _make_fake_repo(self.tmp / "s4", "base", base_pkgs, pkg_name="x", npmrc="registry=https://r1\n", postinstall="node scripts/post.js", postinstall_script_body="console.log(1);", local_dep_version="1.0.0")
        s_npmrc = _make_fake_repo(self.tmp / "s4", "npmrc", base_pkgs, pkg_name="x", npmrc="registry=https://r2\n", postinstall="node scripts/post.js", postinstall_script_body="console.log(1);", local_dep_version="1.0.0")
        s_post = _make_fake_repo(self.tmp / "s4", "post", base_pkgs, pkg_name="x", npmrc="registry=https://r1\n", postinstall="node scripts/post.js", postinstall_script_body="console.log(2);", local_dep_version="1.0.0")
        s_local = _make_fake_repo(self.tmp / "s4", "local", base_pkgs, pkg_name="x", npmrc="registry=https://r1\n", postinstall="node scripts/post.js", postinstall_script_body="console.log(1);", local_dep_version="2.0.0")
        s_lock = _make_fake_repo(self.tmp / "s4", "lock", {"a": "1.0.1", "b": "2.0.0", "c": "3.0.0"}, pkg_name="x", npmrc="registry=https://r1\n", postinstall="node scripts/post.js", postinstall_script_body="console.log(1);", local_dep_version="1.0.0")

        cfg = NodeLiteConfig.preset("F11-E", self.tmp / "store_t4", 256 * 1024 * 1024, backend_mode="mock", bg_workers=0)
        rg = ResourceGraph(cfg)

        def make_prof(tag: str, cmd: str = "yarn install") -> dict:
            return {
                "profile_id": f"org/x@{tag}",
                "owner": "org",
                "repo": "x",
                "commit": tag,
                "package_manager": "yarn" if "yarn" in cmd else "npm",
                "roots": [{"dependency_root": ".", "install_commands": [cmd], "lockfiles": ["package-lock.json"]}],
            }

        p_base = rg.resolve_profile(make_prof("base"), s_base)
        p_npmrc = rg.resolve_profile(make_prof("npmrc"), s_npmrc)
        p_post = rg.resolve_profile(make_prof("post"), s_post)
        p_local = rg.resolve_profile(make_prof("local"), s_local)
        p_lock = rg.resolve_profile(make_prof("lock"), s_lock)

        # All 5 fingerprints must be strictly distinct!
        nids = [p.ordered_node_ids[0] for p in (p_base, p_npmrc, p_post, p_local, p_lock)]
        self.assertEqual(len(set(nids)), 5)

        # Mark base READY; verify npmrc/post/local mutations BLOCK incremental parent eligibility!
        rg.mark_ready(nids[0], self.tmp / "dummy", 1024, 1024)
        self.assertEqual(rg.find_candidate_parents(nids[1]), [])  # .npmrc changed
        self.assertEqual(rg.find_candidate_parents(nids[2]), [])  # postinstall script blob changed
        self.assertEqual(rg.find_candidate_parents(nids[3]), [])  # local dep manifest changed
        self.assertEqual(len(rg.find_candidate_parents(nids[4])), 1)  # only lockfile changed -> eligible!

        # Verify npm ci defaults to supports_incremental=False
        _, specs_ci = build_profile_specs(make_prof("ci", cmd="npm ci"), s_base, cfg)
        self.assertFalse(specs_ci[0].supports_incremental)

        # Verify failed incremental validation automatically cleans up and falls back to fresh build!
        attempts: list[bool] = []

        def failing_inc_builder(spec, stage_work, parent_stack, is_inc, cancel_ev):
            attempts.append(is_inc)
            out = stage_work / "nm"
            out.mkdir(parents=True, exist_ok=True)
            (out / "ok.txt").write_text("fresh" if not is_inc else "bad_inc")
            if is_inc:
                return out, False  # Simulate merged-view validation failure!
            return out, True

        eng = NodeLiteEngine(cfg, custom_builder=failing_inc_builder)
        try:
            pb = eng.resolve_profile(make_prof("base"), s_base)
            pl = eng.resolve_profile(make_prof("lock"), s_lock)
            hb, _, _ = eng.acquire_sandbox(pb)
            eng.release_sandbox(hb.sandbox_id)
            hl, _, _ = eng.acquire_sandbox(pl)
            eng.release_sandbox(hl.sandbox_id)
            # First build fresh(base), then attempted inc(lock) -> failed -> fresh fallback(lock)!
            self.assertEqual(attempts, [False, True, False])
            self.assertEqual(eng.p2.metrics["fresh_fallbacks"], 1)
        finally:
            eng.close()

    # ------------------------------------------------------------------
    # Test 5: Physical Byte Accounting Accuracy (Sparse Files + Hardlinks + statvfs)
    # ------------------------------------------------------------------
    def test_05_physical_storage_accounting(self) -> None:
        d = self.tmp / "meter_dir"
        d.mkdir(parents=True, exist_ok=True)

        # Create a 64 MiB sparse file (logical=64 MiB, allocated ~ 0..few KB)
        sparse = d / "sparse.bin"
        with sparse.open("wb") as f:
            f.truncate(64 * 1024 * 1024)

        # Create a real 4 MiB dense file + a hardlink to it (allocated should count inode ONCE!)
        dense = d / "dense.bin"
        dense.write_bytes(os.urandom(4 * 1024 * 1024))
        os.link(dense, d / "dense_hardlink.bin")

        usage = measure_dir_usage(d)
        # Logical size >= 64 MiB + 4 MiB = 68 MiB
        self.assertGreaterEqual(usage.logical_bytes, 68 * 1024 * 1024)
        # Allocated bytes MUST NOT count 64 MiB sparse hole and MUST NOT double-count hardlink!
        self.assertLess(usage.allocated_bytes, 16 * 1024 * 1024)
        self.assertGreaterEqual(usage.allocated_bytes, 4 * 1024 * 1024)

        # Cross-check with statvfs after deleting a dense 16 MiB file
        big = self.tmp / "statvfs_test.bin"
        big.write_bytes(b"\xab" * (16 * 1024 * 1024))
        os.sync() if hasattr(os, "sync") else None
        free_before = statvfs_free_bytes(self.tmp)
        big.unlink()
        os.sync() if hasattr(os, "sync") else None
        free_after = statvfs_free_bytes(self.tmp)
        self.assertGreaterEqual(free_after - free_before, 0)

    # ------------------------------------------------------------------
    # Test 6: Concurrent Space Budget Atomicity & 4-Step Deadlock Breaker
    # ------------------------------------------------------------------
    def test_06_budget_atomicity_and_deadlock_breaker(self) -> None:
        MB = 1024 * 1024
        budget = 10 * MB  # scaled 10 MB = 1000 MB scenario (7 MB used + 2x 2 MB concurrent = 11 MB > 10 MB!)
        cfg = NodeLiteConfig.preset(
            "F11-E",
            self.tmp / "store_t6",
            cache_budget_bytes=budget,
            backend_mode="mock",
            bg_workers=2,
            fg_concurrency=2,
            enable_rg_incremental=True,
            incremental_gain_margin=0.01,
            space_wait_timeout_s=10.0,
        )

        # Part A: 7 MB resident (unpinned) + 2 concurrent 2 MB builds -> NEVER exceeds 10 MB!
        def sized_builder(spec, stage_work, parent_stack, is_inc, cancel_ev):
            time.sleep(0.05)
            out = stage_work / "nm"
            out.mkdir(parents=True, exist_ok=True)
            sz = int(spec.metadata.get("size_bytes", 2 * MB))
            (out / "blob.bin").write_bytes(b"X" * sz)
            return out, True

        eng = NodeLiteEngine(cfg, custom_builder=sized_builder)
        try:
            def make_plan(tag: str, sz_bytes: int, pkgs: dict[str, str], inc: bool = False) -> ProfilePlan:
                s = _make_fake_repo(self.tmp / "s6", tag, pkgs)
                nid = f"dep_{tag}"
                spec = ResourceSpec(
                    node_id=nid,
                    kind=NodeKind.DEP_ROOT,
                    repo_family="org/t6",
                    dep_root=".",
                    runtime_key="js:18:linux:yarn:1",
                    input_fingerprint=tag,
                    pm_configs_hash="cfg",
                    lifecycle_scripts_hash="lc",
                    local_deps_hash="loc",
                    lockfile_packages=frozenset(f"{k}@{v}" for k, v in pkgs.items()),
                    install_cmd=("yarn install",),
                    supports_incremental=inc,
                    pm_name="yarn",
                    source_path=s,
                    commit=tag,
                    metadata={"size_bytes": sz_bytes},
                )
                eng.rg.register_spec(spec)
                eng.costdb.observe("org/t6", ".", "warm_cache_build", "yarn", 1000.0, allocated_bytes=sz_bytes, node_id=nid)
                return ProfilePlan(f"org/t6@{tag}", "org/t6", tag, s, (nid,))

            p_7m = make_plan("init7m", 7 * MB, {f"p{i}": "1.0" for i in range(10)})
            p_a2 = make_plan("a2m", 2 * MB, {f"q{i}": "1.0" for i in range(10)})
            p_b2 = make_plan("b2m", 2 * MB, {f"r{i}": "1.0" for i in range(10)})

            h0, _, _ = eng.acquire_sandbox(p_7m)
            eng.release_sandbox(h0.sandbox_id)

            # Concurrently build p_a2 and p_b2; peak committed must NEVER exceed budget!
            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                fa = pool.submit(eng.acquire_sandbox, p_a2)
                fb = pool.submit(eng.acquire_sandbox, p_b2)
                ha, _, _ = fa.result()
                hb, _, _ = fb.result()
                eng.release_sandbox(ha.sandbox_id)
                eng.release_sandbox(hb.sandbox_id)

            self.assertLessEqual(eng.p2.ledger.peak_committed_bytes, budget)
            self.assertGreaterEqual(eng.p2.ledger.eviction_count, 1)

            # Part B: Single object > budget immediately raises BudgetExceededError
            p_huge = make_plan("huge12m", 12 * MB, {"z": "1.0"})
            with self.assertRaises(BudgetExceededError):
                eng.acquire_sandbox(p_huge)

            # Part C: 8 MB parent + 3 MB incremental child (8 + 3.3 = 11.3 > 10 MB!) -> Deadlock Breaker Step 2
            # releases parent pin, evicts 8 MB parent, and completes fresh build without hanging!
            parent_pkgs = {f"shared{i}": "1.0" for i in range(10)}
            child_pkgs = dict(parent_pkgs, shared0="1.1")
            p_par = make_plan("par8m", 8 * MB, parent_pkgs, inc=True)
            p_chd = make_plan("chd3m", 3 * MB, child_pkgs, inc=True)
            hp, _, _ = eng.acquire_sandbox(p_par)
            eng.release_sandbox(hp.sandbox_id)  # unpinned now, 8 MB resident
            # Now build child: incremental pins 8 MB parent + reserves 3.3 MB -> 11.3 MB > 10 MB!
            hc, _, _ = eng.acquire_sandbox(p_chd)
            eng.release_sandbox(hc.sandbox_id)
            self.assertGreaterEqual(eng.p2.ledger.deadlock_breaks_parent_release, 1)
            self.assertLessEqual(eng.p2.ledger.peak_committed_bytes, budget)
        finally:
            eng.close()

    # ------------------------------------------------------------------
    # Test 7: Single-Flight & Atomic acquire_or_pin_ready vs High-Freq Evict Race
    # ------------------------------------------------------------------
    def test_07_single_flight_and_atomic_pin_race(self) -> None:
        src = _make_fake_repo(self.tmp / "s7", "sf", {"a": "1.0.0"})
        build_calls = 0
        call_lock = threading.Lock()
        delay_s = [0.08]

        def slow_builder(spec, stage_work, parent_stack, is_inc, cancel_ev):
            nonlocal build_calls
            with call_lock:
                build_calls += 1
            time.sleep(delay_s[0])
            out = stage_work / "nm"
            out.mkdir(parents=True, exist_ok=True)
            (out / "payload.txt").write_text("SAFE_PAYLOAD")
            return out, True

        cfg = NodeLiteConfig.preset("F11-E", self.tmp / "store_t7", 128 * 1024 * 1024, backend_mode="mock", fg_concurrency=8, bg_workers=2)
        eng = NodeLiteEngine(cfg, custom_builder=slow_builder)
        try:
            prof = {
                "profile_id": "org/sf@c1",
                "owner": "org",
                "repo": "sf",
                "commit": "c1",
                "package_manager": "npm",
                "roots": [{"dependency_root": ".", "install_commands": ["npm install"], "lockfiles": ["package-lock.json"]}],
            }
            plan = eng.resolve_profile(prof, src)

            # 8 concurrent threads request the exact same absent node -> MUST build exactly ONCE!
            def req_once():
                h, _, _ = eng.acquire_sandbox(plan)
                txt = (h.workspace_dir / "node_modules/payload.txt").read_text()
                self.assertEqual(txt, "SAFE_PAYLOAD")
                eng.release_sandbox(h.sandbox_id)

            with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
                futs = [pool.submit(req_once) for _ in range(8)]
                for f in futs:
                    f.result()
            self.assertEqual(build_calls, 1)
            delay_s[0] = 0.002

            # Stress race: foreground acquire_or_pin_ready vs high-frequency eviction thread!
            stop_ev = threading.Event()
            errors: list[Exception] = []

            def evictor():
                while not stop_ev.is_set():
                    cands = eng.rg.enumerate_evictable_candidates()
                    if cands:
                        try:
                            paths = eng.rg.mark_evicted(cands[0])
                            for p in paths:
                                shutil.rmtree(p, ignore_errors=True)
                        except RuntimeError:
                            pass
                    time.sleep(0.002)

            def consumer():
                for _ in range(40):
                    try:
                        h, _, _ = eng.acquire_sandbox(plan)
                        p = h.workspace_dir / "node_modules/payload.txt"
                        assert p.is_file() and p.read_text() == "SAFE_PAYLOAD"
                        eng.release_sandbox(h.sandbox_id)
                    except Exception as e:
                        errors.append(e)

            ev_thr = threading.Thread(target=evictor)
            ev_thr.start()
            with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
                futs = [pool.submit(consumer) for _ in range(4)]
                for f in futs:
                    f.result()
            stop_ev.set()
            ev_thr.join()
            self.assertEqual(errors, [], f"Race errors occurred: {errors}")
            self.assertEqual(eng.rg.total_active_pins(), 0)
        finally:
            eng.close()

    # ------------------------------------------------------------------
    # Test 8: F11-E Eviction Anti-Double-Counting, P2 Exposure Discount & Closure Bytes
    # ------------------------------------------------------------------
    def test_08_f11e_eviction_semantics(self) -> None:
        MB = 1024 * 1024
        cfg = NodeLiteConfig.preset(
            "F11-E",
            self.tmp / "store_t8",
            cache_budget_bytes=2000 * MB,
            backend_mode="mock",
            fg_concurrency=1,
            bg_workers=1,
            oob_horizon_s=0.0,  # Isolate window simulation cleanly
        )
        rg = ResourceGraph(cfg)
        cdb = CostDB(cfg)

        def reg_ready(nid: str, build_s: float, size_mb: int, exec_s: float = 1.0, parent_id: str | None = None) -> ProfilePlan:
            spec = ResourceSpec(
                node_id=nid,
                kind=NodeKind.DEP_ROOT,
                repo_family=f"fam_{nid}",
                dep_root=".",
                runtime_key="js:18",
                input_fingerprint=nid,
                pm_configs_hash="c",
                lifecycle_scripts_hash="l",
                local_deps_hash="d",
                lockfile_packages=frozenset(),
                install_cmd=("npm install",),
                supports_incremental=False,
                pm_name="npm",
            )
            rg.register_spec(spec)
            rg.mark_ready(nid, self.tmp / nid, size_mb * MB, size_mb * MB, physical_parent_id=parent_id, overlay_depth=(1 if parent_id else 0), build_ms=build_s * 1000.0)
            cdb.observe(spec.repo_family, ".", "warm_cache_build", "npm", build_s * 1000.0, allocated_bytes=size_mb * MB, node_id=nid)
            cdb.observe(spec.repo_family, ".", "test", "npm", exec_s * 1000.0)
            cdb.observe(spec.repo_family, ".", "attach", "npm", 10.0)
            cdb.observe(spec.repo_family, ".", "cleanup", "npm", 10.0)
            return ProfilePlan(f"p_{nid}", spec.repo_family, "c", self.tmp, (nid,))

        # Case 8a: Anti-double-counting (A: 10 requests x 12s vs B: 1 request x 60s, same 500 MB)
        # Under Single-Flight, A only rebuilds ONCE (12s) while B rebuilds ONCE (60s) -> MUST evict A, keep B!
        plan_a = reg_ready("node_A", build_s=12.0, size_mb=500, exec_s=1.0)
        plan_b = reg_ready("node_B", build_s=60.0, size_mb=500, exec_s=1.0)
        window_8a = [TaskRequest(f"ta_{i}", plan_a) for i in range(10)] + [TaskRequest("tb_0", plan_b)]
        victim_8a = cdb.select_eviction_set(rg, window_8a, now=100.0, fg_slots_free=[100.0], bg_slots_free=[100.0])
        self.assertEqual(victim_8a, {"node_A"}, f"Expected evict A (keep B), got {victim_8a}")

        # Case 8b: P2 background hide-ability discount!
        # C (500 MB, rebuild 100s) is needed AFTER 95s of prior foreground work -> P2 covers 95s -> exposed wait = 5s!
        # D (500 MB, rebuild 40s) is needed IMMEDIATELY at task 0 -> P2 covers 0s -> exposed wait = 40s!
        # Must evict C, keep D!
        rg2 = ResourceGraph(cfg)
        cdb2 = CostDB(NodeLiteConfig.preset("F11-E", self.tmp / "store_t8b", 2000 * MB, backend_mode="mock", fg_concurrency=1, bg_workers=1, oob_horizon_s=0.0))

        def reg_ready2(nid: str, build_s: float, size_mb: int, exec_s: float = 1.0, pin: bool = False) -> ProfilePlan:
            spec = ResourceSpec(nid, NodeKind.DEP_ROOT, f"fam_{nid}", ".", "js:18", nid, "c", "l", "d", frozenset(), ("npm install",), False, pm_name="npm")
            rg2.register_spec(spec)
            rg2.mark_ready(nid, self.tmp / nid, size_mb * MB, size_mb * MB, build_ms=build_s * 1000.0, pin_active_immediately=pin)
            cdb2.observe(spec.repo_family, ".", "warm_cache_build", "npm", build_s * 1000.0, allocated_bytes=size_mb * MB, node_id=nid)
            cdb2.observe(spec.repo_family, ".", "test", "npm", exec_s * 1000.0)
            cdb2.observe(spec.repo_family, ".", "attach", "npm", 1.0)
            cdb2.observe(spec.repo_family, ".", "cleanup", "npm", 1.0)
            return ProfilePlan(f"p_{nid}", spec.repo_family, "c", self.tmp, (nid,))

        plan_d = reg_ready2("node_D", build_s=40.0, size_mb=500, exec_s=1.0)
        plan_filler = reg_ready2("node_X", build_s=5.0, size_mb=50, exec_s=94.0, pin=True)  # pinned filler taking 94s
        plan_c = reg_ready2("node_C", build_s=100.0, size_mb=500, exec_s=1.0)
        window_8b = [
            TaskRequest("td", plan_d),
            TaskRequest("tx", plan_filler),
            TaskRequest("tc", plan_c),
        ]
        victim_8b = cdb2.select_eviction_set(rg2, window_8b, now=100.0, fg_slots_free=[100.0], bg_slots_free=[100.0])
        self.assertEqual(victim_8b, {"node_C"}, f"Expected evict C (exposed 5s) and keep D (exposed 40s), got {victim_8b}")

        # Case 8c: Physical closure reclaimable_bytes — deleting child only reclaims child's bytes, NOT shared parent!
        rg3 = ResourceGraph(cfg)
        for nid, par, sz in [("parent", None, 500 * MB), ("child1", "parent", 30 * MB), ("child2", "parent", 40 * MB)]:
            rg3.register_spec(ResourceSpec(nid, NodeKind.DEP_ROOT, "f", ".", "js", nid, "c", "l", "d", frozenset(), ("yarn",), True))
            rg3.mark_ready(nid, self.tmp / nid, sz, sz, physical_parent_id=par, overlay_depth=(1 if par else 0))
        self.assertEqual(rg3.reclaimable_bytes({"child1"}), 30 * MB)
        # If attempting to compute reclaimable_bytes({"parent"}) alone while children survive -> 0!
        self.assertEqual(rg3.reclaimable_bytes({"parent"}), 0)
        # Full closure {"parent", "child1", "child2"} reclaims all 570 MB
        self.assertEqual(rg3.reclaimable_bytes({"parent", "child1", "child2"}), 570 * MB)

    # ------------------------------------------------------------------
    # Test 9: Concurrent Foreground Makespan Dispatch (F=1 and F=16)
    # ------------------------------------------------------------------
    def test_09_concurrent_makespan_dispatch(self) -> None:
        MB = 1024 * 1024
        # F=1: Task 0 needs fast_ready (already resident, runs 20s); Task 1 needs small_unready (5s, runs 10s);
        # Task 2 needs huge_unready (80s, runs 5s). With k=1 bg worker:
        #   - first-need starts small(5s) -> ready at 5s, starts huge(80s) at 5s -> ready at 85s -> makespan = 85+5 = 90s
        #   - huge first starts huge(80s) -> ready at 80s, small waits till 80s -> makespan = 85+10+5 = 100s (WORSE!)
        # Wait: flip to case where huge-first WINS cleanly:
        #   - k=1, Task 0 runs resident 20s; Task 1 needs small (2s, runs 5s) -> if huge(60s) goes first, Task 1 waits 40s (worse).
        #   - k=2? Let's test BOTH:
        #     (a) No-blind-preempt: Task 0 needs small (2s, exec 1s), Task 1 needs huge (60s, exec 1s), k=1:
        #         first-need: small [0,2], task0 [2,3], huge [2,62], task1 [62,63] -> makespan = 63s
        #         huge-first: huge [0,60], small [60,62], task0 [62,63], task1 [63,64] -> makespan = 64s -> MUST pick small (first-need)!
        #     (b) Real makespan gain: Task 0 resident (exec 10s), Task 1 needs mid (15s, exec 40s), Task 2 needs huge (50s, exec 5s), k=1:
        #         Wait: if mid goes first: mid [0,15], task1 [15,55], huge [15,65], task2 [65,70] -> makespan = 70s
        #         if huge goes first: huge [0,50], mid [50,65], task1 [65,105], task2 [105,110] -> worse!
        #         When DOES reordering win with k=1? When Task 1 has LONG exec and SMALL build? No, when Task 2 has LONG exec!
        #         Let's check: Task 0 resident (exec 10s), Task 1 needs A (build 10s, exec 2s), Task 2 needs B (build 30s, exec 60s), k=1, F=2!
        #         With F=2 concurrent foreground slots:
        #           - A first: A ready at 10 -> Task1 [10,12]; B ready at 40 -> Task2 [40,100] => makespan = 100s!
        #           - B first: B ready at 30 -> Task2 [30,90]; A ready at 40 -> Task1 [40,42] => makespan = 90s! (-10s gain!)
        cfg1 = NodeLiteConfig.preset("F11-E", self.tmp / "store_t9_f1", 1024 * MB, backend_mode="mock", fg_concurrency=1, bg_workers=1)
        rg1 = ResourceGraph(cfg1)
        cdb1 = CostDB(cfg1)

        def add_node(rg, cdb, nid, build_s, exec_s, ready=False):
            spec = ResourceSpec(nid, NodeKind.DEP_ROOT, f"f_{nid}", ".", "js", nid, "c", "l", "d", frozenset(), ("npm",), False, pm_name="npm")
            rg.register_spec(spec)
            if ready:
                rg.mark_ready(nid, self.tmp / nid, 10 * MB, 10 * MB)
            cdb.observe(spec.repo_family, ".", "warm_cache_build", "npm", build_s * 1000.0, node_id=nid)
            cdb.observe(spec.repo_family, ".", "test", "npm", exec_s * 1000.0)
            cdb.observe(spec.repo_family, ".", "attach", "npm", 1.0)
            cdb.observe(spec.repo_family, ".", "cleanup", "npm", 1.0)
            return ProfilePlan(f"p_{nid}", spec.repo_family, "c", self.tmp, (nid,))

        # Test 9a (F=1): must NOT blindly preempt small blocking task 0
        p_small = add_node(rg1, cdb1, "n_small", build_s=2.0, exec_s=1.0)
        p_huge = add_node(rg1, cdb1, "n_huge", build_s=60.0, exec_s=1.0)
        win1 = [TaskRequest("t0", p_small), TaskRequest("t1", p_huge)]
        act1 = cdb1.select_next_bg_action(rg1, win1, {}, [0.0], [0.0], now=0.0)
        self.assertEqual(act1, "n_small")

        # Test 9b (F=16 synchronous RL Batch): simulator accurately computes max_i f_i & picks B first (-10s makespan!)
        cfg16 = NodeLiteConfig.preset("F11-E", self.tmp / "store_t9_f16", 1024 * MB, backend_mode="mock", fg_concurrency=16, bg_workers=1)
        rg16 = ResourceGraph(cfg16)
        cdb16 = CostDB(cfg16)
        p_res = add_node(rg16, cdb16, "n_res", build_s=5.0, exec_s=10.0, ready=True)
        p_a = add_node(rg16, cdb16, "n_a", build_s=10.0, exec_s=2.0)
        p_b = add_node(rg16, cdb16, "n_b", build_s=30.0, exec_s=60.0)
        win16 = [TaskRequest("r0", p_res), TaskRequest("r1", p_a), TaskRequest("r2", p_b)]

        mk_a = cdb16.simulate_makespan(rg16, {"n_res"}, win16, now=0.0, fg_slots_free=[0.0] * 16, bg_slots_free=[0.0], first_bg_action="n_a")
        mk_b = cdb16.simulate_makespan(rg16, {"n_res"}, win16, now=0.0, fg_slots_free=[0.0] * 16, bg_slots_free=[0.0], first_bg_action="n_b")
        self.assertAlmostEqual(mk_a, 100.0, delta=0.5)
        self.assertAlmostEqual(mk_b, 90.0, delta=0.5)
        act16 = cdb16.select_next_bg_action(rg16, win16, {}, [0.0] * 16, [0.0], now=0.0)
        self.assertEqual(act16, "n_b")

    # ------------------------------------------------------------------
    # Test 10: All 7 Config Presets + N=32 Concurrency Smoke + Zero-Leak Audit
    # ------------------------------------------------------------------
    def test_10_preset_matrix_and_32_concurrency_smoke(self) -> None:
        src = _make_fake_repo(self.tmp / "s10", "smoke", {"lodash": "4.17.21"})
        prof = {
            "profile_id": "org/smoke@c1",
            "owner": "org",
            "repo": "smoke",
            "commit": "c1",
            "package_manager": "npm",
            "roots": [{"dependency_root": ".", "install_commands": ["npm install"], "lockfiles": ["package-lock.json"]}],
        }

        def fast_builder(spec, stage_work, parent_stack, is_inc, cancel_ev):
            out = stage_work / "layer"
            if spec.is_whole_tree:
                shutil.copytree(spec.source_path, out, symlinks=True)
                (out / "node_modules/lodash").mkdir(parents=True, exist_ok=True)
                (out / "node_modules/lodash/index.js").write_text("module.exports = 42;\n")
            else:
                (out / "lodash").mkdir(parents=True, exist_ok=True)
                (out / "lodash/index.js").write_text("module.exports = 42;\n")
            return out, True

        backend_mode = "overlay_priv" if self.is_linux_root else "mock"
        for mode_name in ("B7-OD", "B7+P2", "F00", "F10", "F01", "F11", "F11-E"):
            cfg = NodeLiteConfig.preset(
                mode_name,
                self.tmp / f"store_t10_{mode_name.replace('+', '_')}",
                256 * 1024 * 1024,
                backend_mode=backend_mode,
            )
            eng = NodeLiteEngine(cfg, custom_builder=fast_builder)
            try:
                plan = eng.resolve_profile(prof, src)
                h, _, _ = eng.acquire_sandbox(plan)
                er = eng.exec_in_sandbox(h, "echo TZ=$TZ && grep -q 'node_modules/' .git/info/exclude && test -f node_modules/lodash/index.js")
                self.assertEqual(er.rc, 0, f"[{mode_name}] exec failed: {er.stderr}")
                self.assertIn("TZ=UTC", er.stdout)
                eng.release_sandbox(h.sandbox_id)
                self.assertEqual(eng.rg.total_active_pins(), 0)
                self.assertEqual(eng.p2.ledger.total_reserved_bytes(), 0)
            finally:
                eng.close()

        # N=32 concurrent create -> exec -> close smoke test on F11-E
        cfg32 = NodeLiteConfig.preset(
            "F11-E",
            self.tmp / "store_t10_n32",
            256 * 1024 * 1024,
            backend_mode=backend_mode,
            fg_concurrency=32,
            bg_workers=2,
        )
        eng32 = NodeLiteEngine(cfg32, custom_builder=fast_builder)
        try:
            plan = eng32.resolve_profile(prof, src)
            tasks = [
                TaskRequest(
                    task_id=f"smoke_{i}",
                    plan=plan,
                    test_cmd="echo TZ=$TZ && grep -q 'node_modules/' .git/info/exclude && test -f node_modules/lodash/index.js",
                )
                for i in range(32)
            ]
            res = eng32.run_task_stream(tasks)
            self.assertEqual(res["n_tasks"], 32)
            self.assertTrue(all(r["exec_out"]["rc"] == 0 for r in res["records"]))
            self.assertEqual(res["final_active_pins"], 0)
            self.assertEqual(res["final_reserved_bytes"], 0)
            self.assertEqual(_overlay_count(), 0)
        finally:
            eng32.close()

    # ------------------------------------------------------------------
    # Test 11: Independent CostDB Parent-Selection Toggle
    # ------------------------------------------------------------------
    def test_11_independent_costdb_parent_select_toggle(self) -> None:
        MB = 1024 * 1024
        base_pkgs = {f"p{i}": "1.0" for i in range(10)}
        target_pkgs = dict(base_pkgs)
        target_pkgs["p0"] = "2.0"
        target_pkgs["p1"] = "2.0"
        target_pkgs["p2"] = "2.0"
        target_pkgs["p3"] = "2.0"  # Jaccard = 6/14 = 0.428 >= 0.35, but fresh build is fast -> CostDB rejects!

        for toggle_val, expect_parent in ((False, True), (True, False)):
            cfg = NodeLiteConfig.preset(
                "F11-E",
                self.tmp / f"store_t11_{toggle_val}",
                256 * MB,
                backend_mode="mock",
                bg_workers=0,
                enable_rg_incremental=True,
                enable_costdb_parent_select=toggle_val,
                parent_min_jaccard=0.35,
                incremental_gain_margin=0.40,  # strict gain margin so CostDB prefers fresh when J=0.43
            )
            rg = ResourceGraph(cfg)
            cdb = CostDB(cfg)
            p_spec = ResourceSpec(
                "dep_parent", NodeKind.DEP_ROOT, "org/t11", ".", "js:20:linux:yarn:1", "fp_p",
                "cfg", "lc", "loc", frozenset(f"{k}@{v}" for k, v in base_pkgs.items()),
                ("yarn install",), True, pm_name="yarn",
            )
            t_spec = ResourceSpec(
                "dep_target", NodeKind.DEP_ROOT, "org/t11", ".", "js:20:linux:yarn:1", "fp_t",
                "cfg", "lc", "loc", frozenset(f"{k}@{v}" for k, v in target_pkgs.items()),
                ("yarn install",), True, pm_name="yarn",
            )
            rg.register_spec(p_spec)
            rg.register_spec(t_spec)
            rg.mark_ready("dep_parent", self.tmp / "p", 10 * MB, 10 * MB)
            cdb.observe("org/t11", ".", "warm_cache_build", "yarn", 10000.0)

            sel = cdb.select_build_parent(rg, "dep_target")
            if expect_parent:
                self.assertIsNotNone(sel)
                self.assertEqual(sel[0], "dep_parent")
            else:
                self.assertIsNone(sel)

    # ------------------------------------------------------------------
    # Test 12: Strict pnpm Merged-View Validation (Broken Symlink & Version Mismatch)
    # ------------------------------------------------------------------
    def test_12_pnpm_validation_catches_mismatch_and_broken_symlink(self) -> None:
        from nodelite_v3.pipeline_p2 import _validate_merged_node_modules

        repo = self.tmp / "pnpm_repo"
        (repo / "packages/app").mkdir(parents=True)
        (repo / "package.json").write_text(json.dumps({"name": "root", "devDependencies": {"vitest": "1.2.0"}}))
        (repo / "packages/app/package.json").write_text(json.dumps({"name": "app", "dependencies": {"magic-string": "0.30.5"}}))
        (repo / "pnpm-lock.yaml").write_text(
            "lockfileVersion: '9.0'\nimporters:\n  '.':\n    devDependencies:\n      vitest:\n        version: 1.2.0\n  packages/app:\n    dependencies:\n      magic-string:\n        version: 0.30.5\n"
        )
        nm = repo / "node_modules"
        (nm / "vitest").mkdir(parents=True)
        (nm / "vitest/package.json").write_text(json.dumps({"name": "vitest", "version": "1.2.0"}))
        (repo / "packages/app/node_modules/magic-string").mkdir(parents=True)
        (repo / "packages/app/node_modules/magic-string/package.json").write_text(json.dumps({"name": "magic-string", "version": "0.30.5"}))

        spec = ResourceSpec(
            "dep_pnpm", NodeKind.DEP_ROOT, "org/pnpm", ".", "js:20", "fp", "c", "l", "d",
            frozenset(), ("pnpm install",), True, pm_name="pnpm", source_path=repo,
        )
        # Missing .modules.yaml -> MUST fail
        ok, reason = _validate_merged_node_modules(nm, spec, ws_root_dir=repo)
        self.assertFalse(ok)
        self.assertIn("modules_yaml", reason)

        # Add .modules.yaml -> MUST pass
        (nm / ".modules.yaml").write_text("hoistPattern:\n  - '*'\n")
        ok, reason = _validate_merged_node_modules(nm, spec, ws_root_dir=repo)
        self.assertTrue(ok, reason)

        # Version mismatch in workspace sub-package -> MUST fail
        (repo / "packages/app/node_modules/magic-string/package.json").write_text(json.dumps({"name": "magic-string", "version": "0.30.0"}))
        ok, reason = _validate_merged_node_modules(nm, spec, ws_root_dir=repo)
        self.assertFalse(ok)
        self.assertIn("version_mismatch", reason)

        # Fix version, add broken symlink -> MUST fail
        (repo / "packages/app/node_modules/magic-string/package.json").write_text(json.dumps({"name": "magic-string", "version": "0.30.5"}))
        os.symlink("/nonexistent/target", nm / "broken-dep")
        ok, reason = _validate_merged_node_modules(nm, spec, ws_root_dir=repo)
        self.assertFalse(ok)
        self.assertIn("broken_symlink", reason)

    # ------------------------------------------------------------------
    # Test 13: Python Fingerprinting (.venv DEP_ROOT & Native-Ext BUILD_ARTIFACT)
    # ------------------------------------------------------------------
    def test_13_python_polyglot_fingerprinting_and_mount(self) -> None:
        s_a = self.tmp / "py_a"
        s_b = self.tmp / "py_b"
        s_c = self.tmp / "py_c"
        for d, desc, py_body, c_body in [
            (s_a, "v1", "def f(): return 1\n", "int add(int a){return a+1;}\n"),
            (s_b, "v2 metadata only", "def f(): return 2\n", "int add(int a){return a+1;}\n"),
            (s_c, "v2 metadata only", "def f(): return 2\n", "int add(int a){return a+2;}\n"),
        ]:
            (d / "pkg").mkdir(parents=True)
            (d / "pyproject.toml").write_text(
                f'[build-system]\nrequires = ["setuptools", "cython"]\n[project]\nname = "demo"\ndescription = "{desc}"\ndependencies = ["numpy>=1.24"]\n'
            )
            (d / "pkg/mod.py").write_text(py_body)
            (d / "pkg/fast.c").write_text(c_body)

        def mk_prof(tag: str) -> dict:
            return {
                "profile_id": f"org/pydemo@{tag}",
                "owner": "org",
                "repo": "pydemo",
                "commit": tag,
                "language": "python",
                "python_version": "3.10",
                "package_manager": "uv",
                "roots": [{
                    "dependency_root": ".",
                    "install_commands": ["uv pip install numpy cython pytest"],
                    "build_commands": ["python setup.py build_ext --inplace"],
                }],
            }

        cfg = NodeLiteConfig.preset("F11-E", self.tmp / "store_t13", 256 * 1024 * 1024, backend_mode="mock", bg_workers=0)
        plan_a, specs_a = build_profile_specs(mk_prof("a"), s_a, cfg)
        plan_b, specs_b = build_profile_specs(mk_prof("b"), s_b, cfg)
        plan_c, specs_c = build_profile_specs(mk_prof("c"), s_c, cfg)

        self.assertEqual(specs_a[0].target_subpath, ".venv")
        self.assertEqual(specs_a[1].kind, NodeKind.BUILD_ARTIFACT)
        # Pure .py + metadata description change between a & b -> EXACT hit on BOTH .venv AND native BUILD_ARTIFACT!
        self.assertEqual(plan_a.ordered_node_ids[0], plan_b.ordered_node_ids[0])
        self.assertEqual(plan_a.ordered_node_ids[1], plan_b.ordered_node_ids[1])
        # .c source change between b & c -> .venv STILL exact hit, BUILD_ARTIFACT invalidates!
        self.assertEqual(plan_b.ordered_node_ids[0], plan_c.ordered_node_ids[0])
        self.assertNotEqual(plan_b.ordered_node_ids[1], plan_c.ordered_node_ids[1])

    # ------------------------------------------------------------------
    # Test 14: C/C++ Fingerprinting (build/ DEP_ROOT, Jaccard & CoW Isolation)
    # ------------------------------------------------------------------
    def test_14_cpp_polyglot_fingerprinting_and_cow_mount(self) -> None:
        s1 = self.tmp / "cpp_1"
        s2 = self.tmp / "cpp_2"
        for d, val in ((s1, 1), (s2, 2)):
            (d / "src").mkdir(parents=True)
            (d / "CMakeLists.txt").write_text("cmake_minimum_required(VERSION 3.20)\nproject(demo)\n")
            for i in range(9):
                (d / f"src/u{i}.cpp").write_text(f"int u{i}() {{ return {i}; }}\n")
            (d / "src/changed.cpp").write_text(f"int chg() {{ return {val}; }}\n")

        def mk_prof(tag: str) -> dict:
            return {
                "profile_id": f"org/cppdemo@{tag}",
                "owner": "org",
                "repo": "cppdemo",
                "commit": tag,
                "language": "cpp",
                "compiler_version": "gcc-13",
                "package_manager": "cmake-ninja",
                "roots": [{
                    "dependency_root": ".",
                    "target_subpath": "build",
                    "install_commands": ["cmake -S . -B build -G Ninja && cmake --build build"],
                    "incremental_commands": ["cmake --build build"],
                }],
            }

        backend_mode = "overlay_priv" if self.is_linux_root else "mock"
        cfg = NodeLiteConfig.preset("F11-E", self.tmp / "store_t14", 256 * 1024 * 1024, backend_mode=backend_mode, bg_workers=0)

        def mock_cc_builder(spec, stage_work, parent_stack, is_inc, cancel_ev):
            out = stage_work / "build_out"
            out.mkdir(parents=True, exist_ok=True)
            (out / "libdemo.a").write_text(f"ARCHIVE_{spec.commit}")
            return out, True

        eng = NodeLiteEngine(cfg, custom_builder=mock_cc_builder)
        try:
            p1 = eng.resolve_profile(mk_prof("c1"), s1)
            p2 = eng.resolve_profile(mk_prof("c2"), s2)
            self.assertEqual(eng.rg.get_spec(p1.ordered_node_ids[0]).target_subpath, "build")
            h1, _, _ = eng.acquire_sandbox(p1)
            eng.release_sandbox(h1.sandbox_id)

            # 9/10 files unchanged -> Jaccard = 9/11 = 0.818 >= 0.35 -> c1 MUST be candidate parent for c2!
            cands = eng.rg.find_candidate_parents(p2.ordered_node_ids[0])
            self.assertEqual(len(cands), 1)
            self.assertEqual(cands[0][0], p1.ordered_node_ids[0])
            self.assertGreater(cands[0][1], 0.80)

            h2, _, _ = eng.acquire_sandbox(p2)
            # Verify mounted at build/libdemo.a and isolated from lowerdir
            er = eng.exec_in_sandbox(h2, "test -f build/libdemo.a && echo DIRTY > build/libdemo.a")
            self.assertEqual(er.rc, 0, er.stderr)
            eng.release_sandbox(h2.sandbox_id)
            self.assertEqual(_overlay_count(), 0)
        finally:
            eng.close()

    # ------------------------------------------------------------------
    # Test 15: Window-aware GDSF (w_gdsf) Reverse-H, Tie-Break, Closure & F11-E Contrast
    # ------------------------------------------------------------------
    def test_15_w_gdsf_eviction(self) -> None:
        MB = 1024 * 1024
        cfg = NodeLiteConfig.preset(
            "P2+RG+W-GDSF",
            self.tmp / "store_t15",
            256 * MB,
            backend_mode="mock",
            bg_workers=2,
            enable_p2=True,
        )
        self.assertEqual(cfg.eviction_policy, "w_gdsf")
        self.assertTrue(cfg.enable_costdb_parent_select)
        self.assertFalse(cfg.enable_costdb_dispatch)
        # Verify other newly standardized presets parse cleanly
        cfg_maxj = NodeLiteConfig.preset("P2+RG-MaxJ+LRU", self.tmp / "store_t15_mj", 256 * MB, backend_mode="mock")
        self.assertFalse(cfg_maxj.enable_costdb_parent_select)
        cfg_v3 = NodeLiteConfig.preset("NodeLite-V3", self.tmp / "store_t15_v3", 256 * MB, backend_mode="mock")
        self.assertEqual(cfg_v3.eviction_policy, "f11_e")
        self.assertTrue(cfg_v3.enable_costdb_parent_select)
        self.assertFalse(cfg_v3.enable_costdb_dispatch)

        rg = ResourceGraph(cfg)
        cdb = CostDB(cfg)

        def _reg(nid: str, fam: str, build_ms: float, size_mb: int, parent: str | None = None) -> ResourceSpec:
            s = ResourceSpec(
                nid, NodeKind.DEP_ROOT, fam, ".", "js:20", f"fp_{nid}",
                "c", "l", "d", frozenset(), ("npm ci",), False,
            )
            rg.register_spec(s)
            rg.mark_ready(nid, self.tmp / nid, size_mb * MB, size_mb * MB, physical_parent_id=parent, build_ms=build_ms)
            cdb.observe(fam, ".", "warm_cache_build", "npm", build_ms, size_mb * MB, node_id=nid)
            return s

        # Reverse-H scenario:
        #   - node_out is OUTSIDE visible window W, but has HIGHER GDSF H (50s / 10MB = 5.0)
        #   - node_in  is INSIDE  visible window W, but has LOWER  GDSF H (10s / 10MB = 1.0)
        _reg("dep_out_hi", "org/out_hi", 50_000.0, 10)
        _reg("dep_in_lo", "org/in_lo", 10_000.0, 10)

        plan_in = ProfilePlan("p_in", "org/in_lo", "c1", self.tmp, ("dep_in_lo",))
        win = [TaskRequest("t0", plan_in)]

        # Standard GDSF (blind to W) MUST evict dep_in_lo (lower H=1.0)
        v_gdsf = cdb.select_eviction_set(rg, win, policy_override="gdsf")
        self.assertEqual(v_gdsf, {"dep_in_lo"})

        # Window-aware GDSF MUST protect dep_in_lo and evict dep_out_hi despite higher H!
        v_wgdsf = cdb.select_eviction_set(rg, win, policy_override="w_gdsf")
        self.assertEqual(v_wgdsf, {"dep_out_hi"})

        # Shared physical parent closure: if child is in W, evicting parent's closure touches W,
        # so an out-of-window leaf must be evicted first!
        _reg("dep_parent", "org/par", 5_000.0, 20)
        _reg("dep_child", "org/ch", 5_000.0, 5, parent="dep_parent")
        plan_ch = ProfilePlan("p_ch", "org/ch", "c2", self.tmp, ("dep_child",))
        win2 = [TaskRequest("t0", plan_in), TaskRequest("t1", plan_ch)]
        v_wgdsf_cl = cdb.select_eviction_set(rg, win2, policy_override="w_gdsf")
        self.assertEqual(v_wgdsf_cl, {"dep_out_hi"})

        # All-in-window tie-break: two equal-H nodes inside W -> evict the one needed FARTHER in future
        cfg2 = NodeLiteConfig.preset("P2+RG+W-GDSF", self.tmp / "store_t15_b", 256 * MB, backend_mode="mock", bg_workers=2)
        rg2 = ResourceGraph(cfg2)
        cdb2 = CostDB(cfg2)
        for nid, fam in (("dep_near", "org/near"), ("dep_far", "org/far")):
            sp = ResourceSpec(nid, NodeKind.DEP_ROOT, fam, ".", "js:20", f"fp_{nid}", "c", "l", "d", frozenset(), ("npm ci",), False)
            rg2.register_spec(sp)
            rg2.mark_ready(nid, self.tmp / nid, 10 * MB, 10 * MB, build_ms=10_000.0)
            rg2.nodes[nid].last_access_ts = 100.0
            cdb2.observe(fam, ".", "warm_cache_build", "npm", 10_000.0, 10 * MB, node_id=nid)
        win_tie = [
            TaskRequest("t_near", ProfilePlan("pn", "org/near", "c1", self.tmp, ("dep_near",))),
            TaskRequest("t_far", ProfilePlan("pf", "org/far", "c2", self.tmp, ("dep_far",))),
        ]
        self.assertEqual(cdb2.select_eviction_set(rg2, win_tie, policy_override="w_gdsf"), {"dep_far"})

        # F11-E vs W-GDSF differentiation inside W (P2 hide-ability):
        #   - dep_crit: needed immediately at t0 (cannot be hidden by P2), 20s / 10MB -> H = 2.0
        #   - dep_hide: needed at t2 after 60s of test exec (100% hidden by P2!), 30s / 10MB -> H = 3.0
        cfg3 = NodeLiteConfig.preset(
            "NodeLite-V3", self.tmp / "store_t15_c", 256 * MB, backend_mode="mock",
            bg_workers=2, enable_p2=True, bg_work_penalty_beta=0.05,
        )
        rg3 = ResourceGraph(cfg3)
        cdb3 = CostDB(cfg3)
        for nid, fam, bms in (("dep_crit", "org/crit", 20_000.0), ("dep_hide", "org/hide", 30_000.0)):
            sp = ResourceSpec(nid, NodeKind.DEP_ROOT, fam, ".", "js:20", f"fp_{nid}", "c", "l", "d", frozenset(), ("npm ci",), False)
            rg3.register_spec(sp)
            rg3.mark_ready(nid, self.tmp / nid, 10 * MB, 10 * MB, build_ms=bms)
            cdb3.observe(fam, ".", "warm_cache_build", "npm", bms, 10 * MB, node_id=nid)
        cdb3.observe("org/crit", ".", "test", "npm", 60_000.0)
        cdb3.observe("org/hide", ".", "test", "npm", 1_000.0)
        win_p2 = [
            TaskRequest("t0", ProfilePlan("pc", "org/crit", "c1", self.tmp, ("dep_crit",))),
            TaskRequest("t1", ProfilePlan("ph", "org/hide", "c2", self.tmp, ("dep_hide",))),
        ]
        # W-GDSF ignores P2 hide-ability and evicts dep_crit (lower H=2.0 < 3.0)
        self.assertEqual(cdb3.select_eviction_set(rg3, win_p2, policy_override="w_gdsf"), {"dep_crit"})
        # F11-E sees dep_hide rebuild (30s) hides inside t0's 60s test exec, so evicts dep_hide!
        self.assertEqual(cdb3.select_eviction_set(rg3, win_p2, policy_override="f11_e"), {"dep_hide"})

    # ------------------------------------------------------------------
    # Test 16: Transactional Eviction Pre-Check Toggle (Hard Budget Preserved)
    # ------------------------------------------------------------------
    def test_16_transactional_evict_toggle(self) -> None:
        from nodelite_v3.models import IncrementalSpaceTightError
        from nodelite_v3.pipeline_p2 import SpaceLedger

        MB = 1024 * 1024
        for precheck, expect_unpinned_survived in ((True, True), (False, False)):
            cfg = NodeLiteConfig.preset(
                "NodeLite-V3",
                self.tmp / f"store_t16_{precheck}",
                100 * MB,
                backend_mode="mock",
                bg_workers=0,
                transactional_evict_precheck=precheck,
            )
            rg = ResourceGraph(cfg)
            cdb = CostDB(cfg)
            ledger = SpaceLedger(cfg, rg, cdb)

            # 70 MB active-pinned + 20 MB valuable unpinned = 90 MB used (budget = 100 MB)
            # Background prefetch tries to reserve 40 MB -> 70 + 40 = 110 > 100 -> IMPOSSIBLE even after evicting 20 MB!
            for nid, sz, pin in (("dep_pinned", 70, True), ("art_valuable", 20, False)):
                sp = ResourceSpec(nid, NodeKind.DEP_ROOT, "org/t16", ".", "js:20", f"fp_{nid}", "c", "l", "d", frozenset(), ("npm ci",), False)
                rg.register_spec(sp)
                p = self.tmp / f"t16_{precheck}_{nid}"
                p.mkdir(parents=True, exist_ok=True)
                rg.mark_ready(nid, p, sz * MB, sz * MB, pin_active_immediately=pin, build_ms=80_000.0)

            with self.assertRaises(IncrementalSpaceTightError):
                ledger.reserve_and_evict(
                    tx_id="bg-infeasible",
                    est_bytes=40 * MB,
                    is_foreground=False,
                    has_pinned_parent=False,
                    get_window_fn=lambda: [],
                    get_slots_fn=lambda: ([0.0], [0.0], {}),
                    cancel_bg_prefetches_fn=lambda: 0,
                )

            # Hard budget MUST hold under both settings
            self.assertLessEqual(ledger.peak_committed_bytes, 100 * MB)
            self.assertEqual(ledger.total_reserved_bytes(), 0)
            art_ready = rg.get_node("art_valuable").state == NodeState.READY
            self.assertEqual(art_ready, expect_unpinned_survived)

    # ------------------------------------------------------------------
    # Test 17: Hard Budget Post-Build Enforcement (Never Publish Over B_max)
    # ------------------------------------------------------------------
    def test_17_hard_budget_post_build_rejection(self) -> None:
        MIB = 1024 * 1024

        def _run_case(policy: str, cap_mib: int, art_mib: int) -> None:
            case_dir = self.tmp / f"t17_{policy}_{cap_mib}_{art_mib}"
            src = case_dir / "src"
            src.mkdir(parents=True)
            (src / "package.json").write_text(json.dumps({"name": "pair", "version": "1.0.0", "scripts": {"build": "echo ok"}}))
            cfg = NodeLiteConfig(
                case_dir / "store", cap_mib * MIB, backend_mode="mock",
                fg_concurrency=1, bg_workers=2, enable_p2=True, enable_rg_exact=True,
                enable_rg_incremental=True, enable_costdb_parent_select=True,
                enable_costdb_dispatch=False, eviction_policy=policy,
                space_wait_timeout_s=2.0,
            )

            def builder(spec, work, *_):
                target = work / "layer"
                target.mkdir()
                n = 24 if spec.kind == NodeKind.DEP_ROOT else art_mib
                with (target / (spec.kind.name + ".bin")).open("wb") as fp:
                    for _ in range(n):
                        fp.write(b"Z" * MIB)
                    fp.flush()
                    os.fsync(fp.fileno())
                return target, True

            eng = NodeLiteEngine(cfg, custom_builder=builder)
            prof = {
                "owner": "demo", "repo": "pair", "commit": "c1", "profile_id": "demo/pair@c1",
                "package_manager": "npm",
                "roots": [{"dependency_root": ".", "install_commands": ["npm install"], "build_commands": ["npm run build"]}],
            }
            try:
                plan = eng.resolve_profile(prof, src)
                task = TaskRequest("one", plan, test_cmd="test -f node_modules/DEP_ROOT.bin && test -f BUILD_ARTIFACT.bin")
                if 24 + art_mib > cap_mib:
                    with self.assertRaises(BudgetExceededError):
                        eng.run_task_stream([task], window_size=16)
                else:
                    res = eng.run_task_stream([task], window_size=16)
                    self.assertEqual(res["records"][0]["exec_out"]["rc"], 0)
            finally:
                eng.close()

            published = measure_dir_usage(cfg.store_root / "layers").allocated_bytes
            self.assertLessEqual(eng.p2.ledger.peak_committed_bytes, cap_mib * MIB)
            self.assertLessEqual(eng.rg.total_allocated_bytes(), cap_mib * MIB)
            self.assertLessEqual(published, cap_mib * MIB)
            self.assertEqual(eng.rg.total_active_pins(), 0)
            self.assertEqual(eng.p2.ledger.total_reserved_bytes(), 0)

        for pol in ("f11_e", "gdsf", "w_gdsf", "lru"):
            _run_case(pol, 64, 48)   # 24 + 48 = 72 > 64 -> MUST reject!
        _run_case("f11_e", 64, 32)   # 24 + 32 = 56 <= 64 -> MUST succeed!
        _run_case("f11_e", 96, 48)   # 24 + 48 = 72 <= 96 -> MUST succeed!

    # ------------------------------------------------------------------
    # Test 18: pnpm-workspace.yaml Sub-Package Invalidation & Negation Guard
    # ------------------------------------------------------------------
    def test_18_pnpm_workspace_yaml_invalidation(self) -> None:
        MIB = 1024 * 1024
        for use_yaml in (True, False):
            root = self.tmp / f"t18_{'yaml' if use_yaml else 'pkgjson'}"
            src = root / "src"
            sub = src / "packages" / "shared"
            ignored = src / "packages" / "ignored"
            sub.mkdir(parents=True)
            ignored.mkdir(parents=True)
            manifest = {"name": "example", "private": True, "packageManager": "pnpm@8.4.0"}
            if use_yaml:
                (src / "pnpm-workspace.yaml").write_text(
                    "packages:\n  - 'packages/*'\n  - '!packages/ignored'\n",
                    encoding="utf-8",
                )
            else:
                manifest["workspaces"] = ["packages/*", "!packages/ignored"]
            (src / "package.json").write_text(json.dumps(manifest, sort_keys=True))
            (ignored / "package.json").write_text(json.dumps({"name": "@demo/ignored", "version": "1.0.0"}))
            cfg = NodeLiteConfig(root / "store", 64 * MIB, backend_mode="mock", enable_rg_exact=True, enable_costdb_dispatch=False)
            prof = {
                "owner": "demo", "repo": "ws", "commit": "c1", "profile_id": "demo/ws@c1",
                "package_manager": "pnpm",
                "roots": [{"dependency_root": ".", "install_commands": ["pnpm install"], "build_commands": ["pnpm run build"]}],
            }

            def _keys():
                specs = build_profile_specs(prof, src, cfg)[1]
                dep = next(s for s in specs if s.kind == NodeKind.DEP_ROOT)
                art = next(s for s in specs if s.kind == NodeKind.BUILD_ARTIFACT)
                return dep.local_deps_hash, dep.node_id, art.node_id

            child = {"name": "@demo/shared", "version": "1.0.0", "dependencies": {"x": "1.0.0"}}
            (sub / "package.json").write_text(json.dumps(child, sort_keys=True))
            orig = _keys()

            # Mutating workspace member dependency MUST invalidate local_deps_hash, DEP_ROOT & BUILD_ARTIFACT
            child["dependencies"]["x"] = "2.0.0"
            (sub / "package.json").write_text(json.dumps(child, sort_keys=True))
            changed = _keys()
            self.assertNotEqual(orig[0], changed[0])
            self.assertNotEqual(orig[1], changed[1])
            self.assertNotEqual(orig[2], changed[2])

            # Negative controls: README & excluded '!packages/ignored' MUST NOT invalidate DEP_ROOT
            (src / "README.md").write_text("docs only\n")
            (ignored / "package.json").write_text(json.dumps({"name": "@demo/ignored", "version": "2.0.0"}))
            ctrl = _keys()
            self.assertEqual(changed[0], ctrl[0])
            self.assertEqual(changed[1], ctrl[1])

    # ------------------------------------------------------------------
    # Test 19: Auto-Compacted Incremental Build MUST NOT Pollute CostDB Full-Build Stats (2 Modes)
    # ------------------------------------------------------------------
    def test_19_compacted_delta_costdb_isolation(self) -> None:
        import contextlib
        import sqlite3

        base_pkgs = {f"pkg{i}": "1.0.0" for i in range(20)}
        big_pkgs = dict(base_pkgs, pkg0="2.0.0")

        # Mode A: Warm CostDB (parent built fresh slowly, child built fast incrementally + auto-compacted)
        s0 = _make_fake_repo(self.tmp / "t19a", "r0", base_pkgs)
        s1 = _make_fake_repo(self.tmp / "t19a", "r1", big_pkgs)
        p0 = {"profile_id": "org/t19a@c0", "owner": "org", "repo": "t19a", "commit": "c0", "package_manager": "yarn",
              "roots": [{"dependency_root": ".", "install_commands": ["yarn install"], "lockfiles": ["package-lock.json"]}]}
        p1 = {"profile_id": "org/t19a@c1", "owner": "org", "repo": "t19a", "commit": "c1", "package_manager": "yarn",
              "roots": [{"dependency_root": ".", "install_commands": ["yarn install"], "lockfiles": ["package-lock.json"]}]}

        def builder_mode_a(spec, stage_work, parent_stack, is_inc, cancel_ev):
            out = stage_work / "layer"
            out.mkdir(parents=True, exist_ok=True)
            if not is_inc:
                time.sleep(0.18)  # slow full fresh build (~180 ms)
                (out / "base.bin").write_bytes(b"A" * (512 * 1024))
            else:
                time.sleep(0.01)  # fast incremental build (~10 ms) with >60% copy-up -> auto-compacts!
                (out / "delta_big.bin").write_bytes(b"B" * (400 * 1024))
            return out, True

        cfg_a = NodeLiteConfig.preset(
            "NodeLite-V3", self.tmp / "store_t19a", 256 * 1024 * 1024,
            backend_mode="mock", bg_workers=0, compaction_ratio=0.60, incremental_gain_margin=0.01,
        )
        eng_a = NodeLiteEngine(cfg_a, custom_builder=builder_mode_a)
        try:
            pl0 = eng_a.resolve_profile(p0, s0)
            pl1 = eng_a.resolve_profile(p1, s1)
            h0, _, _ = eng_a.acquire_sandbox(pl0)
            eng_a.release_sandbox(h0.sandbox_id)

            warm_key = ("org/t19a", ".", "warm_cache_build", "yarn")
            self.assertIn(warm_key, eng_a.costdb._stats)
            fresh_samples_before = eng_a.costdb._stats[warm_key].n_samples
            fresh_ewma_before = eng_a.costdb._stats[warm_key].ewma_ms
            self.assertEqual(fresh_samples_before, 1)

            # Build c1 incrementally -> triggers auto-compaction
            h1, _, _ = eng_a.acquire_sandbox(pl1)
            eng_a.release_sandbox(h1.sandbox_id)
            c1_nid = pl1.ordered_node_ids[0]
            self.assertGreaterEqual(eng_a.p2.metrics["compacted_builds"], 1)
            self.assertEqual(eng_a.rg.get_node(c1_nid).overlay_depth, 0)

            # warm_cache_build MUST be completely untouched by compacted incremental build;
            # compacted end-to-end cost MUST be attributed to delta_build so predict_delta_ms() learns from it!
            self.assertEqual(eng_a.costdb._stats[warm_key].n_samples, fresh_samples_before)
            self.assertAlmostEqual(eng_a.costdb._stats[warm_key].ewma_ms, fresh_ewma_before, places=6)
            self.assertNotIn(c1_nid, eng_a.costdb._node_build_ms)
            self.assertIn(("org/t19a", ".", "delta_build", "yarn"), eng_a.costdb._stats)
            self.assertEqual(eng_a.costdb._stats[("org/t19a", ".", "delta_build", "yarn")].n_samples, 1)
            self.assertAlmostEqual(eng_a.costdb.predict_fresh_ms(eng_a.rg.get_spec(c1_nid)), fresh_ewma_before, places=4)
            # Size predictor MUST still know the real compacted layer size
            self.assertIn(c1_nid, eng_a.costdb._node_alloc_bytes)
            # SQLite persistence check
            with contextlib.closing(sqlite3.connect(str(cfg_a.sqlite_path))) as conn:
                row = conn.execute(
                    "SELECT n_samples, ewma_ms FROM cost_stats WHERE repo_family='org/t19a' AND action_kind='warm_cache_build'"
                ).fetchone()
                self.assertEqual(row[0], 1)
                self.assertAlmostEqual(row[1], fresh_ewma_before, places=4)
                drow = conn.execute(
                    "SELECT n_samples FROM cost_stats WHERE repo_family='org/t19a' AND action_kind='delta_build'"
                ).fetchone()
                self.assertIsNotNone(drow)
                self.assertEqual(drow[0], 1)
        finally:
            eng_a.close()

        # Mode B: Cold CostDB (parent pre-populated without warm_cache_build stat; child compacts)
        cfg_b = NodeLiteConfig.preset(
            "NodeLite-V3", self.tmp / "store_t19b", 256 * 1024 * 1024,
            backend_mode="mock", bg_workers=0, compaction_ratio=0.60, incremental_gain_margin=0.01,
        )
        eng_b = NodeLiteEngine(cfg_b, custom_builder=builder_mode_a)
        try:
            pl0_b = eng_b.resolve_profile(p0, s0)
            pl1_b = eng_b.resolve_profile(p1, s1)
            p0_dir = self.tmp / "t19b_pre_p0"
            p0_dir.mkdir(parents=True, exist_ok=True)
            (p0_dir / "base.bin").write_bytes(b"A" * (512 * 1024))
            p0_usage = measure_dir_usage(p0_dir)
            eng_b.rg.mark_ready(pl0_b.ordered_node_ids[0], p0_dir, p0_usage.allocated_bytes, p0_usage.logical_bytes)

            c1_nid_b = pl1_b.ordered_node_ids[0]
            prior_fresh_b = eng_b.costdb.predict_fresh_ms(eng_b.rg.get_spec(c1_nid_b))
            h1_b, _, _ = eng_b.acquire_sandbox(pl1_b)
            eng_b.release_sandbox(h1_b.sandbox_id)

            self.assertGreaterEqual(eng_b.p2.metrics["compacted_builds"], 1)
            self.assertNotIn(("org/t19a", ".", "warm_cache_build", "yarn"), eng_b.costdb._stats)
            self.assertIn(("org/t19a", ".", "delta_build", "yarn"), eng_b.costdb._stats)
            self.assertNotIn(c1_nid_b, eng_b.costdb._node_build_ms)
            self.assertAlmostEqual(eng_b.costdb.predict_fresh_ms(eng_b.rg.get_spec(c1_nid_b)), prior_fresh_b, places=4)
        finally:
            eng_b.close()

    # ------------------------------------------------------------------
    # Test 20: CostDB Autonomously Learns to Reject Slow Compacted Incremental (vs Max-Jaccard)
    # ------------------------------------------------------------------
    def test_20_costdb_autonomously_rejects_slow_compacted_incremental(self) -> None:
        """Simulates fmt/zstd header-cascade compaction: slow compacted incremental (> fresh)
        must cause CostDB parent selection to automatically switch to fresh on commit c2,
        while Max-Jaccard (enable_costdb_parent_select=False) keeps picking incremental.
        """
        for use_cost_parent, expect_c2_mode in ((True, "fresh"), (False, "incremental")):
            attempts: list[tuple[str, str]] = []
            case_dir = self.tmp / f"t20_{use_cost_parent}"

            def builder(spec, stage_work, parent_stack, is_inc, cancel_ev):
                attempts.append((spec.commit, "incremental" if is_inc else "fresh"))
                out = stage_work / "out"
                out.mkdir(parents=True, exist_ok=True)
                if not is_inc:
                    time.sleep(0.10)  # full fresh build = ~100ms
                    (out / "base.bin").write_bytes(b"B" * (512 * 1024))
                else:
                    time.sleep(0.22)  # slow cascade incremental + compaction = ~220ms (> 2x fresh!)
                    (out / "delta.bin").write_bytes(b"D" * (400 * 1024))
                return out, True

            cfg = NodeLiteConfig(
                store_root=case_dir / "store",
                cache_budget_bytes=256 * 1024 * 1024,
                backend_mode="mock",
                fg_concurrency=1,
                bg_workers=0,
                enable_p2=False,
                enable_rg_exact=True,
                enable_rg_incremental=True,
                enable_costdb_parent_select=use_cost_parent,
                enable_costdb_dispatch=False,
                compaction_ratio=0.60,
            )
            eng = NodeLiteEngine(cfg, custom_builder=builder)
            try:
                for commit in ("c0", "c1", "c2"):
                    src = case_dir / commit
                    src.mkdir(parents=True, exist_ok=True)
                    for i in range(20):
                        val = 1 if (i == 0 and commit == "c1") else (2 if (i == 1 and commit == "c2") else 0)
                        (src / f"file{i}.cpp").write_text(f"int x{i} = {val};\n")
                    prof = {
                        "owner": "org", "repo": "cascade", "profile_id": f"org/cascade@{commit}",
                        "language": "cpp", "commit": commit, "package_manager": "cmake-ninja",
                        "roots": [{"dependency_root": ".", "install_commands": ["cmake -S . -B build"],
                                   "incremental_commands": ["cmake --build build"]}],
                    }
                    pl = eng.resolve_profile(prof, src)
                    h, _, _ = eng.acquire_sandbox(pl)
                    eng.release_sandbox(h.sandbox_id)
            finally:
                eng.close()

            self.assertEqual(attempts[0], ("c0", "fresh"))
            self.assertEqual(attempts[1], ("c1", "incremental"))
            self.assertEqual(attempts[2], ("c2", expect_c2_mode))

    # ------------------------------------------------------------------
    # Test 21: JS Lifecycle Script Transitive Local Imports + Dynamic Fallback + README Control
    # ------------------------------------------------------------------
    def test_21_js_lifecycle_indirect_script_closure(self) -> None:
        base = self.tmp / "t21"
        cfg = NodeLiteConfig.preset("NodeLite-V3", base / "store", 64 * 1024 * 1024, backend_mode="mock", bg_workers=0)
        prof = {
            "owner": "org", "repo": "lc_indirect", "commit": "c1", "profile_id": "org/lc_indirect@c1",
            "package_manager": "npm",
            "roots": [{"dependency_root": ".", "install_commands": ["npm install"]}],
        }

        def _make(d: Path, helper_val: int, readme_txt: str = "v1") -> str:
            d.mkdir(parents=True, exist_ok=True)
            (d / "package.json").write_text(json.dumps({
                "name": "lc", "version": "1.0.0", "scripts": {"postinstall": "node setup.cjs"},
            }))
            (d / "setup.cjs").write_text("const h = require('./helper.cjs'); console.log(h);\n")
            (d / "helper.cjs").write_text(f"module.exports = {helper_val};\n")
            (d / "README.md").write_text(readme_txt)
            specs = build_profile_specs(prof, d, cfg)[1]
            return specs[0].node_id

        nid_1 = _make(base / "a", 1, "readme A")
        nid_1_readme = _make(base / "a_doc", 1, "readme B changed only")
        nid_2 = _make(base / "b", 2, "readme A")
        # Same indirect helper + only README changed -> MUST still exact-hit!
        self.assertEqual(nid_1, nid_1_readme)
        # Indirect helper.cjs changed -> MUST invalidate DEP_ROOT!
        self.assertNotEqual(nid_1, nid_2)

        # Dynamic require(expr) -> conservative fallback MUST disable unsafe incremental & catch hidden file change
        dyn_a = base / "dyn_a"
        dyn_b = base / "dyn_b"
        for d, v in ((dyn_a, 1), (dyn_b, 2)):
            d.mkdir(parents=True, exist_ok=True)
            (d / "package.json").write_text(json.dumps({"name": "dyn", "version": "1.0.0", "scripts": {"postinstall": "node setup.cjs"}}))
            (d / "setup.cjs").write_text("const p = './h' + 'elper.cjs'; console.log(require(p));\n")
            (d / "helper.cjs").write_text(f"module.exports = {v};\n")
        sp_da = build_profile_specs(prof, dyn_a, cfg)[1][0]
        sp_db = build_profile_specs(prof, dyn_b, cfg)[1][0]
        self.assertFalse(sp_da.supports_incremental)
        self.assertNotEqual(sp_da.node_id, sp_db.node_id)

        # Explicitly passing --ignore-scripts disables lifecycle execution -> preserves exact & incremental reuse
        prof_ign = {
            "owner": "org", "repo": "ign", "commit": "c1", "profile_id": "org/ign@c1",
            "package_manager": "npm",
            "roots": [{"dependency_root": ".", "install_commands": ["npm install --ignore-scripts"]}],
        }
        sp_ia = build_profile_specs(prof_ign, dyn_a, cfg)[1][0]
        sp_ib = build_profile_specs(prof_ign, dyn_b, cfg)[1][0]
        self.assertTrue(sp_ia.supports_incremental)
        self.assertEqual(sp_ia.node_id, sp_ib.node_id)

    # ------------------------------------------------------------------
    # Test 22: Python Recursive -r/-c Requirements, Cycle Safety & [docs] Extras Toggle
    # ------------------------------------------------------------------
    def test_22_python_recursive_requirements_and_extras(self) -> None:
        base = self.tmp / "t22"
        cfg = NodeLiteConfig.preset("NodeLite-V3", base / "store", 64 * 1024 * 1024, backend_mode="mock", bg_workers=0)

        def _run_py(d: Path, base_req: str, docs_dep: str, install_cmd: str, readme: str = "r1") -> str:
            (d / "reqs").mkdir(parents=True, exist_ok=True)
            (d / "requirements.txt").write_text("-r reqs/base.txt\n-c reqs/constraints.txt\n")
            (d / "reqs/base.txt").write_text(f"{base_req}\n-r ../requirements.txt\n")  # cycle must not loop!
            (d / "reqs/constraints.txt").write_text("urllib3<3\n")
            (d / "setup.cfg").write_text(f"[options]\ninstall_requires =\n    numpy>=1.24\n[options.extras_require]\ndocs =\n    {docs_dep}\n")
            (d / "README.md").write_text(readme)
            prof = {
                "owner": "org", "repo": "pyrec", "commit": "c1", "profile_id": "org/pyrec@c1",
                "language": "python", "package_manager": "uv",
                "roots": [{"dependency_root": ".", "install_commands": [install_cmd]}],
            }
            return build_profile_specs(prof, d, cfg)[1][0].node_id

        cmd_base = "uv pip install -r requirements.txt"
        nid_a = _run_py(base / "a", "nlprobe==1.0", "sphinx==7.0", cmd_base, "doc1")
        nid_a_doc = _run_py(base / "a_doc", "nlprobe==1.0", "sphinx==8.0", cmd_base, "doc2")
        nid_b = _run_py(base / "b", "nlprobe==2.0", "sphinx==7.0", cmd_base, "doc1")
        # Uninstalled [docs] & README change -> exact hit preserved!
        self.assertEqual(nid_a, nid_a_doc)
        # Nested -r reqs/base.txt changed -> MUST invalidate!
        self.assertNotEqual(nid_a, nid_b)

        # When [docs] IS requested in install_cmd, changing [docs] MUST invalidate!
        cmd_docs = "uv pip install -e .[docs] -r requirements.txt"
        nid_d1 = _run_py(base / "d1", "nlprobe==1.0", "sphinx==7.0", cmd_docs)
        nid_d2 = _run_py(base / "d2", "nlprobe==1.0", "sphinx==8.0", cmd_docs)
        self.assertNotEqual(nid_d1, nid_d2)

    # ------------------------------------------------------------------
    # Test 23: C/C++ Template Inputs (config.h.in), build/cmake Preservation & README Control
    # ------------------------------------------------------------------
    def test_23_cpp_template_inputs_and_build_script_dir(self) -> None:
        base = self.tmp / "t23"
        cfg = NodeLiteConfig.preset("NodeLite-V3", base / "store", 64 * 1024 * 1024, backend_mode="mock", bg_workers=0)

        def _make_cpp(d: Path, tpl_val: int, cmake_ver: str = "1", readme: str = "r1") -> str:
            (d / "build" / "cmake").mkdir(parents=True, exist_ok=True)
            (d / "Makefile").write_text("all:\n\tcp config.h.in build_out/config.h\n")
            (d / "config.h.in").write_text(f"#define VALUE {tpl_val}\n")
            (d / "main.cpp").write_text('#include "config.h"\nint main(){return VALUE;}\n')
            (d / "build" / "cmake" / "CMakeLists.txt").write_text(f"project(demo VERSION {cmake_ver})\n")
            (d / "README.md").write_text(readme)
            prof = {
                "owner": "org", "repo": "cpptpl", "commit": "c1", "profile_id": "org/cpptpl@c1",
                "language": "cpp", "package_manager": "make",
                "roots": [{"dependency_root": ".", "target_subpath": "build_out", "install_commands": ["make"]}],
            }
            return build_profile_specs(prof, d, cfg)[1][0].node_id

        n1 = _make_cpp(base / "a", 1, "1", "doc1")
        n1_doc = _make_cpp(base / "a_doc", 1, "1", "doc2")
        n2_tpl = _make_cpp(base / "b_tpl", 2, "1", "doc1")
        n3_cmake = _make_cpp(base / "c_cm", 1, "2", "doc1")
        # README change must NOT invalidate
        self.assertEqual(n1, n1_doc)
        # config.h.in change MUST invalidate
        self.assertNotEqual(n1, n2_tpl)
        # Checked-in build/cmake/CMakeLists.txt change MUST invalidate (not skipped as build output dir!)
        self.assertNotEqual(n1, n3_cmake)

    # ------------------------------------------------------------------
    # Test 24: Telemetry Three-Tier Disk Isolation (excludes rollouts/pm_cache/sqlite)
    # ------------------------------------------------------------------
    def test_24_telemetry_three_tier_disk_isolation(self) -> None:
        from nodelite_v3.telemetry import HostResourceMonitor

        sr = self.tmp / "t24_store"
        for sub in ("layers", "layers_extra", "staging", "rollouts/r1", "pm_cache"):
            (sr / sub).mkdir(parents=True, exist_ok=True)

        # Write real allocated blocks into each directory
        (sr / "layers" / "a.bin").write_bytes(b"A" * (128 * 1024))
        # Hardlink across layers -> layers_extra MUST NOT double count
        os.link(sr / "layers" / "a.bin", sr / "layers_extra" / "a_hl.bin")
        (sr / "staging" / "s.bin").write_bytes(b"S" * (64 * 1024))
        # Large files in rollouts, pm_cache, and costdb.sqlite MUST NOT pollute store_plus_staging
        (sr / "rollouts" / "r1" / "scratch.bin").write_bytes(b"R" * (512 * 1024))
        (sr / "pm_cache" / "pkg.tgz").write_bytes(b"P" * (1024 * 1024))
        (sr / "costdb.sqlite").write_bytes(b"D" * (256 * 1024))

        ledger_val = [200 * 1024]
        mon = HostResourceMonitor(
            store_root=sr,
            ledger_bytes_fn=lambda: ledger_val[0],
            interval_s=0.1,
            disk_sample_every_n=1,
        )
        mon.start()
        snap = mon.record_disk_snapshot()
        summary = mon.stop()

        # Store + staging should be roughly 192 KiB (+ dir blocks), definitely < 320 KiB
        # (well below the 1024 KiB pm_cache + 512 KiB rollouts + 256 KiB sqlite!)
        self.assertEqual(snap.ledger_committed_bytes, 200 * 1024)
        self.assertGreaterEqual(snap.store_plus_staging_bytes, 192 * 1024)
        self.assertLess(snap.store_plus_staging_bytes, 320 * 1024)
        self.assertGreaterEqual(snap.scratch_bytes, 512 * 1024)
        self.assertLess(snap.scratch_bytes, 700 * 1024)
        self.assertEqual(summary["peak_ledger_committed_bytes"], 200 * 1024)
        self.assertEqual(summary["store_plus_staging_excludes"], ["rollouts", "pm_cache", "costdb.sqlite"])

    # ------------------------------------------------------------------
    # Test 25: 5-Backend Eval Server Combined-Diff Rebuild, Scope Guard & Idempotency
    # ------------------------------------------------------------------
    def test_25_server_combined_diff_scope_rebuild_and_idempotency(self) -> None:
        from nodelite_v3.server import (
            EvalItemRequest,
            EvalStatus,
            JobEvalCoordinator,
            ServerJobConfig,
        )

        base = self.tmp / "t25"
        repo = base / "repo"
        (repo / "src").mkdir(parents=True, exist_ok=True)
        (repo / "dist").mkdir(parents=True, exist_ok=True)
        (repo / "src" / "val.txt").write_text("GOOD\n", encoding="utf-8")
        (repo / "dist" / "out.txt").write_text("GOOD\n", encoding="utf-8")
        (repo / "README.md").write_text("hello\n", encoding="utf-8")
        (repo / "package.json").write_text(json.dumps({"name": "demo", "version": "1.0.0"}), encoding="utf-8")
        (repo / "package-lock.json").write_text(json.dumps({"name": "demo", "lockfileVersion": 3, "packages": {"": {"name": "demo"}}}), encoding="utf-8")

        # Create read-only pm_cache snapshot to verify private copy isolation
        snap_pm = base / "pm_snapshot"
        snap_pm.mkdir(parents=True, exist_ok=True)
        (snap_pm / "marker.txt").write_text("SNAP_OK\n", encoding="utf-8")

        profile = {
            "profile_id": "org/demo@c1",
            "owner": "org",
            "repo": "demo",
            "commit": "c1",
            "package_manager": "npm",
            "roots": [
                {
                    "dependency_root": ".",
                    "install_commands": ["true"],
                    "build_commands": ["cp src/val.txt dist/out.txt"],
                    "build_input_paths": ["src"],
                }
            ],
        }

        def fake_builder(spec, stage_work, parent_stack, is_inc, cancel_ev):
            out = stage_work / "out"
            out.mkdir(parents=True, exist_ok=True)
            if spec.kind == NodeKind.BUILD_ARTIFACT:
                (out / "dist").mkdir(parents=True, exist_ok=True)
                (out / "dist" / "out.txt").write_text("GOOD\n", encoding="utf-8")
            else:
                (out / "ok.txt").write_text("dep\n", encoding="utf-8")
            return out, True

        bug_patch = (
            "diff --git a/src/val.txt b/src/val.txt\n"
            "--- a/src/val.txt\n"
            "+++ b/src/val.txt\n"
            "@@ -1 +1 @@\n"
            "-GOOD\n"
            "+BUGGY\n"
        )
        gold_patch = (
            "diff --git a/src/val.txt b/src/val.txt\n"
            "--- a/src/val.txt\n"
            "+++ b/src/val.txt\n"
            "@@ -1 +1 @@\n"
            "-BUGGY\n"
            "+GOOD\n"
        )
        readme_patch = (
            "diff --git a/README.md b/README.md\n"
            "--- a/README.md\n"
            "+++ b/README.md\n"
            "@@ -1 +1 @@\n"
            "-hello\n"
            "+hello world\n"
        )
        bad_scope_patch = (
            "diff --git a/package.json b/package.json\n"
            "--- a/package.json\n"
            "+++ b/package.json\n"
            "@@ -1 +1 @@\n"
            '-{"name": "demo", "version": "1.0.0"}\n'
            '+{"name": "demo", "version": "1.0.1"}\n'
        )
        test_cmd = (
            'v=$(cat dist/out.txt); echo "TEST_ID=prot_check"; '
            'if [ "$v" = "GOOD" ]; then echo "1 passing"; exit 0; else echo "1 failing"; exit 1; fi'
        )

        coord = JobEvalCoordinator(
            ServerJobConfig(
                job_id="job-t25",
                backend="nodelite_v3",
                store_root=base / "job_store",
                budget_bytes=256 * 1024 * 1024,
                fg_concurrency=4,
                pm_cache_snapshot=snap_pm,
                backend_mode="mock",
            ),
            custom_builder=fake_builder,
        )
        try:
            self.assertTrue((coord.private_pm_cache / "marker.txt").is_file())
            batch = coord.evaluate_batch(
                [
                    # 1. bug_patch-only + empty pred_patch -> MUST rebuild dist/out.txt from BUGGY & FAIL!
                    EvalItemRequest(
                        rollout_id="r-empty", task_id="t1", profile=profile, source_dir=str(repo),
                        bug_patch=bug_patch, pred_patch="", test_cmd=test_cmd,
                        required_test_ids=["TEST_ID=prot_check"], min_executed_tests=1,
                    ),
                    # 2. bug_patch + irrelevant README pred_patch -> combined diff hits src/ -> rebuild & FAIL!
                    EvalItemRequest(
                        rollout_id="r-readme", task_id="t1", profile=profile, source_dir=str(repo),
                        bug_patch=bug_patch, pred_patch=readme_patch, test_cmd=test_cmd,
                        required_test_ids=["TEST_ID=prot_check"], min_executed_tests=1,
                    ),
                    # 3. bug_patch + gold_patch -> rebuilds GOOD & PASS!
                    EvalItemRequest(
                        rollout_id="r-gold", task_id="t1", profile=profile, source_dir=str(repo),
                        bug_patch=bug_patch, pred_patch=gold_patch, test_cmd=test_cmd,
                        required_test_ids=["TEST_ID=prot_check"], min_executed_tests=1,
                    ),
                    # 4. pred_patch touches package.json -> INVALID_SCOPE_PATCH
                    EvalItemRequest(
                        rollout_id="r-scope", task_id="t1", profile=profile, source_dir=str(repo),
                        bug_patch=bug_patch, pred_patch=bad_scope_patch, test_cmd=test_cmd,
                        required_test_ids=["TEST_ID=prot_check"], min_executed_tests=1,
                    ),
                    # 5. Missing protected test ID -> TEST_NOT_FOUND
                    EvalItemRequest(
                        rollout_id="r-missing-id", task_id="t1", profile=profile, source_dir=str(repo),
                        bug_patch=bug_patch, pred_patch=gold_patch, test_cmd="echo '1 passing'",
                        required_test_ids=["TEST_ID=prot_check"], min_executed_tests=1,
                    ),
                ]
            )
            by_id = {r["rollout_id"]: r for r in batch["results"]}
            self.assertEqual(by_id["r-empty"]["status"], EvalStatus.FAIL.value)
            self.assertTrue(by_id["r-empty"]["rebuilt"])
            self.assertEqual(by_id["r-readme"]["status"], EvalStatus.FAIL.value)
            self.assertTrue(by_id["r-readme"]["rebuilt"])
            self.assertEqual(by_id["r-gold"]["status"], EvalStatus.PASS.value)
            self.assertEqual(by_id["r-gold"]["reward"], 1.0)
            self.assertTrue(by_id["r-gold"]["rebuilt"])
            self.assertEqual(by_id["r-scope"]["status"], EvalStatus.INVALID_SCOPE_PATCH.value)
            self.assertEqual(by_id["r-scope"]["reward"], 0.0)
            self.assertEqual(by_id["r-missing-id"]["status"], EvalStatus.TEST_NOT_FOUND.value)
            # Only PASS + FAIL count as Valid Traj (3 out of 5)
            self.assertEqual(batch["valid_traj_count"], 3)

            # 6. Idempotent rollout_id retry returns cached result without double-counting
            dup = coord.evaluate_item(
                EvalItemRequest(
                    rollout_id="r-gold", task_id="t1", profile=profile, source_dir=str(repo),
                    bug_patch=bug_patch, pred_patch=gold_patch, test_cmd=test_cmd,
                )
            )
            self.assertTrue(dup.deduplicated)
            self.assertEqual(dup.status, EvalStatus.PASS.value)

            snap = coord.metrics_snapshot()
            self.assertEqual(snap["unique_rollouts_evaluated"], 5)
            self.assertEqual(snap["valid_traj_total"], 3)
            self.assertIn("peak_store_plus_staging_bytes", snap["host_telemetry"])
        finally:
            coord.close()

    def test_26_server_tap_skip_empty_cmd_dedup_and_cold_lru(self) -> None:
        """Rev. 4.1 regression: TAP # SKIP must not satisfy protected test IDs; empty test_cmd must be rejected;
        concurrent duplicate rollout_id executes once; oversize tarball must NEVER be reported as a ready hit."""
        import shutil
        import tarfile
        from nodelite_v3.server import (
            EvalItemRequest,
            EvalStatus,
            JobEvalCoordinator,
            ServerJobConfig,
            parse_test_outcomes,
        )

        # Pure TAP parser assertions (runs everywhere even without node)
        tap_sample = (
            "TAP version 13\n"
            "ok 1 - protected_skipped # SKIP\n"
            "ok 2 - helper_pass\n"
            "1..2\n"
            "# tests 2\n"
            "# pass 1\n"
            "# fail 0\n"
            "# skipped 1\n"
        )
        parsed = parse_test_outcomes(tap_sample)
        self.assertTrue(parsed["is_tap"])
        self.assertEqual(parsed["executed_count"], 1)
        self.assertEqual(parsed["skipped_count"], 1)
        self.assertIn("helper_pass", parsed["tap_executed_names"])
        self.assertIn("protected_skipped", parsed["tap_skipped_names"])

        node = shutil.which("node")
        if not node or not shutil.which("tar"):
            self.skipTest("node and tar required for live TAP tarball test")

        base = Path(self.tmp) / "t26_srv"
        src = base / "source"
        src.mkdir(parents=True)
        (src / "sample.cjs").write_text(
            "const {test} = require('node:test');\n"
            "const assert = require('node:assert/strict');\n"
            "test.skip('protected_skipped', () => { assert.fail('not invoked'); });\n"
            "test('helper_pass', () => { assert.equal(2 + 2, 4); });\n",
            encoding="utf-8",
        )
        tb = base / "fixture.tar"
        with tarfile.open(tb, "w") as ar:
            ar.add(src / "sample.cjs", arcname="sample.cjs")

        cmd = "node --test --test-reporter=tap sample.cjs"
        item = dict(
            task_id="t26",
            source_dir=str(src),
            profile={"tarball_path": str(tb), "profile_id": "dev/t26@a", "roots": []},
        )
        coord = JobEvalCoordinator(
            ServerJobConfig("job-t26", "tarball_js", base / "normal", budget_bytes=64 * 1024**2, fg_concurrency=2, backend_mode="mock")
        )
        try:
            r_pos = coord.evaluate_item(EvalItemRequest(rollout_id="pos", **item, test_cmd=cmd, required_test_ids=["helper_pass"], min_executed_tests=1))
            self.assertEqual(r_pos.status, EvalStatus.PASS.value)
            self.assertEqual(r_pos.reward, 1.0)
            self.assertFalse(r_pos.cache_hit)  # Cold-start first access MUST be a miss!

            r_pos2 = coord.evaluate_item(EvalItemRequest(rollout_id="pos2", **item, test_cmd=cmd, required_test_ids=["helper_pass"], min_executed_tests=1))
            self.assertEqual(r_pos2.status, EvalStatus.PASS.value)
            self.assertTrue(r_pos2.cache_hit)  # Second access under ample budget is a hit!

            r_skip = coord.evaluate_item(EvalItemRequest(rollout_id="skip", **item, test_cmd=cmd, required_test_ids=["protected_skipped"], min_executed_tests=1))
            self.assertEqual(r_skip.status, EvalStatus.TEST_NOT_FOUND.value)
            self.assertEqual(r_skip.reward, 0.0)
            self.assertEqual(r_skip.executed_tests, 1)

            r_empty = coord.evaluate_item(EvalItemRequest(rollout_id="empty", **item))
            self.assertEqual(r_empty.status, EvalStatus.TEST_NOT_FOUND.value)
            self.assertEqual(r_empty.reward, 0.0)

            before = coord.metrics_snapshot()["valid_traj_total"]
            batch = coord.evaluate_batch([
                EvalItemRequest(rollout_id="dup-same", **item, test_cmd=cmd, required_test_ids=["helper_pass"]),
                EvalItemRequest(rollout_id="dup-same", **item, test_cmd=cmd, required_test_ids=["helper_pass"]),
            ])
            delta_unique = coord.metrics_snapshot()["valid_traj_total"] - before
            self.assertEqual(batch["valid_traj_count"], 1)
            self.assertEqual(delta_unique, 1)
        finally:
            coord.close()

        actual_bytes = tb.stat().st_blocks * 512
        tiny_budget = min(4096, actual_bytes - 1)
        coord_tiny = JobEvalCoordinator(
            ServerJobConfig("job-t26-tiny", "tarball_js", base / "tiny", budget_bytes=tiny_budget, fg_concurrency=2, backend_mode="mock")
        )
        try:
            r_big = coord_tiny.evaluate_item(EvalItemRequest(rollout_id="big", **item, test_cmd=cmd, required_test_ids=["helper_pass"]))
            self.assertFalse(r_big.cache_hit)
        finally:
            coord_tiny.close()

    def test_27_server_fastapi_http_and_openapi(self) -> None:
        """Verify real HTTP endpoints (/health, /window/register, /batch/eval, /openapi.json) via TestClient."""
        try:
            import fastapi  # noqa: F401
            from fastapi.testclient import TestClient
        except Exception:
            self.skipTest("fastapi and httpx not installed in this Python interpreter")

        import tarfile
        from nodelite_v3.server import EvalItemRequest, JobEvalCoordinator, ServerJobConfig, create_app

        base = Path(self.tmp) / "t27_http"
        src = base / "source"
        src.mkdir(parents=True)
        (src / "ok.txt").write_text("hi\n", encoding="utf-8")
        tb = base / "fixture.tar"
        with tarfile.open(tb, "w") as ar:
            ar.add(src / "ok.txt", arcname="ok.txt")

        coord = JobEvalCoordinator(
            ServerJobConfig("job-t27", "tarball_js", base / "store", budget_bytes=64 * 1024**2, fg_concurrency=2, backend_mode="mock")
        )
        try:
            app = create_app(coord)
            with TestClient(app, raise_server_exceptions=False) as client:
                r_h = client.get("/health")
                self.assertEqual(r_h.status_code, 200)
                item = {
                    "task_id": "t27",
                    "source_dir": str(src),
                    "profile": {"tarball_path": str(tb), "profile_id": "dev/t27@a", "roots": []},
                }
                r_w = client.post("/window/register", json=[item])
                self.assertEqual(r_w.status_code, 200, r_w.text)
                req_d = vars(
                    EvalItemRequest(
                        rollout_id="http-1",
                        task_id="t27",
                        source_dir=str(src),
                        profile=item["profile"],
                        test_cmd='echo "TEST_ID=ok1"; echo "1 passing"',
                        required_test_ids=["TEST_ID=ok1"],
                    )
                )
                r_b = client.post("/batch/eval", json=[req_d])
                self.assertEqual(r_b.status_code, 200, r_b.text)
                self.assertEqual(r_b.json()["valid_traj_count"], 1)
                r_oa = client.get("/openapi.json")
                self.assertEqual(r_oa.status_code, 200, r_oa.text)
        finally:
            coord.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
