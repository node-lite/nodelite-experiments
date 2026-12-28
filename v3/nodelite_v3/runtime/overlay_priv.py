"""Privileged Linux OverlayFS + unshare CoW Sandbox Backend (default on root CPU hosts)."""

from __future__ import annotations

import os
import shutil
import subprocess
import time
import uuid
from pathlib import Path

from ..config import NodeLiteConfig
from ..models import ExecResult, NodeKind, ProfilePlan
from ..resource_graph import ResourceGraph
from .base import SandboxBackend, SandboxHandle


def build_sandbox_env(
    plan: ProfilePlan,
    cfg: NodeLiteConfig,
    home_dir: Path,
    workspace_dir: Path | None = None,
    effective_ws: Path | None = None,
) -> dict[str, str]:
    env = dict(os.environ)
    for k in ("YARN_NPM_REGISTRY_SERVER", "NPM_CONFIG_REGISTRY", "npm_config_registry", "NODE_PATH", "PYTHONPATH", "VIRTUAL_ENV"):
        env.pop(k, None)

    tc = cfg.toolchain_root
    node_map = {
        "18": tc / "node/node-v18.20.8-linux-x64/bin",
        "20": tc / "node/node-v20.19.5-linux-x64/bin",
        "22": tc / "node/node-v22.14.0-linux-x64/bin",
    }
    pm_map = {
        "yarn-classic": tc / "pm/yarn-classic/node_modules/.bin",
        "yarn-berry-3": tc / "pm/yarn-berry-3/node_modules/.bin",
        "yarn-berry-4": tc / "pm/yarn-berry-4/node_modules/.bin",
        "pnpm-9": tc / "pm/pnpm-9/node_modules/.bin",
        "npm-10": tc / "pm/npm-10/node_modules/.bin",
        "bun": tc / "pm/bun/bin",
    }
    major = str(plan.node_version).lstrip("v").split(".")[0]
    path_parts: list[str] = []

    eff_ws = effective_ws or workspace_dir
    if plan.language == "python" and eff_ws is not None:
        path_parts.append(str(eff_ws / ".venv/bin"))

    pm = plan.package_manager
    pmv = plan.package_manager_version
    if pm == "yarn" or "yarn" in pm:
        if pmv.startswith("4") and pm_map["yarn-berry-4"].is_dir():
            path_parts.append(str(pm_map["yarn-berry-4"]))
        elif (pmv.startswith("3") or pmv.startswith("2")) and pm_map["yarn-berry-3"].is_dir():
            path_parts.append(str(pm_map["yarn-berry-3"]))
        elif pm_map["yarn-classic"].is_dir():
            path_parts.append(str(pm_map["yarn-classic"]))
    elif pm == "pnpm" and pm_map["pnpm-9"].is_dir():
        path_parts.append(str(pm_map["pnpm-9"]))
    elif pm == "bun" and pm_map["bun"].is_dir():
        path_parts.append(str(pm_map["bun"]))
    nb = node_map.get(major, node_map["18"])
    if nb.is_dir():
        path_parts.append(str(nb))
    path_parts.append("/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin")

    home_dir.mkdir(parents=True, exist_ok=True)
    (home_dir / "tmp").mkdir(parents=True, exist_ok=True)
    (home_dir / "xdg-cache").mkdir(parents=True, exist_ok=True)
    pm_cache = home_dir / "pm-cache"
    pm_cache.mkdir(parents=True, exist_ok=True)

    env.update(
        {
            "PATH": ":".join(path_parts),
            "HOME": str(home_dir),
            "XDG_CACHE_HOME": str(home_dir / "xdg-cache"),
            "XDG_DATA_HOME": str(home_dir / "xdg-data"),
            "TMPDIR": str(home_dir / "tmp"),
            "npm_config_cache": str(pm_cache / "npm"),
            "npm_config_userconfig": "/dev/null",
            "YARN_CACHE_FOLDER": str(pm_cache / "yarn"),
            "YARN_ENABLE_GLOBAL_CACHE": "false",
            "PNPM_HOME": str(pm_cache / "pnpm"),
            "pnpm_config_store_dir": str(pm_cache / "pnpm-store"),
            "BUN_INSTALL_CACHE_DIR": str(pm_cache / "bun"),
            "UV_PYTHON_INSTALL_DIR": str(tc / "python"),
            # Mandatory determinism invariants (Rev. 3.1 Section 1.3 #5)
            "TZ": "UTC",
            "LC_ALL": "C.UTF-8",
            "CI": "1",
            "NO_COLOR": "1",
            "TERM": "dumb",
        }
    )

    if plan.language == "python" and eff_ws is not None:
        env["VIRTUAL_ENV"] = str(eff_ws / ".venv")
        py_paths: list[str] = []
        if workspace_dir is not None and (workspace_dir / "src").is_dir():
            py_paths.append(str(eff_ws / "src"))
        py_paths.append(str(eff_ws))
        env["PYTHONPATH"] = ":".join(py_paths)
        env["PYTHONDONTWRITEBYTECODE"] = "1"

    if plan.language in ("c", "cpp", "python") and cfg.use_ccache and shutil.which("ccache") is not None:
        ccache_dir = (cfg.pm_cache_root or pm_cache) / "ccache"
        ccache_dir.mkdir(parents=True, exist_ok=True)
        env["CC"] = "ccache gcc"
        env["CXX"] = "ccache g++"
        env["CCACHE_DIR"] = str(ccache_dir)
        env["CCACHE_MAXSIZE"] = cfg.ccache_max_size
        env["CCACHE_BASEDIR"] = "/testbed"
        env["CCACHE_NOHASHDIR"] = "1"

    return env


def _copy_reflink(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    res = subprocess.run(["cp", "-a", "--reflink=auto", str(src), str(dst)], capture_output=True)
    if res.returncode != 0:
        shutil.copytree(src, dst, symlinks=True, dirs_exist_ok=True)


def _ensure_git_and_exclude(ws: Path) -> None:
    if not (ws / ".git").exists():
        subprocess.run(["git", "init", "-q"], cwd=str(ws), capture_output=True, check=False)
    excl = ws / ".git/info/exclude"
    excl.parent.mkdir(parents=True, exist_ok=True)
    cur = excl.read_text(errors="ignore") if excl.exists() else ""
    lines_to_add = [pat for pat in ("node_modules/", "**/node_modules/", ".venv/", "build/") if pat not in cur]
    if lines_to_add:
        with excl.open("a", encoding="utf-8") as f:
            if cur and not cur.endswith("\n"):
                f.write("\n")
            for pat in lines_to_add:
                f.write(pat + "\n")


def _apply_patch(ws: Path, patch_text: str) -> None:
    if not patch_text or not patch_text.strip():
        return
    pfile = ws / ".nodelite_v3.patch"
    pfile.write_text(patch_text, encoding="utf-8")
    try:
        proc = subprocess.run(
            ["git", "apply", "--whitespace=nowarn", str(pfile)],
            cwd=str(ws),
            capture_output=True,
            text=True,
            timeout=60,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"git apply failed: rc={proc.returncode} stderr={proc.stderr[:500]}")
    finally:
        pfile.unlink(missing_ok=True)


class PrivilegedOverlayBackend(SandboxBackend):
    """Kernel OverlayFS (multi-layer lowerdir <= 2 + private upperdir) + PID/mount-proc unshare."""

    def __init__(self, cfg: NodeLiteConfig, rg: ResourceGraph) -> None:
        super().__init__(cfg, rg)
        self.rollouts_root = cfg.store_root / "rollouts"
        self.rollouts_root.mkdir(parents=True, exist_ok=True)
        self.extra_layers_dir = cfg.store_root / "layers_extra"

    def start(self, plan: ProfilePlan, bug_patch: str = "", sandbox_id: str = "") -> SandboxHandle:
        t0 = time.perf_counter()
        sid = sandbox_id or f"sb-{uuid.uuid4().hex[:12]}"
        rdir = self.rollouts_root / sid
        ws = rdir / "ws"
        home = rdir / "home"
        ov_state = rdir / "ov"
        rdir.mkdir(parents=True, exist_ok=True)
        home.mkdir(parents=True, exist_ok=True)
        mounts: list[Path] = []

        try:
            if plan.whole_tree:
                # Single whole-tree OverlayFS mount directly onto ws (B7)
                assert len(plan.ordered_node_ids) == 1
                stack = self.rg.get_mount_stack(plan.ordered_node_ids[0])
                ws.mkdir(parents=True, exist_ok=True)
                upper = ov_state / "whole/upper"
                work = ov_state / "whole/work"
                upper.mkdir(parents=True, exist_ok=True)
                work.mkdir(parents=True, exist_ok=True)
                lowers = ":".join(str(p) for p in stack)
                subprocess.run(
                    [
                        "mount",
                        "-t",
                        "overlay",
                        "overlay",
                        "-o",
                        f"lowerdir={lowers},upperdir={upper},workdir={work}",
                        str(ws),
                    ],
                    check=True,
                    capture_output=True,
                )
                mounts.append(ws)
            else:
                # 1. Reflink-copy clean source checkout (fast, zero node_modules)
                _copy_reflink(plan.source_path, ws)

                # 2. Restore install-time extra files & BUILD_ARTIFACT layers (private CoW copies)
                for idx, nid in enumerate(plan.ordered_node_ids):
                    spec = self.rg.get_spec(nid)
                    if spec.kind == NodeKind.DEP_ROOT:
                        stack = self.rg.get_mount_stack(nid)
                        root_dir = ws if spec.dep_root == "." else (ws / spec.dep_root)
                        sub = spec.target_subpath or "node_modules"
                        nm_target = root_dir if sub == "." else (root_dir / sub)
                        nm_target.mkdir(parents=True, exist_ok=True)
                        slug = f"dep_{idx}_{spec.dep_root.replace('/', '__').replace('.', 'root')}"
                        upper = ov_state / slug / "upper"
                        work = ov_state / slug / "work"
                        upper.mkdir(parents=True, exist_ok=True)
                        work.mkdir(parents=True, exist_ok=True)
                        lowers = ":".join(str(p) for p in stack)
                        subprocess.run(
                            [
                                "mount",
                                "-t",
                                "overlay",
                                "overlay",
                                "-o",
                                f"lowerdir={lowers},upperdir={upper},workdir={work}",
                                str(nm_target),
                            ],
                            check=True,
                            capture_output=True,
                        )
                        mounts.append(nm_target)

                        # Restore optional extra side-files (e.g. Yarn Berry .pnp.cjs / workspace sub-nm)
                        extra_dir = self.extra_layers_dir / nid
                        if extra_dir.is_dir():
                            self._restore_overlay_files(extra_dir, ws)
                    elif spec.kind == NodeKind.BUILD_ARTIFACT:
                        node = self.rg.get_node(nid)
                        if node is not None and node.disk_path is not None and node.disk_path.is_dir():
                            self._restore_overlay_files(node.disk_path, ws)

            _ensure_git_and_exclude(ws)
            if bug_patch:
                _apply_patch(ws, bug_patch)

            attach_ms = (time.perf_counter() - t0) * 1000.0
            return SandboxHandle(
                sandbox_id=sid,
                plan=plan,
                workspace_dir=ws,
                rollout_dir=rdir,
                home_dir=home,
                mounts=mounts,
                attach_ms=attach_ms,
            )
        except Exception:
            for m in reversed(mounts):
                subprocess.run(["umount", str(m)], capture_output=True)
                subprocess.run(["umount", "-l", str(m)], capture_output=True)
            shutil.rmtree(rdir, ignore_errors=True)
            raise

    def _restore_overlay_files(self, src_root: Path, ws: Path) -> None:
        # Single fast reflink batch copy instead of spawning a subprocess per file!
        res = subprocess.run(
            ["cp", "-a", "--reflink=auto", f"{src_root}/.", str(ws)],
            capture_output=True,
        )
        if res.returncode == 0:
            return
        for root_str, dirs, files in os.walk(src_root):
            root = Path(root_str)
            rel_dir = root.relative_to(src_root)
            dst_dir = ws / rel_dir
            dst_dir.mkdir(parents=True, exist_ok=True)
            for fn in files:
                src_f = root / fn
                dst_f = dst_dir / fn
                if dst_f.exists() or dst_f.is_symlink():
                    dst_f.unlink(missing_ok=True)
                if src_f.is_symlink():
                    os.symlink(os.readlink(src_f), dst_f)
                else:
                    shutil.copy2(src_f, dst_f)

    def exec(self, handle: SandboxHandle, cmd: str, timeout: int = 120) -> ExecResult:
        t0 = time.perf_counter()
        use_unshare = os.geteuid() == 0 and shutil.which("unshare") is not None
        use_testbed = use_unshare and handle.plan.language in ("python", "c", "cpp")
        eff_ws = Path("/testbed") if use_testbed else handle.workspace_dir
        env = build_sandbox_env(
            handle.plan,
            self.cfg,
            handle.home_dir,
            workspace_dir=handle.workspace_dir,
            effective_ws=eff_ws,
        )
        if use_testbed:
            Path("/testbed").mkdir(parents=True, exist_ok=True)
            argv = [
                "unshare",
                "--mount",
                "--pid",
                "--fork",
                "--mount-proc",
                "sh",
                "-c",
                'mount --make-rprivate / && mount --rbind "$1" /testbed && cd /testbed && exec sh -c "$2"',
                "_",
                str(handle.workspace_dir),
                cmd,
            ]
            run_cwd = None
        elif use_unshare:
            argv = ["unshare", "--pid", "--fork", "--mount-proc", "sh", "-c", cmd]
            run_cwd = str(handle.workspace_dir)
        else:
            argv = ["sh", "-c", cmd]
            run_cwd = str(handle.workspace_dir)
        try:
            proc = subprocess.run(
                argv,
                cwd=run_cwd,
                env=env,
                capture_output=True,
                text=True,
                timeout=timeout,
            )
            return ExecResult(
                rc=proc.returncode,
                stdout=proc.stdout,
                stderr=proc.stderr,
                wall_ms=(time.perf_counter() - t0) * 1000.0,
                timed_out=False,
            )
        except subprocess.TimeoutExpired as exc:
            out = exc.stdout.decode("utf-8", errors="replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
            err = exc.stderr.decode("utf-8", errors="replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
            return ExecResult(
                rc=124,
                stdout=out,
                stderr=err,
                wall_ms=(time.perf_counter() - t0) * 1000.0,
                timed_out=True,
            )

    def cleanup(self, handle: SandboxHandle) -> float:
        t0 = time.perf_counter()
        for m in reversed(handle.mounts):
            res = subprocess.run(["umount", str(m)], capture_output=True)
            if res.returncode != 0:
                subprocess.run(["umount", "-l", str(m)], capture_output=True)
        handle.mounts.clear()
        shutil.rmtree(handle.rollout_dir, ignore_errors=True)
        handle.cleanup_ms = (time.perf_counter() - t0) * 1000.0
        return handle.cleanup_ms
