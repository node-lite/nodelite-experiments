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

import configparser
import fnmatch
import hashlib
import json
import platform
import re
import shlex
from pathlib import Path, PurePosixPath
from typing import Any

try:
    import tomllib  # Python 3.11+
except ImportError:  # pragma: no cover
    tomllib = None  # type: ignore[assignment]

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


def _parse_pnpm_workspace_globs(root_dir: Path) -> list[str]:
    """Parse `packages:` glob list from pnpm-workspace.yaml / pnpm-workspace.yml without external deps."""
    globs: list[str] = []
    for fname in ("pnpm-workspace.yaml", "pnpm-workspace.yml"):
        ws_file = root_dir / fname
        if not ws_file.is_file():
            continue
        try:
            lines = ws_file.read_text(encoding="utf-8", errors="replace").splitlines()
        except Exception:
            continue
        in_packages = False
        packages_indent = -1
        for raw_ln in lines:
            stripped_comment = re.sub(r"\s+#.*$", "", raw_ln).rstrip()
            if not stripped_comment.strip() or stripped_comment.lstrip().startswith("#"):
                continue
            indent = len(stripped_comment) - len(stripped_comment.lstrip(" "))
            s = stripped_comment.strip()
            if not in_packages:
                if s.startswith("packages:"):
                    in_packages = True
                    packages_indent = indent
                    rest = s[len("packages:"):].strip()
                    # Inline YAML flow list: packages: ['packages/*', '!packages/test']
                    if rest.startswith("[") and rest.endswith("]"):
                        for part in rest[1:-1].split(","):
                            val = part.strip().strip("'\"")
                            if val:
                                globs.append(val)
                        in_packages = False
                continue
            # Exit `packages:` block when indentation returns to or above `packages:` without a list item
            if indent <= packages_indent and not s.startswith("-"):
                in_packages = False
                continue
            if s.startswith("-"):
                item = s[1:].strip().strip("'\"")
                if item:
                    globs.append(item)
        break
    return globs


def _expand_workspace_manifests(root_dir: Path, ws_globs: list[str]) -> dict[str, str]:
    """Expand positive/negative workspace globs and hash each matched member's package.json."""
    pos_globs: list[str] = []
    neg_globs: list[str] = []
    for raw in ws_globs:
        pat = str(raw).strip()
        if not pat:
            continue
        if pat.startswith("!"):
            cleaned = pat[1:].strip().lstrip("./").rstrip("/")
            if cleaned:
                neg_globs.append(cleaned)
        else:
            cleaned = pat.lstrip("./").rstrip("/")
            if cleaned.endswith("/package.json"):
                cleaned = cleaned[: -len("/package.json")]
            if cleaned:
                pos_globs.append(cleaned)

    def _is_excluded(rel_posix: str) -> bool:
        parts = PurePosixPath(rel_posix).parts
        if "node_modules" in parts or ".git" in parts:
            return True
        for npat in neg_globs:
            if fnmatch.fnmatch(rel_posix, npat) or fnmatch.fnmatch(f"{rel_posix}/", f"{npat}/"):
                return True
            if npat.startswith("**/") and fnmatch.fnmatch(rel_posix, npat[3:]):
                return True
        return False

    manifests: dict[str, str] = {}
    for pattern in pos_globs:
        if any(ch in pattern for ch in ("*", "?", "[")):
            matches = sorted(root_dir.glob(pattern))
        else:
            cand = root_dir / pattern
            matches = [cand] if cand.exists() else []
        for match in matches:
            if not match.is_dir():
                continue
            try:
                rel_dir = match.relative_to(root_dir).as_posix()
            except ValueError:
                continue
            if _is_excluded(rel_dir):
                continue
            sub_pj = match / "package.json"
            if sub_pj.is_file():
                rel_pj = sub_pj.relative_to(root_dir).as_posix()
                manifests[f"ws:{rel_pj}"] = sha256_file(sub_pj)
    return manifests


def _resolve_js_local_target(base_dir: Path, spec: str, repo_root: Path) -> Path | None:
    """Resolve a relative JS/CJS/MJS/JSON require/import specifier inside repo_root."""
    s = spec.strip()
    if not s or not s.startswith("."):
        return None
    raw = (base_dir / s).resolve()
    candidates = [
        raw,
        raw.with_suffix(raw.suffix + ".js") if raw.suffix else Path(str(raw) + ".js"),
        Path(str(raw) + ".cjs"),
        Path(str(raw) + ".mjs"),
        Path(str(raw) + ".ts"),
        Path(str(raw) + ".mts"),
        Path(str(raw) + ".cts"),
        Path(str(raw) + ".json"),
        raw / "index.js",
        raw / "index.cjs",
        raw / "index.mjs",
        raw / "index.ts",
    ]
    for cand in candidates:
        try:
            cand.relative_to(repo_root)
        except ValueError:
            continue
        if cand.is_file():
            return cand
    return None


def _trace_js_lifecycle_closure(
    source_dir: Path,
    root_dir: Path,
    lifecycle: dict[str, str],
) -> tuple[dict[str, str], bool]:
    """Transitively trace local script files & static imports/reads referenced by JS lifecycle hooks.

    Returns (rel_path -> sha256, is_statically_closed).
    When a lifecycle hook cannot be statically closed (dynamic require, eval, child_process,
    unresolved target, or opaque command), is_statically_closed=False triggers conservative fallback.
    """
    if not lifecycle:
        return {}, True

    repo_root = source_dir.resolve()
    blobs: dict[str, str] = {}
    queue: list[Path] = []
    visited: set[Path] = set()
    statically_closed = True

    _BENIGN_NOOP_PATTERNS = (
        r"^\s*(?:true|:|echo\b.*)$",
        r"^\s*(?:npx\s+)?(?:is-ci\s*\|\|\s*)?husky(?:\s+install)?(?:\s*\|\|\s*true)?\s*$",
    )

    for _, raw_cmd in sorted(lifecycle.items()):
        cmd = str(raw_cmd).strip()
        if not cmd:
            continue
        if any(re.match(pat, cmd) for pat in _BENIGN_NOOP_PATTERNS):
            continue

        # Handle patch-package explicitly by hashing patches/
        if "patch-package" in cmd:
            patches_dir = root_dir / "patches"
            if patches_dir.is_dir():
                for pf in sorted(patches_dir.rglob("*")):
                    if pf.is_file() and not pf.is_symlink():
                        try:
                            rel = pf.resolve().relative_to(repo_root).as_posix()
                        except ValueError:
                            continue
                        blobs[rel] = sha256_file(pf)

        found_any_script = False
        for tok in re.findall(r"[\w./-]+\.(?:js|cjs|mjs|ts|mts|cts|sh|bash|py|json)", cmd):
            resolved = None
            for base in (root_dir, source_dir):
                cand = (base / tok.lstrip("./")).resolve()
                try:
                    cand.relative_to(repo_root)
                except ValueError:
                    continue
                if cand.is_file():
                    resolved = cand
                    break
            if resolved is not None:
                found_any_script = True
                if resolved not in visited:
                    visited.add(resolved)
                    queue.append(resolved)
            else:
                statically_closed = False

        # Opaque inline/native lifecycle commands (node -e, python -c, make, cargo, etc.)
        if not found_any_script and "patch-package" not in cmd:
            statically_closed = False
        if re.search(r"\b(?:node\s+-e|python3?\s+-c|eval\s+|make\b|cmake\b|gyp\b)\b", cmd):
            statically_closed = False

    # BFS over referenced script files to capture transitive local requires/imports/reads
    max_traced = 256
    while queue and len(blobs) < max_traced:
        cur = queue.pop(0)
        try:
            rel = cur.relative_to(repo_root).as_posix()
        except ValueError:
            continue
        blobs[rel] = sha256_file(cur)

        suf = cur.suffix.lower()
        try:
            text = cur.read_text(encoding="utf-8", errors="replace")
        except Exception:
            statically_closed = False
            continue

        if suf in (".js", ".cjs", ".mjs", ".ts", ".mts", ".cts"):
            # Detect dynamic require(expr), eval, new Function, or child_process spawning
            for m in re.finditer(r"\brequire\s*\(\s*([^)]+)\)", text):
                arg = m.group(1).strip()
                if not ((arg.startswith("'") and arg.endswith("'")) or (arg.startswith('"') and arg.endswith('"'))):
                    statically_closed = False
            if re.search(r"\b(?:eval\s*\(|new\s+Function\s*\(|child_process)\b", text):
                statically_closed = False

            specs_found: list[str] = []
            for pat in (
                r"\brequire\s*\(\s*['\"](\.[^'\"]+)['\"]\s*\)",
                r"\bimport\s+(?:[^'\"\n]+\s+from\s+)?['\"](\.[^'\"]+)['\"]",
                r"\bexport\s+[^'\"\n]+\s+from\s+['\"](\.[^'\"]+)['\"]",
                r"\bimport\s*\(\s*['\"](\.[^'\"]+)['\"]\s*\)",
                r"\breadFile(?:Sync)?\s*\(\s*(?:path\.(?:join|resolve)\s*\(\s*__dirname\s*,\s*)?['\"](\.?\.?/?[^'\"]+)['\"]",
            ):
                specs_found.extend(re.findall(pat, text))

            for sp in specs_found:
                if sp.startswith("."):
                    target = _resolve_js_local_target(cur.parent, sp, repo_root)
                else:
                    cand = (cur.parent / sp).resolve()
                    try:
                        cand.relative_to(repo_root)
                        target = cand if cand.is_file() else None
                    except ValueError:
                        target = None
                if target is None:
                    statically_closed = False
                elif target not in visited:
                    visited.add(target)
                    queue.append(target)

        elif suf in (".sh", ".bash"):
            for tok in re.findall(r"[\w./-]+\.(?:js|cjs|mjs|sh|bash|py|json)", text):
                cand = (cur.parent / tok.lstrip("./")).resolve()
                try:
                    cand.relative_to(repo_root)
                except ValueError:
                    continue
                if cand.is_file() and cand not in visited:
                    visited.add(cand)
                    queue.append(cand)
            if re.search(r"\$\(|`|\beval\b|\bmake\b|\bcmake\b", text):
                statically_closed = False
        elif suf == ".py":
            statically_closed = False

    if len(queue) > 0:
        statically_closed = False

    if not statically_closed:
        # Conservative soundness fallback: hash non-output source tree so indirect inputs never false-hit
        blobs["__unclosed_lifecycle_tree__"] = _hash_tree_inputs(root_dir)

    return blobs, statically_closed


def _install_cmds_ignore_scripts(install_cmds: list[str]) -> bool:
    """Return True iff every install command explicitly disables lifecycle scripts via --ignore-scripts."""
    if not install_cmds:
        return False
    for cmd in install_cmds:
        try:
            toks = shlex.split(cmd)
        except ValueError:
            toks = cmd.split()
        if "--ignore-scripts" not in toks:
            return False
    return True


def _parse_manifest_closure(
    source_dir: Path,
    root_dir: Path,
    ignore_scripts: bool = False,
) -> dict[str, Any]:
    pj = root_dir / "package.json"
    if not pj.is_file():
        return {
            "manifest_hash": "",
            "lifecycle_hash": sha256_bytes(b"{}"),
            "lifecycle_closed": True,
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
            "lifecycle_closed": False,
            "local_deps_hash": sha256_bytes(b"unparseable"),
            "dep_specs": frozenset(),
            "has_build_script": False,
        }

    scripts = data.get("scripts") if isinstance(data.get("scripts"), dict) else {}
    lifecycle = {k: scripts[k] for k in LIFECYCLE_KEYS if k in scripts}

    if ignore_scripts:
        # Install commands explicitly pass --ignore-scripts: lifecycle hooks do not execute
        lifecycle_blobs = {"__ignore_scripts__": "true"}
        lifecycle_closed = True
    else:
        # Transitively trace referenced local scripts & static imports (with conservative fallback if unclosed)
        lifecycle_blobs, lifecycle_closed = _trace_js_lifecycle_closure(source_dir, root_dir, lifecycle)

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

    pnpm_ws_globs = _parse_pnpm_workspace_globs(root_dir)
    combined_ws_globs = list(dict.fromkeys(ws_globs + pnpm_ws_globs))
    local_manifests.update(_expand_workspace_manifests(root_dir, combined_ws_globs))

    manifest_norm = json.dumps(
        {
            "deps": dep_fields,
            "engines": data.get("engines"),
            "packageManager": data.get("packageManager"),
            "workspaces": workspaces,
            "pnpm_workspaces": pnpm_ws_globs,
        },
        sort_keys=True,
    ).encode("utf-8")

    lifecycle_norm = json.dumps(
        {"scripts": lifecycle, "blobs": lifecycle_blobs},
        sort_keys=True,
    ).encode("utf-8")

    local_norm = json.dumps(
        {
            "workspaces": workspaces,
            "pnpm_workspaces": pnpm_ws_globs,
            "local_deps": local_deps,
            "local_manifests": local_manifests,
        },
        sort_keys=True,
    ).encode("utf-8")

    return {
        "manifest_hash": sha256_bytes(manifest_norm),
        "lifecycle_hash": sha256_bytes(lifecycle_norm),
        "lifecycle_closed": lifecycle_closed,
        "local_deps_hash": sha256_bytes(local_norm),
        "dep_specs": frozenset(dep_specs),
        "has_build_script": any(k in scripts for k in ("build", "generate", "compile", "tsc")),
    }


def _hash_tree_inputs(
    root_dir: Path,
    exclude_dirs: tuple[str, ...] = ("node_modules", ".git", ".nuxt", "dist", "build", ".venv", "__pycache__", ".pytest_cache"),
    include_paths: list[str] | None = None,
) -> str:
    """Hash source files under root_dir (or specific include_paths) for BUILD_ARTIFACT keying."""
    h = hashlib.sha256()
    if not root_dir.is_dir():
        return ""
    ex = set(exclude_dirs)
    entries: set[Path] = set()
    roots_to_scan: list[Path] = []
    if include_paths:
        for pat in include_paths:
            matched = list(root_dir.glob(pat))
            if not matched and (root_dir / pat).exists():
                matched = [root_dir / pat]
            roots_to_scan.extend(matched)
    else:
        roots_to_scan = [root_dir]

    for scan_item in roots_to_scan:
        if scan_item.is_file() and not scan_item.is_symlink():
            entries.add(scan_item)
        elif scan_item.is_dir():
            for p in scan_item.rglob("*"):
                if any(part in ex for part in p.relative_to(root_dir).parts):
                    continue
                if p.is_file() and not p.is_symlink():
                    entries.add(p)

    for p in sorted(entries):
        rel = str(p.relative_to(root_dir))
        h.update(rel.encode("utf-8"))
        h.update(b"\x00")
        h.update(sha256_file(p).encode("ascii"))
        h.update(b"\n")
    return h.hexdigest()


PYTHON_LOCKFILE_CANDIDATES = (
    "uv.lock",
    "poetry.lock",
    "pdm.lock",
    "requirements.lock",
    "requirements.txt",
    "requirements-dev.txt",
)

PYTHON_NATIVE_EXTS = (".c", ".cc", ".cpp", ".cxx", ".h", ".hpp", ".hh", ".pyx", ".pxd", ".pxi", ".tp", ".f", ".f90")
PYTHON_NATIVE_BUILD_FILES = ("setup.py", "meson.build", "meson_options.txt", "CMakeLists.txt")

C_CPP_SRC_EXTS = (
    ".c", ".cc", ".cpp", ".cxx", ".c++",
    ".h", ".hh", ".hpp", ".hxx", ".h++",
    ".ipp", ".tcc", ".inl", ".inc",
    ".s", ".S", ".asm", ".cu", ".cuh",
    ".y", ".l", ".proto", ".fbs", ".capnp",
)
C_CPP_BUILD_CFG_NAMES = (
    "CMakeLists.txt", "Makefile", "GNUmakefile", "makefile",
    "meson.build", "meson_options.txt", "configure", "configure.ac",
    "Makefile.am", "Makefile.in", "SConstruct", "BUILD", "BUILD.bazel", "WORKSPACE",
)
C_CPP_BUILD_CFG_EXTS = (
    ".cmake", ".mk", ".in", ".m4", ".ac", ".am", ".pc",
    ".ld", ".lds", ".map", ".def", ".sym", ".vers",
    ".py", ".sh", ".pl", ".awk", ".sed", ".tpl", ".tmpl",
)
C_CPP_PURE_DOC_EXTS = (".md", ".rst", ".adoc", ".png", ".jpg", ".jpeg", ".gif", ".svg", ".ico", ".pdf")
C_CPP_PURE_DOC_NAMES = ("LICENSE", "COPYING", "AUTHORS", "CHANGELOG", "NOTICE", ".gitignore", ".gitattributes", ".clang-format", ".editorconfig")


def _norm_py_req(req: str) -> str:
    return re.sub(r"\s+", "", req.strip().lower())


def _extract_python_cli_req_files(root_dir: Path, install_commands: list[str]) -> tuple[list[Path], list[Path], bool]:
    """Extract -r/--requirement, -c/--constraint, and --find-links paths from Python install commands."""
    req_entries: list[Path] = []
    find_links_dirs: list[Path] = []
    complete = True

    for raw_cmd in install_commands:
        # Split chained shell commands on && / ; / ||
        for sub_cmd in re.split(r"\s*(?:&&|\|\||;)\s*", str(raw_cmd)):
            sub_cmd = sub_cmd.strip()
            if not sub_cmd:
                continue
            try:
                toks = shlex.split(sub_cmd)
            except ValueError:
                toks = sub_cmd.split()
            i = 0
            while i < len(toks):
                tok = toks[i]
                val: str | None = None
                kind: str | None = None
                if tok in ("-r", "--requirement", "-c", "--constraint"):
                    kind = "req"
                    if i + 1 < len(toks):
                        val = toks[i + 1]
                        i += 1
                elif tok.startswith(("--requirement=", "--constraint=")):
                    kind = "req"
                    val = tok.split("=", 1)[1]
                elif tok.startswith(("-r", "-c")) and len(tok) > 2 and not tok.startswith("--"):
                    kind = "req"
                    val = tok[2:]
                elif tok in ("-f", "--find-links"):
                    kind = "find_links"
                    if i + 1 < len(toks):
                        val = toks[i + 1]
                        i += 1
                elif tok.startswith("--find-links="):
                    kind = "find_links"
                    val = tok.split("=", 1)[1]

                if kind == "req" and val:
                    if re.match(r"^https?://", val):
                        complete = False
                    else:
                        p = (root_dir / val).resolve()
                        if p.is_file():
                            req_entries.append(p)
                        else:
                            complete = False
                elif kind == "find_links" and val and not re.match(r"^https?://", val):
                    d = (root_dir / val).resolve()
                    if d.is_dir():
                        find_links_dirs.append(d)
                i += 1
    return req_entries, find_links_dirs, complete


def _parse_python_req_files_recursive(
    root_dir: Path,
    entry_files: list[Path],
) -> tuple[dict[str, str], set[str], bool]:
    """Recursively hash and parse requirements/constraints files following -r / -c relative to referencing file."""
    repo_root = root_dir.resolve()
    file_hashes: dict[str, str] = {}
    dep_specs: set[str] = set()
    complete = True
    visited: set[Path] = set()
    queue: list[Path] = []

    for ef in entry_files:
        rp = ef.resolve()
        if rp not in visited:
            visited.add(rp)
            queue.append(rp)

    while queue:
        cur = queue.pop(0)
        if not cur.is_file():
            complete = False
            continue
        try:
            rel = cur.relative_to(repo_root).as_posix()
        except ValueError:
            rel = str(cur)
        raw = cur.read_bytes()
        file_hashes[rel] = sha256_bytes(raw)

        # Only parse pip directives inside text requirement/constraint files
        if not (cur.suffix.lower() in (".txt", ".in", ".pip", ".req") or "requirements" in cur.name.lower() or "constraints" in cur.name.lower()):
            continue

        # Join backslash-continued lines
        raw_lines = raw.decode("utf-8", errors="replace").splitlines()
        merged_lines: list[str] = []
        buf = ""
        for ln in raw_lines:
            stripped = ln.rstrip()
            if stripped.endswith("\\"):
                buf += stripped[:-1] + " "
            else:
                merged_lines.append(buf + stripped)
                buf = ""
        if buf:
            merged_lines.append(buf)

        for ln in merged_lines:
            # Strip comments (preserving URL fragments only if no leading space before #)
            clean = re.sub(r"(?:^|\s)#.*$", "", ln).strip()
            if not clean:
                continue
            if clean.startswith("-"):
                try:
                    toks = shlex.split(clean)
                except ValueError:
                    toks = clean.split()
                j = 0
                while j < len(toks):
                    t = toks[j]
                    sub_val: str | None = None
                    if t in ("-r", "--requirement", "-c", "--constraint"):
                        if j + 1 < len(toks):
                            sub_val = toks[j + 1]
                            j += 1
                    elif t.startswith(("--requirement=", "--constraint=")):
                        sub_val = t.split("=", 1)[1]
                    elif t.startswith(("-r", "-c")) and len(t) > 2 and not t.startswith("--"):
                        sub_val = t[2:]
                    elif t in ("-e", "--editable") and j + 1 < len(toks):
                        ed_val = toks[j + 1]
                        j += 1
                        dep_specs.add(_norm_py_req(f"-e {ed_val}"))
                        if not re.match(r"^(?:https?|git\+|hg\+|svn\+)://", ed_val):
                            ed_clean = ed_val.split("[", 1)[0]
                            ed_dir = (cur.parent / ed_clean).resolve()
                            for mf in ("pyproject.toml", "setup.cfg", "setup.py"):
                                mp = ed_dir / mf
                                if mp.is_file():
                                    try:
                                        mrel = mp.relative_to(repo_root).as_posix()
                                    except ValueError:
                                        mrel = str(mp)
                                    file_hashes[mrel] = sha256_file(mp)

                    if sub_val:
                        if re.match(r"^https?://", sub_val):
                            complete = False
                        else:
                            child = (cur.parent / sub_val).resolve()
                            if not child.is_file():
                                complete = False
                            elif child not in visited:
                                visited.add(child)
                                queue.append(child)
                    j += 1
            else:
                dep_specs.add(_norm_py_req(clean))

    return file_hashes, dep_specs, complete


def _parse_python_dep_closure(source_dir: Path, root_dir: Path, root_def: dict[str, Any]) -> dict[str, Any]:
    """Parse normalized Python dependency specifiers including recursive -r/-c requirements & constraints."""
    dep_specs: set[str] = set()
    dep_sections: dict[str, Any] = {}
    lock_sha = ""
    lock_name: str | None = None

    install_cmds = [str(c) for c in root_def.get("install_commands", [])]
    cli_req_files, find_links_dirs, cli_complete = _extract_python_cli_req_files(root_dir, install_cmds)

    # 1. Explicit lockfiles + CLI -r/-c requirement/constraint files + default candidates (recursively resolved)
    entry_req_files: list[Path] = list(cli_req_files)
    for cand in tuple(root_def.get("lockfiles", [])) + PYTHON_LOCKFILE_CANDIDATES:
        lf = root_dir / cand
        if lf.is_file():
            if lock_name is None:
                lock_name = cand
            if lf.resolve() not in {p.resolve() for p in entry_req_files}:
                entry_req_files.append(lf)
            # If no explicit CLI -r/-c was provided, take first matching candidate unless more are listed in lockfiles
            if not cli_req_files and cand not in tuple(root_def.get("lockfiles", [])):
                break

    req_file_hashes, rec_specs, rec_complete = _parse_python_req_files_recursive(root_dir, entry_req_files)
    req_complete = cli_complete and rec_complete
    dep_specs.update(rec_specs)

    # Hash local wheel/sdist artifacts in any --find-links directory matching parsed specs (if local dir inside repo)
    local_wheels: dict[str, str] = {}
    repo_root = source_dir.resolve()
    for fl_dir in find_links_dirs:
        try:
            fl_dir.relative_to(repo_root)
        except ValueError:
            continue
        for wf in sorted(fl_dir.glob("*.whl")):
            if wf.is_file():
                wrel = wf.resolve().relative_to(repo_root).as_posix()
                local_wheels[wrel] = sha256_file(wf)

    if req_file_hashes:
        dep_sections["req_files"] = req_file_hashes
        if lock_name is None:
            lock_name = sorted(req_file_hashes.keys())[0]
        lock_sha = sha256_bytes(json.dumps(req_file_hashes, sort_keys=True).encode("utf-8"))
    if local_wheels:
        dep_sections["local_wheels"] = local_wheels
    if not req_complete:
        dep_sections["__incomplete_req_tree__"] = _hash_tree_inputs(root_dir)

    install_str = " && ".join(install_cmds)
    requested_extras: set[str] = set()
    for m in re.finditer(r"\[([A-Za-z0-9_.,\- ]+)\]", install_str):
        for ex in m.group(1).split(","):
            ex_c = ex.strip().lower()
            if ex_c:
                requested_extras.add(ex_c)

    # 2. pyproject.toml dependency sections only
    pp = root_dir / "pyproject.toml"
    if pp.is_file():
        raw_pp = pp.read_bytes()
        if tomllib is not None:
            try:
                tdata = tomllib.loads(raw_pp.decode("utf-8", errors="replace"))
                bs = tdata.get("build-system") or {}
                proj = tdata.get("project") or {}
                tool_poetry = (tdata.get("tool") or {}).get("poetry") or {}
                tool_uv = (tdata.get("tool") or {}).get("uv") or {}
                opt_deps = proj.get("optional-dependencies") or {}
                used_opt = {k: v for k, v in opt_deps.items() if k.lower() in requested_extras} if isinstance(opt_deps, dict) else {}
                dep_sections["pyproject"] = {
                    "build_requires": bs.get("requires"),
                    "build_backend": bs.get("build-backend"),
                    "requires_python": proj.get("requires-python"),
                    "dependencies": proj.get("dependencies"),
                    "optional_dependencies": used_opt,
                    "poetry_dependencies": tool_poetry.get("dependencies"),
                    "uv": tool_uv,
                }
                for req in (bs.get("requires") or []) + (proj.get("dependencies") or []):
                    if isinstance(req, str):
                        dep_specs.add(_norm_py_req(req))
            except Exception:
                dep_sections["pyproject_raw"] = sha256_bytes(raw_pp)
        else:
            # Python 3.10 fallback: extract dependency lines conservatively
            txt = raw_pp.decode("utf-8", errors="replace")
            rel_lines = []
            in_sec = False
            for ln in txt.splitlines():
                st = ln.strip()
                if st.startswith("["):
                    in_sec = any(k in st for k in ("build-system", "dependencies", "tool.uv", "tool.poetry.dependencies"))
                if in_sec or st.startswith(("requires-python", "requires =", "dependencies")):
                    rel_lines.append(st)
            dep_sections["pyproject_lines"] = rel_lines

    # 3. setup.cfg dependency sections only (exclude unused optional extras like [docs])
    sc = root_dir / "setup.cfg"
    if sc.is_file():
        cp = configparser.ConfigParser(interpolation=None)
        try:
            cp.read_string(sc.read_text(encoding="utf-8", errors="replace"))
            opts = {}
            if cp.has_section("options"):
                for k in ("python_requires", "install_requires", "setup_requires"):
                    if cp.has_option("options", k):
                        val = cp.get("options", k)
                        opts[k] = val
                        if k in ("install_requires", "setup_requires"):
                            for ln in val.splitlines():
                                ln = ln.split("#", 1)[0].strip()
                                if ln:
                                    dep_specs.add(_norm_py_req(ln))
            extras = {}
            if cp.has_section("options.extras_require"):
                for ek, ev in cp.items("options.extras_require"):
                    if ek.lower() in requested_extras:
                        extras[ek] = ev
            dep_sections["setup_cfg"] = {"options": opts, "extras": extras}
        except Exception:
            dep_sections["setup_cfg_raw"] = sha256_file(sc)

    # 4. setup.py fallback when neither pyproject nor setup.cfg declares deps
    sp = root_dir / "setup.py"
    if sp.is_file() and not dep_specs:
        txt = sp.read_text(encoding="utf-8", errors="replace")
        req_blocks = re.findall(r"(?:install_requires|setup_requires|python_requires)\s*=\s*[\[\(\"\'][^\]\)\n]{0,1000}", txt)
        dep_sections["setup_py_reqs"] = req_blocks
        for blk in req_blocks:
            for q in re.findall(r"['\"]([A-Za-z0-9_.\-\[\]<>~=!, ]+)['\"]", blk):
                dep_specs.add(_norm_py_req(q))

    # 5. Explicit extra_pip_packages configured on profile root
    extra_pkgs = [str(x) for x in root_def.get("extra_pip_packages", [])]
    if extra_pkgs:
        dep_sections["extra_pip_packages"] = extra_pkgs
        for pkg in extra_pkgs:
            dep_specs.add(_norm_py_req(pkg))

    # Config files affecting pip/uv resolution
    cfg_hashes: dict[str, str] = {}
    for fname in ("pip.conf", ".python-version", "uv.toml"):
        fp = root_dir / fname
        if fp.is_file():
            cfg_hashes[fname] = sha256_file(fp)

    manifest_hash = sha256_bytes(json.dumps(dep_sections, sort_keys=True).encode("utf-8"))
    pm_cfg_hash = sha256_bytes(json.dumps(cfg_hashes, sort_keys=True).encode("utf-8"))
    return {
        "manifest_hash": manifest_hash,
        "lock_sha": lock_sha,
        "lock_name": lock_name,
        "pm_configs_hash": pm_cfg_hash,
        "dep_specs": frozenset(dep_specs),
        "req_complete": req_complete,
    }


def _hash_python_native_inputs(root_dir: Path, include_paths: list[str] | None = None) -> str:
    """Hash C/Cython native extension sources, headers & build definitions under root_dir."""
    h = hashlib.sha256()
    if not root_dir.is_dir():
        return ""
    ex = {".git", ".venv", "build", "dist", "__pycache__", ".pytest_cache", "node_modules"}
    entries: list[Path] = []
    for p in root_dir.rglob("*"):
        rel_parts = p.relative_to(root_dir).parts
        if any(part in ex for part in rel_parts):
            continue
        if not p.is_file() or p.is_symlink():
            continue
        name = p.name
        suf = p.suffix.lower()
        rel_str = str(p.relative_to(root_dir))
        if (
            suf in PYTHON_NATIVE_EXTS
            or name in PYTHON_NATIVE_BUILD_FILES
            or "_build_utils/" in rel_str
            or "cextern/" in rel_str
        ):
            entries.append(p)
    if include_paths:
        for pat in include_paths:
            for m in root_dir.glob(pat):
                if m.is_file() and not m.is_symlink():
                    entries.append(m)
    for p in sorted(set(entries)):
        rel = str(p.relative_to(root_dir))
        h.update(rel.encode("utf-8"))
        h.update(b"\x00")
        h.update(sha256_file(p).encode("ascii"))
        h.update(b"\n")
    return h.hexdigest()


def _collect_c_cpp_closure(
    root_dir: Path,
    include_subdirs: list[str] | None = None,
    exclude_subdirs: tuple[str, ...] = (".git", ".venv", "node_modules", "__pycache__", ".pytest_cache", ".github", "docs"),
    build_output_dir: str | None = "build",
) -> dict[str, Any]:
    """Collect C/C++ build-config, template, codegen & source/header hashes for exact & incremental reuse.

    Distinguishes checked-in build script dirs (e.g. zstd's build/cmake/) from the configured build
    output directory (`build_output_dir`), and hashes templates/codegen inputs (such as config.h.in)
    into `build_cfg_hash` so generated headers and configure inputs never cause false cache hits.
    """
    ex = set(exclude_subdirs)
    out_prefix = (build_output_dir or "").strip().strip("/")
    # If `build_output_dir` (e.g. "build") exists as a checked-in source script dir (like zstd's build/cmake),
    # only skip it if it actually looks like a build output dir (CMakeCache.txt / build.ninja) or matches a distinct target_subpath!
    skip_out_prefix = bool(out_prefix)
    if out_prefix == "build" and root_dir.is_dir():
        bdir = root_dir / "build"
        if bdir.is_dir() and any((bdir / sub).is_dir() for sub in ("cmake", "meson", "single_file_libs")):
            skip_out_prefix = False

    bcfg_items: list[tuple[str, str]] = []
    src_items: list[tuple[str, str]] = []

    if root_dir.is_dir():
        for p in root_dir.rglob("*"):
            rel_path = p.relative_to(root_dir)
            rel_parts = rel_path.parts
            if any(part in ex for part in rel_parts):
                continue
            rel = rel_path.as_posix()
            if skip_out_prefix and (rel == out_prefix or rel.startswith(out_prefix + "/")):
                continue
            if not p.is_file() or p.is_symlink():
                continue
            name = p.name
            suf = p.suffix
            suf_low = suf.lower()
            # Exclude pure documentation / media / VCS-only metadata files
            if suf_low in C_CPP_PURE_DOC_EXTS:
                continue
            if name in C_CPP_PURE_DOC_NAMES or any(name.upper().startswith(prefix) for prefix in ("LICENSE", "COPYING", "README", "CHANGELOG", "NOTICE", "AUTHORS")):
                continue

            if name in C_CPP_BUILD_CFG_NAMES or suf_low in C_CPP_BUILD_CFG_EXTS:
                bcfg_items.append((rel, sha256_file(p)))
            elif suf in C_CPP_SRC_EXTS:
                if include_subdirs:
                    if not any(rel == sd or rel.startswith(sd.rstrip("/") + "/") for sd in include_subdirs):
                        continue
                src_items.append((rel, sha256_file(p)))
            else:
                # Any other non-doc repo file (e.g., VERSION, lookup tables, custom templates) enters build_cfg_hash
                # so configure/codegen inputs can never be silently omitted.
                bcfg_items.append((rel, sha256_file(p)))

    bcfg_items.sort()
    src_items.sort()
    bcfg_hash = sha256_bytes("\n".join(f"{r}:{s}" for r, s in bcfg_items).encode("utf-8"))
    src_hash = sha256_bytes("\n".join(f"{r}:{s}" for r, s in src_items).encode("utf-8"))
    file_pkgs = frozenset(f"{r}@{s[:12]}" for r, s in src_items)
    return {
        "build_cfg_hash": bcfg_hash,
        "src_hash": src_hash,
        "file_pkgs": file_pkgs,
        "n_src_files": len(src_items),
        "n_bcfg_files": len(bcfg_items),
    }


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
    lang = str(profile.get("language", "javascript")).lower()
    node_ver = str(profile.get("node_version", "18"))
    py_ver = str(profile.get("python_version", "3.10"))
    compiler_ver = str(profile.get("compiler_version", "gcc-13"))
    default_pm = "uv" if lang == "python" else ("cmake-ninja" if lang in ("c", "cpp") else "npm")
    pm_name = str(profile.get("package_manager") or default_pm)
    pm_ver = str(profile.get("package_manager_version") or "")
    runtime_ver = py_ver if lang == "python" else (compiler_ver if lang in ("c", "cpp") else node_ver)
    rt_key = host_runtime_key(lang, runtime_ver, pm_name, pm_ver)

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

    # --- Polyglot Branch A: Python ---
    if lang == "python":
        salt = "" if cfg.enable_rg_exact else f"|commit:{commit}"
        if cfg.use_whole_tree_view:
            all_cmds: list[str] = []
            all_pkgs: set[str] = set()
            parts = [repo_family, commit, rt_key]
            has_build = False
            for r in roots:
                dr = r.get("dependency_root", ".")
                rd = source_dir if dr == "." else source_dir / dr
                pc = _parse_python_dep_closure(source_dir, rd, r)
                all_pkgs.update(pc["dep_specs"])
                icmds = list(r.get("install_commands", []))
                bcmds = list(r.get("build_commands", []))
                if bcmds:
                    has_build = True
                all_cmds.extend(icmds + bcmds)
                parts.append(f"{dr}|{pc['manifest_hash']}|{pc['lock_sha']}|{';'.join(icmds + bcmds)}")
            fp = sha256_bytes("|".join(parts).encode("utf-8"))
            specs.append(
                ResourceSpec(
                    node_id=f"wt_{fp[:24]}",
                    kind=NodeKind.DEP_ROOT,
                    repo_family=repo_family,
                    dep_root="__whole_tree__",
                    runtime_key=rt_key,
                    input_fingerprint=fp,
                    pm_configs_hash=sha256_bytes(b"py_wt"),
                    lifecycle_scripts_hash=sha256_bytes(b"py_wt"),
                    local_deps_hash=sha256_bytes(b"py_wt"),
                    lockfile_packages=frozenset(all_pkgs),
                    install_cmd=tuple(all_cmds),
                    supports_incremental=False,
                    required_parent_ids=(),
                    pm_name=pm_name,
                    pm_version=pm_ver,
                    node_version=py_ver,
                    language="python",
                    has_build_step=has_build,
                    target_subpath=".",
                    is_whole_tree=True,
                    commit=commit,
                    source_path=source_dir,
                    metadata={"roots": roots},
                )
            )
        else:
            for r in roots:
                dr = r.get("dependency_root", ".")
                rd = source_dir if dr == "." else source_dir / dr
                r_pm = str(r.get("package_manager") or pm_name)
                r_pm_ver = str(r.get("package_manager_version") or pm_ver)
                r_rt_key = host_runtime_key("python", py_ver, r_pm, r_pm_ver)
                pc = _parse_python_dep_closure(source_dir, rd, r)
                install_cmds = list(r.get("install_commands", []))
                build_cmds = list(r.get("build_commands", []))
                install_norm = " && ".join(install_cmds)
                dep_fp_str = "|".join(
                    [
                        repo_family,
                        dr,
                        r_rt_key,
                        pc["lock_name"] or "nolock",
                        pc["lock_sha"],
                        pc["manifest_hash"],
                        pc["pm_configs_hash"],
                        install_norm,
                    ]
                ) + salt
                dep_fp = sha256_bytes(dep_fp_str.encode("utf-8"))
                dep_nid = f"dep_{dep_fp[:24]}"
                specs.append(
                    ResourceSpec(
                        node_id=dep_nid,
                        kind=NodeKind.DEP_ROOT,
                        repo_family=repo_family,
                        dep_root=dr,
                        runtime_key=r_rt_key,
                        input_fingerprint=dep_fp,
                        pm_configs_hash=pc["pm_configs_hash"],
                        lifecycle_scripts_hash=sha256_bytes(b"py_venv"),
                        local_deps_hash=sha256_bytes(b"py_venv"),
                        lockfile_packages=pc["dep_specs"],
                        install_cmd=tuple(install_cmds),
                        supports_incremental=bool(r.get("supports_incremental", True)) and bool(pc.get("req_complete", True)),
                        required_parent_ids=(),
                        pm_name=r_pm,
                        pm_version=r_pm_ver,
                        node_version=py_ver,
                        language="python",
                        has_build_step=False,
                        target_subpath=str(r.get("target_subpath", ".venv")),
                        is_whole_tree=False,
                        commit=commit,
                        source_path=source_dir,
                        metadata={"root_def": r, "python_version": py_ver},
                    )
                )
                if build_cmds:
                    build_norm = " && ".join(build_cmds)
                    if r.get("build_all_inputs"):
                        ba_in_hash = _hash_tree_inputs(rd, include_paths=r.get("build_input_paths"))
                    else:
                        ba_in_hash = _hash_python_native_inputs(rd, include_paths=r.get("build_input_paths"))
                    ba_fp_str = "|".join([repo_family, dr, dep_nid, ba_in_hash, pc["pm_configs_hash"], build_norm]) + salt
                    ba_fp = sha256_bytes(ba_fp_str.encode("utf-8"))
                    specs.append(
                        ResourceSpec(
                            node_id=f"art_{ba_fp[:24]}",
                            kind=NodeKind.BUILD_ARTIFACT,
                            repo_family=repo_family,
                            dep_root=dr,
                            runtime_key=r_rt_key,
                            input_fingerprint=ba_fp,
                            pm_configs_hash=pc["pm_configs_hash"],
                            lifecycle_scripts_hash=sha256_bytes(b"py_ext"),
                            local_deps_hash=sha256_bytes(b"py_ext"),
                            lockfile_packages=frozenset(),
                            install_cmd=tuple(build_cmds),
                            supports_incremental=False,
                            required_parent_ids=(dep_nid,),
                            pm_name=r_pm,
                            pm_version=r_pm_ver,
                            node_version=py_ver,
                            language="python",
                            has_build_step=True,
                            target_subpath=".",
                            is_whole_tree=False,
                            commit=commit,
                            source_path=source_dir,
                            metadata={"root_def": r, "dep_node_id": dep_nid, "python_version": py_ver},
                        )
                    )
        plan = ProfilePlan(
            profile_id=str(profile.get("profile_id", f"{repo_family}@{commit[:8]}")),
            repo_family=repo_family,
            commit=commit,
            source_path=source_dir,
            ordered_node_ids=tuple(s.node_id for s in specs),
            node_version=py_ver,
            language="python",
            python_version=py_ver,
            package_manager=pm_name,
            package_manager_version=pm_ver,
            test_runner=str(profile.get("test_runner", "pytest")),
            whole_tree=cfg.use_whole_tree_view,
        )
        return plan, specs

    # --- Polyglot Branch B: C / C++ ---
    if lang in ("c", "cpp"):
        salt = "" if cfg.enable_rg_exact else f"|commit:{commit}"
        if cfg.use_whole_tree_view:
            all_cmds = []
            parts = [repo_family, commit, rt_key]
            for r in roots:
                icmds = list(r.get("install_commands", []))
                bcmds = list(r.get("build_commands", []))
                all_cmds.extend(icmds + bcmds)
                parts.append(";".join(icmds + bcmds))
            fp = sha256_bytes("|".join(parts).encode("utf-8"))
            specs.append(
                ResourceSpec(
                    node_id=f"wt_{fp[:24]}",
                    kind=NodeKind.DEP_ROOT,
                    repo_family=repo_family,
                    dep_root="__whole_tree__",
                    runtime_key=rt_key,
                    input_fingerprint=fp,
                    pm_configs_hash=sha256_bytes(b"cc_wt"),
                    lifecycle_scripts_hash=sha256_bytes(b"cc_wt"),
                    local_deps_hash=sha256_bytes(b"cc_wt"),
                    lockfile_packages=frozenset(),
                    install_cmd=tuple(all_cmds),
                    supports_incremental=False,
                    required_parent_ids=(),
                    pm_name=pm_name,
                    pm_version=pm_ver,
                    node_version=compiler_ver,
                    language=lang,
                    has_build_step=True,
                    target_subpath=".",
                    is_whole_tree=True,
                    commit=commit,
                    source_path=source_dir,
                    metadata={"roots": roots},
                )
            )
        else:
            for r in roots:
                dr = r.get("dependency_root", ".")
                rd = source_dir if dr == "." else source_dir / dr
                r_pm = str(r.get("package_manager") or pm_name)
                r_pm_ver = str(r.get("package_manager_version") or pm_ver)
                r_rt_key = host_runtime_key(lang, compiler_ver, r_pm, r_pm_ver)
                cc = _collect_c_cpp_closure(
                    rd,
                    include_subdirs=r.get("lib_subdirs"),
                    build_output_dir=str(r.get("target_subpath", "build")),
                )
                install_cmds = list(r.get("install_commands", []))
                inc_cmds = list(r.get("incremental_commands", []))
                build_cmds = list(r.get("build_commands", []))
                install_norm = " && ".join(install_cmds)
                dep_fp_str = "|".join(
                    [
                        repo_family,
                        dr,
                        r_rt_key,
                        cc["build_cfg_hash"],
                        cc["src_hash"],
                        install_norm,
                    ]
                ) + salt
                dep_fp = sha256_bytes(dep_fp_str.encode("utf-8"))
                dep_nid = f"dep_{dep_fp[:24]}"
                specs.append(
                    ResourceSpec(
                        node_id=dep_nid,
                        kind=NodeKind.DEP_ROOT,
                        repo_family=repo_family,
                        dep_root=dr,
                        runtime_key=r_rt_key,
                        input_fingerprint=dep_fp,
                        pm_configs_hash=cc["build_cfg_hash"],
                        lifecycle_scripts_hash=sha256_bytes(install_norm.encode("utf-8")),
                        local_deps_hash=sha256_bytes(b"cc_local"),
                        lockfile_packages=cc["file_pkgs"],
                        install_cmd=tuple(install_cmds),
                        supports_incremental=bool(r.get("supports_incremental", True)),
                        required_parent_ids=(),
                        pm_name=r_pm,
                        pm_version=r_pm_ver,
                        node_version=compiler_ver,
                        language=lang,
                        has_build_step=True,
                        target_subpath=str(r.get("target_subpath", "build")),
                        is_whole_tree=False,
                        commit=commit,
                        source_path=source_dir,
                        metadata={
                            "root_def": r,
                            "incremental_commands": inc_cmds,
                        },
                    )
                )
                if build_cmds:
                    build_norm = " && ".join(build_cmds)
                    test_cc = _collect_c_cpp_closure(rd, include_subdirs=r.get("test_subdirs"))
                    ba_fp_str = "|".join([repo_family, dr, dep_nid, test_cc["build_cfg_hash"], test_cc["src_hash"], build_norm]) + salt
                    ba_fp = sha256_bytes(ba_fp_str.encode("utf-8"))
                    specs.append(
                        ResourceSpec(
                            node_id=f"art_{ba_fp[:24]}",
                            kind=NodeKind.BUILD_ARTIFACT,
                            repo_family=repo_family,
                            dep_root=dr,
                            runtime_key=r_rt_key,
                            input_fingerprint=ba_fp,
                            pm_configs_hash=test_cc["build_cfg_hash"],
                            lifecycle_scripts_hash=sha256_bytes(build_norm.encode("utf-8")),
                            local_deps_hash=sha256_bytes(b"cc_test"),
                            lockfile_packages=frozenset(),
                            install_cmd=tuple(build_cmds),
                            supports_incremental=False,
                            required_parent_ids=(dep_nid,),
                            pm_name=r_pm,
                            pm_version=r_pm_ver,
                            node_version=compiler_ver,
                            language=lang,
                            has_build_step=True,
                            target_subpath=".",
                            is_whole_tree=False,
                            commit=commit,
                            source_path=source_dir,
                            metadata={"root_def": r, "dep_node_id": dep_nid},
                        )
                    )
        plan = ProfilePlan(
            profile_id=str(profile.get("profile_id", f"{repo_family}@{commit[:8]}")),
            repo_family=repo_family,
            commit=commit,
            source_path=source_dir,
            ordered_node_ids=tuple(s.node_id for s in specs),
            node_version=compiler_ver,
            language=lang,
            package_manager=pm_name,
            package_manager_version=pm_ver,
            test_runner=str(profile.get("test_runner", "ctest")),
            whole_tree=cfg.use_whole_tree_view,
        )
        return plan, specs

    # --- Polyglot Branch C: JavaScript / TypeScript (default) ---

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
            rcmds = list(r.get("install_commands", []))
            icmds_wt, _ = _split_install_and_build_cmds(rcmds)
            mc = _parse_manifest_closure(source_dir, rd, ignore_scripts=_install_cmds_ignore_scripts(icmds_wt or rcmds))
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
            explicit_bcmds = list(r.get("build_commands", []))
            _, bcmds = _split_install_and_build_cmds(rcmds)
            if bcmds or explicit_bcmds:
                has_build = True
            all_cmds.extend(rcmds + explicit_bcmds)
            parts.append(f"{dr}|{mc['manifest_hash']}|{lock_sha}|{';'.join(rcmds + explicit_bcmds)}")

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
            raw_cmds = list(r.get("install_commands", ["npm install"]))
            install_cmds, split_build_cmds = _split_install_and_build_cmds(raw_cmds)
            if not install_cmds:
                install_cmds = raw_cmds
            build_cmds = split_build_cmds + list(r.get("build_commands", []))
            mc = _parse_manifest_closure(source_dir, rd, ignore_scripts=_install_cmds_ignore_scripts(install_cmds))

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
                supports_incremental=_cmd_supports_incremental(install_cmds, r_pm, cfg) and bool(mc.get("lifecycle_closed", True)),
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
                build_input_hash = _hash_tree_inputs(rd, include_paths=r.get("build_input_paths"))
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
