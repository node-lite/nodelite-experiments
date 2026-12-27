"""Full normalized input closure fingerprinting for NodeLite V3 (Rev. 3.1).

Captures:
  - runtime_key: (lang, exact_ver, os, arch, libc, abi, pm_name, pm_ver)
  - lockfile_sha256 & parsed lockfile package set (pkg@ver)
  - manifest_sha256 (deps, devDeps, optionalDeps, peerDeps, overrides, resolutions, engines, workspaces)
  - pm_configs_sha256 (.npmrc, .yarnrc, .yarnrc.yml, .pnpmfile.cjs, pnpm-workspace.yaml, .nvmrc, .node-version)
  - lifecycle_scripts_sha256 (preinstall/install/postinstall/prepare/prepack + local referenced script files)
  - local_deps_sha256 (workspaces & file:/link:/workspace:/portal: local manifests)
  - supports_incremental guard (False by default for npm ci unless npm_incremental_compat=True)
"""

from __future__ import annotations

import hashlib
import json
import platform
import re
from pathlib import Path
from typing import Any

from .config import NodeLiteConfig
from .models import NodeKind, ProfilePlan, ResourceSpec

LOCKFILE_CANDIDATES = (
    "pnpm-lock.yaml",
    "yarn.lock",
    "package-lock.json",
    "npm-shrinkwrap.json",
    "bun.lock",
    "bun.lockb",
)

PM_CONFIG_FILES = (
    ".npmrc",
    ".yarnrc",
    ".yarnrc.yml",
    ".pnpmfile.cjs",
    "pnpm-workspace.yaml",
    ".nvmrc",
    ".node-version",
    "pyproject.toml",
)

LIFECYCLE_KEYS = ("preinstall", "install", "postinstall", "prepare", "prepack")


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    if not path.is_file():
        return ""
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            chunk = f.read(1 << 16)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def host_runtime_key(
    lang: str,
    runtime_exact_ver: str,
    pm_name: str,
    pm_ver: str,
) -> str:
    sys_name = platform.system().lower()
    machine = platform.machine().lower()
    libc_name, libc_ver = platform.libc_ver()
    libc = f"{libc_name or 'unknown'}-{libc_ver or '0'}"
    abi = f"{sys_name}-{machine}-{libc}"
    return f"{lang}:{runtime_exact_ver}:{abi}:{pm_name}:{pm_ver or 'default'}"


def parse_lockfile_packages(lock_name: str, raw: bytes) -> frozenset[str]:
    """Parse package@version set from package-lock.json, yarn.lock, or pnpm-lock.yaml."""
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
                def _walk(d: dict[str, Any]) -> None:
                    for name, v in d.items():
                        if isinstance(v, dict):
                            ver = v.get("version", "")
                            if ver:
                                pkgs.add(f"{name}@{ver}")
                            if isinstance(v.get("dependencies"), dict):
                                _walk(v["dependencies"])
                _walk(data["dependencies"])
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


def _hash_pm_configs(source_dir: Path, root_dir: Path) -> str:
    hashes: dict[str, str] = {}
    for base_label, d in (("repo", source_dir), ("root", root_dir)):
        if base_label == "root" and root_dir.resolve() == source_dir.resolve():
            continue
        for fname in PM_CONFIG_FILES:
            fp = d / fname
            if fp.is_file():
                hashes[f"{base_label}/{fname}"] = sha256_file(fp)
    return sha256_bytes(json.dumps(hashes, sort_keys=True).encode("utf-8"))


def _parse_manifest_closure(source_dir: Path, root_dir: Path) -> dict[str, Any]:
    pj = root_dir / "package.json"
    if not pj.is_file():
        return {
            "manifest_hash": "",
            "lifecycle_hash": sha256_bytes(b"{}"),
            "local_deps_hash": sha256_bytes(b"{}"),
            "dep_specs": frozenset(),
            "has_build_script": False,
        }
    try:
        data = json.loads(pj.read_text(encoding="utf-8", errors="replace"))
    except Exception:
        return {
            "manifest_hash": sha256_file(pj),
            "lifecycle_hash": sha256_bytes(b"unparseable"),
            "local_deps_hash": sha256_bytes(b"unparseable"),
            "dep_specs": frozenset(),
            "has_build_script": False,
        }

    scripts = data.get("scripts") if isinstance(data.get("scripts"), dict) else {}
    lifecycle = {k: scripts[k] for k in LIFECYCLE_KEYS if k in scripts}

    # Include referenced local script files AND any direct inputs mentioned inside lifecycle scripts
    lifecycle_blobs: dict[str, str] = {}
    for _, cmd in sorted(lifecycle.items()):
        for tok in re.findall(r"[\w./-]+\.(?:js|cjs|mjs|ts|sh|py|json)", str(cmd)):
            for base in (root_dir, source_dir):
                cand = (base / tok.lstrip("./")).resolve()
                try:
                    cand.relative_to(source_dir.resolve())
                except ValueError:
                    continue
                if cand.is_file():
                    rel = str(cand.relative_to(source_dir.resolve()))
                    lifecycle_blobs[rel] = sha256_file(cand)
                    break

    dep_fields: dict[str, Any] = {}
    dep_specs: set[str] = set()
    local_deps: dict[str, str] = {}
    local_manifests: dict[str, str] = {}

    for sec in ("dependencies", "devDependencies", "optionalDependencies", "peerDependencies", "overrides", "resolutions"):
        d = data.get(sec)
        if isinstance(d, dict):
            dep_fields[sec] = d
            for name, spec in d.items():
                s = str(spec)
                dep_specs.add(f"{name}@{s}")
                if s.startswith(("file:", "link:", "workspace:", "portal:")):
                    local_deps[f"{sec}:{name}"] = s
                    if s.startswith(("file:", "link:")):
                        rel_target = s.split(":", 1)[1]
                        target_dir = (root_dir / rel_target).resolve()
                        target_pj = target_dir / "package.json"
                        if target_pj.is_file():
                            local_manifests[f"{sec}:{name}"] = sha256_file(target_pj)

    workspaces = data.get("workspaces")
    ws_globs: list[str] = []
    if isinstance(workspaces, list):
        ws_globs = [str(x) for x in workspaces]
    elif isinstance(workspaces, dict) and isinstance(workspaces.get("packages"), list):
        ws_globs = [str(x) for x in workspaces["packages"]]

    for pattern in ws_globs:
        if pattern.startswith("!"):
            continue
        for match in sorted(root_dir.glob(pattern)):
            sub_pj = match / "package.json"
            if sub_pj.is_file():
                rel = str(sub_pj.relative_to(root_dir))
                local_manifests[f"ws:{rel}"] = sha256_file(sub_pj)

    manifest_norm = json.dumps(
        {
            "deps": dep_fields,
            "engines": data.get("engines"),
            "packageManager": data.get("packageManager"),
            "workspaces": workspaces,
        },
        sort_keys=True,
    ).encode("utf-8")

    lifecycle_norm = json.dumps(
        {"scripts": lifecycle, "blobs": lifecycle_blobs},
        sort_keys=True,
    ).encode("utf-8")

    local_norm = json.dumps(
        {"workspaces": workspaces, "local_deps": local_deps, "local_manifests": local_manifests},
        sort_keys=True,
    ).encode("utf-8")

    return {
        "manifest_hash": sha256_bytes(manifest_norm),
        "lifecycle_hash": sha256_bytes(lifecycle_norm),
        "local_deps_hash": sha256_bytes(local_norm),
        "dep_specs": frozenset(dep_specs),
        "has_build_script": any(k in scripts for k in ("build", "generate", "compile", "tsc")),
    }


def _hash_tree_inputs(root_dir: Path, exclude_dirs: tuple[str, ...] = ("node_modules", ".git", ".nuxt", "dist", "build")) -> str:
    """Hash all source files under root_dir (excluding node_modules/.git) for BUILD_ARTIFACT keying."""
    h = hashlib.sha256()
    if not root_dir.is_dir():
        return ""
    ex = set(exclude_dirs)
    entries: list[Path] = []
    for p in root_dir.rglob("*"):
        if any(part in ex for part in p.relative_to(root_dir).parts):
            continue
        if p.is_file() and not p.is_symlink():
            entries.append(p)
    entries.sort()
    for p in entries:
        rel = str(p.relative_to(root_dir))
        h.update(rel.encode("utf-8"))
        h.update(b"\x00")
        h.update(sha256_file(p).encode("ascii"))
        h.update(b"\n")
    return h.hexdigest()


def _split_install_and_build_cmds(cmds: list[str]) -> tuple[list[str], list[str]]:
    """Separate dependency install commands from post-install build/generate commands.

    Example: 'cd client && npm ci && npm run generate' ->
      install_part: ['npm ci']
      build_part:   ['npm run generate']
    """
    install_cmds: list[str] = []
    build_cmds: list[str] = []
    for raw in cmds:
        parts = [p.strip() for p in raw.split("&&") if p.strip()]
        for p in parts:
            if p.startswith("cd "):
                continue
            low = p.lower()
            if any(tok in low for tok in ("npm run ", "yarn run ", "yarn build", "pnpm build", "pnpm run ", "nuxt generate", "tsc")):
                build_cmds.append(p)
            else:
                install_cmds.append(p)
    return install_cmds, build_cmds


def _cmd_supports_incremental(install_cmds: list[str], pm_name: str, cfg: NodeLiteConfig) -> bool:
    """Strictly determine whether an install command supports safe incremental execution.

    npm ci explicitly deletes node_modules before installing, so supports_incremental
    is False by default unless cfg.npm_incremental_compat is explicitly enabled.
    """
    joined = " && ".join(install_cmds).lower()
    if "npm ci" in joined:
        return bool(cfg.npm_incremental_compat)
    if pm_name in ("pnpm", "yarn") or "yarn install" in joined or "pnpm install" in joined or "npm install" in joined:
        return True
    if "uv sync" in joined or "pip install" in joined:
        return True
    return False


def build_profile_specs(
    profile: dict[str, Any],
    source_dir: Path,
    cfg: NodeLiteConfig,
    extra_locks: dict[str, Path] | None = None,
) -> tuple[ProfilePlan, list[ResourceSpec]]:
    """Resolve a profile manifest + source checkout into a ProfilePlan and ResourceSpecs.

    Respects:
      - cfg.use_whole_tree_view (True -> B7 single whole-tree node keyed by commit)
      - cfg.enable_rg_exact (False -> commit-salted node IDs; True -> content-addressed cross-commit reuse)
    """
    source_dir = Path(source_dir)
    extra_locks = extra_locks or {}

    owner = profile.get("owner", "")
    repo = profile.get("repo", "")
    repo_family = f"{owner}/{repo}" if owner and repo else profile.get("repo_family", profile["profile_id"])
    commit = str(profile.get("commit", "unknown"))
    lang = str(profile.get("language", "javascript"))
    node_ver = str(profile.get("node_version", "18"))
    pm_name = str(profile.get("package_manager", "npm"))
    pm_ver = str(profile.get("package_manager_version") or "")
    rt_key = host_runtime_key(lang, node_ver, pm_name, pm_ver)

    roots = profile.get("roots") or [
        {
            "dependency_root": ".",
            "package_manager": pm_name,
            "package_manager_version": pm_ver,
            "install_commands": profile.get("install_commands", ["npm install"]),
            "lockfiles": [],
        }
    ]

    specs: list[ResourceSpec] = []

    if cfg.use_whole_tree_view:
        # B7 Whole-Tree mode: single node covering the entire commit + all roots + build steps
        all_cmds: list[str] = []
        all_pkgs: set[str] = set()
        parts = [repo_family, commit, rt_key]
        pm_cfg_h = _hash_pm_configs(source_dir, source_dir)
        lc_hashes: list[str] = []
        loc_hashes: list[str] = []
        has_build = False
        for r in roots:
            dr = r.get("dependency_root", ".")
            rd = source_dir if dr == "." else source_dir / dr
            mc = _parse_manifest_closure(source_dir, rd)
            lc_hashes.append(mc["lifecycle_hash"])
            loc_hashes.append(mc["local_deps_hash"])
            lock_sha = ""
            lock_name = None
            for cand in tuple(r.get("lockfiles", [])) + LOCKFILE_CANDIDATES:
                lf = rd / cand
                if lf.is_file():
                    raw = lf.read_bytes()
                    lock_sha = sha256_bytes(raw)
                    lock_name = cand
                    all_pkgs.update(parse_lockfile_packages(cand, raw))
                    break
            if not lock_sha and dr in extra_locks and extra_locks[dr].is_file():
                raw = extra_locks[dr].read_bytes()
                lock_sha = sha256_bytes(raw)
                lock_name = extra_locks[dr].name
                all_pkgs.update(parse_lockfile_packages(lock_name, raw))
            if not all_pkgs:
                all_pkgs.update(mc["dep_specs"])
            rcmds = list(r.get("install_commands", []))
            _, bcmds = _split_install_and_build_cmds(rcmds)
            if bcmds:
                has_build = True
            all_cmds.extend(rcmds)
            parts.append(f"{dr}|{mc['manifest_hash']}|{lock_sha}|{';'.join(rcmds)}")

        fp = sha256_bytes("|".join(parts).encode("utf-8"))
        nid = f"wt_{fp[:24]}"
        spec = ResourceSpec(
            node_id=nid,
            kind=NodeKind.DEP_ROOT,
            repo_family=repo_family,
            dep_root="__whole_tree__",
            runtime_key=rt_key,
            input_fingerprint=fp,
            pm_configs_hash=pm_cfg_h,
            lifecycle_scripts_hash=sha256_bytes("|".join(lc_hashes).encode()),
            local_deps_hash=sha256_bytes("|".join(loc_hashes).encode()),
            lockfile_packages=frozenset(all_pkgs),
            install_cmd=tuple(all_cmds),
            supports_incremental=False,
            required_parent_ids=(),
            pm_name=pm_name,
            pm_version=pm_ver,
            node_version=node_ver,
            has_build_step=has_build,
            target_subpath=".",
            is_whole_tree=True,
            commit=commit,
            source_path=source_dir,
            metadata={"roots": roots, "extra_locks": {k: str(v) for k, v in extra_locks.items()}},
        )
        specs.append(spec)
    else:
        # Resource Graph decomposed mode: per-root DEP_ROOT (+ optional BUILD_ARTIFACT)
        for r in roots:
            dr = r.get("dependency_root", ".")
            rd = source_dir if dr == "." else source_dir / dr
            r_pm = str(r.get("package_manager") or pm_name)
            r_pm_ver = str(r.get("package_manager_version") or pm_ver)
            r_rt_key = host_runtime_key(lang, node_ver, r_pm, r_pm_ver)
            pm_cfg_h = _hash_pm_configs(source_dir, rd)
            mc = _parse_manifest_closure(source_dir, rd)

            lock_sha = ""
            lock_name = None
            extra_lock_path: Path | None = None
            pkgs: frozenset[str] = frozenset()
            for cand in tuple(r.get("lockfiles", [])) + LOCKFILE_CANDIDATES:
                lf = rd / cand
                if lf.is_file():
                    raw = lf.read_bytes()
                    lock_sha = sha256_bytes(raw)
                    lock_name = cand
                    pkgs = parse_lockfile_packages(cand, raw)
                    break
            if not lock_sha and dr in extra_locks and extra_locks[dr].is_file():
                extra_lock_path = extra_locks[dr]
                raw = extra_lock_path.read_bytes()
                lock_sha = sha256_bytes(raw)
                lock_name = extra_lock_path.name
                pkgs = parse_lockfile_packages(lock_name, raw)
            if not pkgs:
                pkgs = mc["dep_specs"]

            raw_cmds = list(r.get("install_commands", ["npm install"]))
            install_cmds, build_cmds = _split_install_and_build_cmds(raw_cmds)
            if not install_cmds:
                install_cmds = raw_cmds

            install_norm = " && ".join(install_cmds)
            # If enable_rg_exact is False (e.g. F00 / F01), salt by commit so cross-commit exact reuse is disabled
            salt = "" if cfg.enable_rg_exact else f"|commit:{commit}"
            dep_fp_str = "|".join(
                [
                    repo_family,
                    dr,
                    r_rt_key,
                    lock_name or "nolock",
                    lock_sha,
                    mc["manifest_hash"],
                    pm_cfg_h,
                    mc["lifecycle_hash"],
                    mc["local_deps_hash"],
                    install_norm,
                ]
            ) + salt
            dep_fp = sha256_bytes(dep_fp_str.encode("utf-8"))
            dep_nid = f"dep_{dep_fp[:24]}"
            dep_spec = ResourceSpec(
                node_id=dep_nid,
                kind=NodeKind.DEP_ROOT,
                repo_family=repo_family,
                dep_root=dr,
                runtime_key=r_rt_key,
                input_fingerprint=dep_fp,
                pm_configs_hash=pm_cfg_h,
                lifecycle_scripts_hash=mc["lifecycle_hash"],
                local_deps_hash=mc["local_deps_hash"],
                lockfile_packages=pkgs,
                install_cmd=tuple(install_cmds),
                supports_incremental=_cmd_supports_incremental(install_cmds, r_pm, cfg),
                required_parent_ids=(),
                pm_name=r_pm,
                pm_version=r_pm_ver,
                node_version=node_ver,
                has_build_step=False,
                target_subpath="node_modules",
                is_whole_tree=False,
                commit=commit,
                source_path=source_dir,
                extra_lockfile_path=extra_lock_path,
                expected_lockfile_name=lock_name,
                metadata={"root_def": r},
            )
            specs.append(dep_spec)

            # Separate BUILD_ARTIFACT node if post-install build/generate commands exist
            if build_cmds:
                build_norm = " && ".join(build_cmds)
                build_input_hash = _hash_tree_inputs(rd)
                ba_fp_str = "|".join(
                    [
                        repo_family,
                        dr,
                        dep_nid,
                        build_input_hash,
                        pm_cfg_h,
                        build_norm,
                    ]
                ) + salt
                ba_fp = sha256_bytes(ba_fp_str.encode("utf-8"))
                ba_nid = f"art_{ba_fp[:24]}"
                ba_spec = ResourceSpec(
                    node_id=ba_nid,
                    kind=NodeKind.BUILD_ARTIFACT,
                    repo_family=repo_family,
                    dep_root=dr,
                    runtime_key=r_rt_key,
                    input_fingerprint=ba_fp,
                    pm_configs_hash=pm_cfg_h,
                    lifecycle_scripts_hash=mc["lifecycle_hash"],
                    local_deps_hash=mc["local_deps_hash"],
                    lockfile_packages=frozenset(),
                    install_cmd=tuple(build_cmds),
                    supports_incremental=False,
                    required_parent_ids=(dep_nid,),
                    pm_name=r_pm,
                    pm_version=r_pm_ver,
                    node_version=node_ver,
                    has_build_step=True,
                    target_subpath=".",
                    is_whole_tree=False,
                    commit=commit,
                    source_path=source_dir,
                    metadata={"root_def": r, "dep_node_id": dep_nid},
                )
                specs.append(ba_spec)

    plan = ProfilePlan(
        profile_id=str(profile.get("profile_id", f"{repo_family}@{commit[:8]}")),
        repo_family=repo_family,
        commit=commit,
        source_path=source_dir,
        ordered_node_ids=tuple(s.node_id for s in specs),
        node_version=node_ver,
        package_manager=pm_name,
        package_manager_version=pm_ver,
        test_runner=str(profile.get("test_runner", "mocha")),
        whole_tree=cfg.use_whole_tree_view,
        extra_lockfiles=tuple((k, Path(v)) for k, v in sorted(extra_locks.items())),
    )
    return plan, specs
