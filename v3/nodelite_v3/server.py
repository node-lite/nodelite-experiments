"""5-Backend Job-Isolated Concurrent Evaluation Server for NodeLite V3 (Rev. 4.1).

Implements Rev. 4 Section 1.2 (Item B) & Section 6.2 with hardened correctness:
  - Strict job-level isolation: dedicated `job_id`, `store_root`, `costdb.sqlite`,
    port, and private copy of read-only `pm_cache_snapshot`.
  - Uniform 5-backend support with job-private cold-start bounded LRU cache accounting:
      `docker`, `tarball_js`, `b7_p2_gdsf`, `p2_rg_w_gdsf`, `nodelite_v3`
  - Uniform scoring protocol shared identically across all 5 backends:
      1. Explicit `EvalStatus` enum:
         PASS | FAIL | PATCH_APPLY_ERR | INVALID_SCOPE_PATCH | BUILD_ERR |
         TEST_NOT_FOUND | TIMEOUT | INFRA_EXC
      2. Scope guard on `pred_patch`: rejects edits to dependency manifests/lockfiles
         as `INVALID_SCOPE_PATCH` (reward=0.0, bucketed separately from Valid Traj).
      3. Combined effective diff (`bug_patch` | `test_patch` | `pred_patch`) rebuild
         trigger inside rollout private writable workspace (`upperdir`).
      4. Strict non-skipped test execution & protected test ID verification:
         - Missing/empty `test_cmd` is rejected as `TEST_NOT_FOUND` (NEVER defaults to `true`)
         - Skipped/pending/TODO tests (e.g., TAP `# SKIP`) are excluded from executed count
           and NEVER satisfy `required_test_ids`
         - Executed non-skipped test count must meet `max(1, min_executed_tests, len(required_test_ids))`
      5. Single-Flight idempotent `rollout_id` deduplication across BOTH concurrent
         duplicates within the same `/batch/eval` call AND retries across calls.
  - Module-level Pydantic request models (no PEP 563 forward-ref issues with FastAPI/OpenAPI).
"""

import argparse
import concurrent.futures
import fnmatch
import os
import posixpath
import re
import shutil
import subprocess
import threading
import time
import uuid
from collections import OrderedDict
from dataclasses import asdict, dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set, Tuple, Union

from .config import NodeLiteConfig
from .engine import NodeLiteEngine
from .models import BudgetExceededError, ExecResult, TaskRequest
from .storage_meter import measure_dir_usage
from .telemetry import HostResourceMonitor


class EvalStatus(str, Enum):
    PASS = "PASS"
    FAIL = "FAIL"
    PATCH_APPLY_ERR = "PATCH_APPLY_ERR"
    INVALID_SCOPE_PATCH = "INVALID_SCOPE_PATCH"
    BUILD_ERR = "BUILD_ERR"
    TEST_NOT_FOUND = "TEST_NOT_FOUND"
    TIMEOUT = "TIMEOUT"
    INFRA_EXC = "INFRA_EXC"


VALID_TRAJ_STATUSES = frozenset({EvalStatus.PASS.value, EvalStatus.FAIL.value})

_DEPENDENCY_BASENAMES = frozenset(
    {
        "package.json",
        "package-lock.json",
        "npm-shrinkwrap.json",
        "pnpm-lock.yaml",
        "yarn.lock",
        "bun.lockb",
        "bun.lock",
        ".npmrc",
        ".yarnrc",
        ".yarnrc.yml",
        "pnpm-workspace.yaml",
        "pyproject.toml",
        "setup.cfg",
        "setup.py",
        "poetry.lock",
        "uv.lock",
        "pipfile",
        "pipfile.lock",
        "cmakelists.txt",
        "meson.build",
    }
)

_NON_BUILD_PREFIXES = ("test/", "tests/", "__tests__/", "docs/", "doc/", ".github/", ".vscode/")
_NON_BUILD_EXTS = frozenset({".md", ".rst", ".txt", ".png", ".jpg", ".jpeg", ".gif", ".svg", ".pdf"})


# Module-level Pydantic models so FastAPI resolves request bodies & /openapi.json cleanly
try:
    from pydantic import BaseModel as _PydanticBaseModel

    class WindowItemPayload(_PydanticBaseModel):
        task_id: str
        profile: Dict[str, Any]
        source_dir: str
        release_ts: float = 0.0

    class EvalItemPayload(_PydanticBaseModel):
        rollout_id: str
        task_id: str
        profile: Dict[str, Any]
        source_dir: str
        bug_patch: str = ""
        test_patch: str = ""
        pred_patch: str = ""
        test_cmd: str = ""
        regression_cmd: str = ""
        required_test_ids: List[str] = []
        min_executed_tests: int = 1
        test_count_regex: str = ""
        timeout_s: int = 180
        force_rebuild: bool = False

    class CreateReqPayload(_PydanticBaseModel):
        profile: Dict[str, Any]
        source_dir: str
        bug_patch: str = ""

    class ExecReqPayload(_PydanticBaseModel):
        sandbox_id: str
        cmd: str
        timeout: int = 120

    class CloseReqPayload(_PydanticBaseModel):
        sandbox_ids: List[str]

    _HAS_PYDANTIC = True
except ImportError:
    _HAS_PYDANTIC = False


def extract_patch_touched_files(patch_text: str) -> Set[str]:
    """Extract normalized repo-relative paths touched by a unified diff."""
    if not patch_text or not patch_text.strip():
        return set()
    touched: Set[str] = set()
    for line in patch_text.splitlines():
        if line.startswith("diff --git "):
            parts = line.split()
            if len(parts) >= 4:
                for raw in (parts[2], parts[3]):
                    norm = _norm_diff_path(raw)
                    if norm:
                        touched.add(norm)
        elif line.startswith("+++ ") or line.startswith("--- "):
            raw = line[4:].split("\t", 1)[0].strip()
            norm = _norm_diff_path(raw)
            if norm:
                touched.add(norm)
    return touched


def _norm_diff_path(raw: str) -> str:
    if not raw or raw == "/dev/null":
        return ""
    s = raw.strip().strip('"').replace("\\", "/")
    if s.startswith("a/") or s.startswith("b/"):
        s = s[2:]
    s = posixpath.normpath(s)
    if s in ("", ".", "/dev/null") or s.startswith(".."):
        return ""
    return s


def is_dependency_declaration_path(rel_path: str) -> bool:
    """Return True if modifying `rel_path` violates dependency-scope boundaries."""
    norm = _norm_diff_path(rel_path)
    if not norm:
        return False
    base = posixpath.basename(norm).lower()
    if base in _DEPENDENCY_BASENAMES:
        return True
    if (base.startswith("requirements") or base.startswith("constraints")) and base.endswith(".txt"):
        return True
    return False


def collect_profile_build_commands(profile: Dict[str, Any]) -> List[Tuple[str, str]]:
    """Return ordered list of `(dependency_root, cmd)` build commands for a profile."""
    cmds: List[Tuple[str, str]] = []
    for c in profile.get("rebuild_commands", []) or []:
        if str(c).strip():
            cmds.append((".", str(c).strip()))
    if cmds:
        return cmds
    for r in profile.get("roots", []) or []:
        dr = str(r.get("dependency_root", "."))
        for c in r.get("build_commands", []) or []:
            if str(c).strip():
                cmds.append((dr, str(c).strip()))
    return cmds


def should_rebuild_for_combined_diff(
    combined_files: Set[str],
    profile: Dict[str, Any],
    force_rebuild: bool = False,
) -> bool:
    """Decide whether the combined effective diff (`bug_patch | test_patch | pred_patch`) hits build inputs."""
    build_cmds = collect_profile_build_commands(profile)
    if not build_cmds:
        return False
    if force_rebuild:
        return True
    if not combined_files:
        return False

    explicit_globs: List[str] = []
    for g in profile.get("build_trigger_globs", []) or []:
        explicit_globs.append(str(g))
    for r in profile.get("roots", []) or []:
        for g in r.get("build_trigger_globs", []) or []:
            explicit_globs.append(str(g))
        for p in r.get("build_input_paths", []) or []:
            p_norm = str(p).rstrip("/")
            explicit_globs.append(p_norm)
            explicit_globs.append(f"{p_norm}/*")
            explicit_globs.append(f"{p_norm}/**")

    if explicit_globs:
        for f in combined_files:
            for g in explicit_globs:
                g_clean = g.rstrip("/")
                if fnmatch.fnmatch(f, g_clean) or f == g_clean or f.startswith(g_clean + "/"):
                    return True
                if g_clean.endswith("/**"):
                    prefix = g_clean[:-3].rstrip("/")
                    if f == prefix or f.startswith(prefix + "/"):
                        return True
        return False

    for f in combined_files:
        fl = f.lower()
        base = posixpath.basename(fl)
        if base.startswith("readme") or base.startswith("license") or base.startswith("changelog"):
            continue
        if any(fl.startswith(pref) for pref in _NON_BUILD_PREFIXES):
            continue
        _, ext = posixpath.splitext(fl)
        if ext in _NON_BUILD_EXTS:
            continue
        return True
    return False


_TAP_CASE_RE = re.compile(r"^\s*(ok|not ok)\s+(\d+)\s*(?:-\s*)?(.*)$")
_TAP_DIRECTIVE_RE = re.compile(r"#\s*(SKIP|TODO)\b", re.I)
_SKIP_LINE_RE = re.compile(
    r"(?:#\s*(?:SKIP|TODO)\b|\b(?:SKIPPED|PENDING|XFAIL|XFAILED)\b|^\s*[○↓\-]\s+|\[\s*SKIP(?:PED)?\s*\])",
    re.I,
)


def parse_test_outcomes(output: str, custom_regex: str = "") -> Dict[str, Any]:
    """Parse executed (non-skipped) test count and per-test outcomes across TAP, Mocha, Jest/Vitest, pytest, CTest."""
    if not output:
        return {
            "executed_count": 0,
            "skipped_count": 0,
            "is_tap": False,
            "tap_executed_names": [],
            "tap_skipped_names": [],
        }

    tap_executed_names: List[str] = []
    tap_skipped_names: List[str] = []
    tap_pass_summary: Optional[int] = None
    tap_fail_summary: Optional[int] = None
    tap_skip_summary: Optional[int] = None

    for ln in output.splitlines():
        m_case = _TAP_CASE_RE.match(ln)
        if m_case:
            desc = m_case.group(3).strip()
            if _TAP_DIRECTIVE_RE.search(desc):
                clean_name = re.sub(r"\s*#.*$", "", desc).strip()
                tap_skipped_names.append(clean_name or desc)
            else:
                clean_name = re.sub(r"\s*#.*$", "", desc).strip()
                tap_executed_names.append(clean_name or desc)
            continue
        m_p = re.match(r"^\s*#\s*pass\s+(\d+)\s*$", ln, re.I)
        if m_p:
            tap_pass_summary = int(m_p.group(1))
        m_f = re.match(r"^\s*#\s*fail\s+(\d+)\s*$", ln, re.I)
        if m_f:
            tap_fail_summary = int(m_f.group(1))
        m_s = re.match(r"^\s*#\s*(?:skipped|skip|todo)\s+(\d+)\s*$", ln, re.I)
        if m_s:
            tap_skip_summary = (tap_skip_summary or 0) + int(m_s.group(1))

    is_tap = bool(tap_executed_names or tap_skipped_names or tap_pass_summary is not None or tap_fail_summary is not None)
    if is_tap:
        if tap_pass_summary is not None or tap_fail_summary is not None:
            exec_cnt = (tap_pass_summary or 0) + (tap_fail_summary or 0)
        else:
            exec_cnt = len(tap_executed_names)
        skip_cnt = tap_skip_summary if tap_skip_summary is not None else len(tap_skipped_names)
        return {
            "executed_count": exec_cnt,
            "skipped_count": skip_cnt,
            "is_tap": True,
            "tap_executed_names": tap_executed_names,
            "tap_skipped_names": tap_skipped_names,
        }

    total = 0
    if custom_regex:
        m = re.search(custom_regex, output, re.M)
        if m:
            try:
                total = max(total, int(m.group(1)))
            except Exception:
                pass

    # Mocha / Vitest / Jest / pytest: sum ONLY actually executed passing/failing/error counts (never skipped/pending/total!)
    non_skip_hits = re.findall(r"\b(\d+)\s+(?:passing|failing|passed|failed|errors?)\b", output, re.I)
    if non_skip_hits:
        total = max(total, sum(int(x) for x in non_skip_hits))

    # CTest: "100% tests passed, 0 tests failed out of 12" (excluding Not Run)
    m_ctest = re.search(r"(\d+)\s+tests?\s+failed\s+out\s+of\s+(\d+)", output, re.I)
    if m_ctest:
        total = max(total, int(m_ctest.group(2)))

    # Django unittest: "Ran 26 tests in 0.032s" (minus skipped=N if present)
    m_dj = re.search(r"Ran\s+(\d+)\s+tests?\s+in\b", output)
    if m_dj:
        ran = int(m_dj.group(1))
        m_djskip = re.search(r"skipped\s*=\s*(\d+)", output)
        total = max(total, max(0, ran - (int(m_djskip.group(1)) if m_djskip else 0)))

    # Explicit custom harness marker: "EXECUTED_TESTS=4"
    m_exp = re.search(r"EXECUTED_TESTS\s*=\s*(\d+)", output)
    if m_exp:
        total = max(total, int(m_exp.group(1)))

    skip_hits = re.findall(r"\b(\d+)\s+(?:skipped|pending|todo|deselected)\b", output, re.I)
    skip_cnt = sum(int(x) for x in skip_hits) if skip_hits else 0

    return {
        "executed_count": total,
        "skipped_count": skip_cnt,
        "is_tap": False,
        "tap_executed_names": [],
        "tap_skipped_names": [],
    }


def parse_executed_test_count(output: str, custom_regex: str = "") -> int:
    """Return executed (non-skipped) test count."""
    return int(parse_test_outcomes(output, custom_regex=custom_regex)["executed_count"])


def verify_protected_tests(
    output: str,
    required_test_ids: List[str],
    min_executed_tests: int = 1,
    custom_regex: str = "",
) -> Tuple[bool, int, List[str]]:
    """Verify non-empty executed (non-skipped) test count and actual execution of every protected test ID."""
    parsed = parse_test_outcomes(output, custom_regex=custom_regex)
    executed = int(parsed["executed_count"])
    effective_min = max(1, int(min_executed_tests), len([t for t in required_test_ids if t]))
    missing_or_skipped: List[str] = []

    if parsed["is_tap"]:
        exec_names = parsed["tap_executed_names"]
        for tid in required_test_ids:
            if not tid:
                continue
            # Must match an actually executed (non-SKIP/non-TODO) TAP test case!
            if not any(tid in name for name in exec_names):
                missing_or_skipped.append(tid)
    else:
        lines = output.splitlines()
        for tid in required_test_ids:
            if not tid:
                continue
            matching_lines = [ln for ln in lines if tid in ln]
            non_skip_lines = [ln for ln in matching_lines if not _SKIP_LINE_RE.search(ln)]
            if not non_skip_lines:
                missing_or_skipped.append(tid)

    ok = (executed >= effective_min) and (len(missing_or_skipped) == 0)
    return ok, executed, missing_or_skipped


@dataclass
class ServerJobConfig:
    job_id: str
    backend: str  # docker | tarball_js | b7_p2_gdsf | p2_rg_w_gdsf | nodelite_v3
    store_root: Path
    budget_bytes: int
    fg_concurrency: int = 16
    pm_cache_snapshot: Optional[Path] = None
    backend_mode: str = "auto"  # auto | overlay_priv | overlay_bwrap | mock
    tarball_unpack_concurrency: int = 8
    port: int = 8443
    host: str = "0.0.0.0"


@dataclass
class EvalItemRequest:
    rollout_id: str
    task_id: str
    profile: Dict[str, Any]
    source_dir: str
    bug_patch: str = ""
    test_patch: str = ""
    pred_patch: str = ""
    test_cmd: str = ""
    regression_cmd: str = ""
    required_test_ids: List[str] = field(default_factory=list)
    min_executed_tests: int = 1
    test_count_regex: str = ""
    timeout_s: int = 180
    force_rebuild: bool = False


@dataclass
class EvalItemResult:
    rollout_id: str
    task_id: str
    backend: str
    status: str
    reward: float
    cache_hit: bool = False
    rebuilt: bool = False
    wait_ms: float = 0.0
    attach_ms: float = 0.0
    rebuild_ms: float = 0.0
    test_exec_ms: float = 0.0
    cleanup_ms: float = 0.0
    executed_tests: int = 0
    missing_protected_ids: List[str] = field(default_factory=list)
    touched_scope_violations: List[str] = field(default_factory=list)
    combined_touched_files: List[str] = field(default_factory=list)
    detail: str = ""
    stdout_tail: str = ""
    stderr_tail: str = ""
    deduplicated: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def _auto_detect_backend_mode() -> str:
    if os.name == "posix" and hasattr(os, "geteuid") and os.geteuid() == 0 and Path("/proc/mounts").exists():
        return "overlay_priv"
    if shutil.which("bwrap") is not None and Path("/proc/mounts").exists():
        r = subprocess.run(["bwrap", "--help"], capture_output=True, text=True)
        if "--overlay-src" in (r.stdout + r.stderr):
            return "overlay_bwrap"
    return "mock"


def _apply_patch_in_dir(ws: Path, patch_text: str) -> Tuple[bool, str]:
    if not patch_text or not patch_text.strip():
        return True, ""
    p = subprocess.run(
        ["git", "apply", "--whitespace=nowarn", "-"],
        input=patch_text,
        cwd=str(ws),
        text=True,
        capture_output=True,
    )
    if p.returncode == 0:
        return True, ""
    p2 = subprocess.run(
        ["patch", "-p1", "--batch", "--forward"],
        input=patch_text,
        cwd=str(ws),
        text=True,
        capture_output=True,
    )
    if p2.returncode == 0:
        return True, ""
    return False, (p.stderr or p2.stderr or "patch apply failed")[:600]


class JobEvalCoordinator:
    """Job-isolated concurrent evaluation coordinator powering all 5 backends identically."""

    SUPPORTED_BACKENDS = frozenset({"docker", "tarball_js", "b7_p2_gdsf", "p2_rg_w_gdsf", "nodelite_v3"})

    def __init__(
        self,
        job_cfg: ServerJobConfig,
        engine: Optional[NodeLiteEngine] = None,
        custom_builder: Optional[Callable[..., Any]] = None,
    ) -> None:
        if job_cfg.backend not in self.SUPPORTED_BACKENDS:
            raise ValueError(f"Unsupported backend {job_cfg.backend!r}; expected one of {sorted(self.SUPPORTED_BACKENDS)}")
        self.job_cfg = job_cfg
        self.job_cfg.store_root = Path(job_cfg.store_root)
        self.job_cfg.store_root.mkdir(parents=True, exist_ok=True)
        (self.job_cfg.store_root / "layers").mkdir(parents=True, exist_ok=True)
        (self.job_cfg.store_root / "staging").mkdir(parents=True, exist_ok=True)
        (self.job_cfg.store_root / "rollouts").mkdir(parents=True, exist_ok=True)

        # Copy read-only pm_cache_snapshot into job-private writable directory (strict isolation!)
        self.private_pm_cache = self.job_cfg.store_root / "pm_cache_priv"
        if job_cfg.pm_cache_snapshot is not None and Path(job_cfg.pm_cache_snapshot).is_dir():
            if not self.private_pm_cache.exists():
                shutil.copytree(job_cfg.pm_cache_snapshot, self.private_pm_cache, symlinks=True)

        self._backend_mode = (
            _auto_detect_backend_mode() if job_cfg.backend_mode == "auto" else job_cfg.backend_mode
        )
        self.engine: Optional[NodeLiteEngine] = engine
        if self.engine is None and job_cfg.backend in ("b7_p2_gdsf", "p2_rg_w_gdsf", "nodelite_v3"):
            preset_map = {
                "b7_p2_gdsf": "B7+P2+GDSF",
                "p2_rg_w_gdsf": "P2+RG+W-GDSF",
                "nodelite_v3": "NodeLite-V3",
            }
            nl_cfg = NodeLiteConfig.preset(
                preset_map[job_cfg.backend],
                store_root=self.job_cfg.store_root,
                cache_budget_bytes=self.job_cfg.budget_bytes,
                backend_mode=self._backend_mode,
                fg_concurrency=self.job_cfg.fg_concurrency,
                pm_cache_root=self.private_pm_cache if self.private_pm_cache.exists() else None,
            )
            self.engine = NodeLiteEngine(nl_cfg, custom_builder=custom_builder)

        # Job-private bounded LRU cache state for external backends (`tarball_js`, `docker`)
        self._ext_cache_lock = threading.Lock()
        self._ext_lru: "OrderedDict[str, Tuple[Any, int]]" = OrderedDict()  # profile_id -> (path_or_tag, alloc_bytes)
        self._ext_cached_bytes: int = 0
        self._ext_evictions: int = 0
        self._ext_evicted_bytes: int = 0

        self._tarball_sem = threading.Semaphore(max(1, int(job_cfg.tarball_unpack_concurrency)))
        self._dedup_lock = threading.Lock()
        self._results_by_rollout_id: Dict[str, EvalItemResult] = {}
        self._inflight_futures: Dict[str, concurrent.futures.Future] = {}
        self._status_counts: Dict[str, int] = {s.value: 0 for s in EvalStatus}
        self._executor = concurrent.futures.ThreadPoolExecutor(
            max_workers=max(1, int(job_cfg.fg_concurrency)),
            thread_name_prefix=f"eval-{job_cfg.job_id[:8]}",
        )

        if self.engine is not None:
            ledger_fn = lambda: (
                self.engine.rg.total_allocated_bytes() + self.engine.p2.ledger.total_reserved_bytes()
            )
        else:
            ledger_fn = lambda: self._ext_cached_bytes

        self.telemetry = HostResourceMonitor(
            store_root=self.job_cfg.store_root,
            ledger_bytes_fn=ledger_fn,
            track_docker_cgroup=(job_cfg.backend == "docker"),
        ).start()

    def register_window(self, items: List[Dict[str, Any]]) -> int:
        if self.engine is None:
            return len(items)
        tasks = []
        for it in items:
            plan = self.engine.resolve_profile(it["profile"], Path(it["source_dir"]))
            tasks.append(TaskRequest(task_id=it["task_id"], plan=plan, release_ts=float(it.get("release_ts", 0.0))))
        self.engine.register_window(tasks)
        return len(tasks)

    def _execute_item_uncached(self, req: EvalItemRequest) -> EvalItemResult:
        # 1. Uniform patch scope check on pred_patch (before allocating sandbox)
        pred_files = extract_patch_touched_files(req.pred_patch)
        violations = sorted(f for f in pred_files if is_dependency_declaration_path(f))
        bug_files = extract_patch_touched_files(req.bug_patch)
        test_files = extract_patch_touched_files(req.test_patch)
        combined = sorted(bug_files | test_files | pred_files)
        if violations:
            return EvalItemResult(
                rollout_id=req.rollout_id,
                task_id=req.task_id,
                backend=self.job_cfg.backend,
                status=EvalStatus.INVALID_SCOPE_PATCH.value,
                reward=0.0,
                touched_scope_violations=violations,
                combined_touched_files=combined,
                detail=f"pred_patch modified disallowed dependency files: {violations}",
            )

        # 2. Reject missing/empty test_cmd immediately (NEVER default to `true`!)
        effective_test_cmd = (req.test_cmd or str(req.profile.get("test_cmd") or "")).strip()
        if not effective_test_cmd:
            return EvalItemResult(
                rollout_id=req.rollout_id,
                task_id=req.task_id,
                backend=self.job_cfg.backend,
                status=EvalStatus.TEST_NOT_FOUND.value,
                reward=0.0,
                combined_touched_files=combined,
                detail="missing test_cmd: refusing to award score without an executable test command",
            )

        need_rebuild = should_rebuild_for_combined_diff(set(combined), req.profile, force_rebuild=req.force_rebuild)
        build_cmds = collect_profile_build_commands(req.profile) if need_rebuild else []

        if self.engine is not None:
            return self._eval_via_nodelite(req, effective_test_cmd, combined, build_cmds)
        elif self.job_cfg.backend == "tarball_js":
            return self._eval_via_tarball_js(req, effective_test_cmd, combined, build_cmds)
        else:
            return self._eval_via_docker(req, effective_test_cmd, combined, build_cmds)

    def _submit_single_flight(self, req: EvalItemRequest) -> Tuple[concurrent.futures.Future, bool]:
        """Return `(future, is_duplicate)` ensuring concurrent identical rollout_ids execute ONCE."""
        with self._dedup_lock:
            cached = self._results_by_rollout_id.get(req.rollout_id)
            if cached is not None:
                fut: concurrent.futures.Future = concurrent.futures.Future()
                dup = EvalItemResult(**cached.to_dict())
                dup.deduplicated = True
                fut.set_result(dup)
                return fut, True
            inflight = self._inflight_futures.get(req.rollout_id)
            if inflight is not None:
                return inflight, True

            def _run_and_commit() -> EvalItemResult:
                try:
                    res = self._execute_item_uncached(req)
                    with self._dedup_lock:
                        self._results_by_rollout_id[req.rollout_id] = res
                        self._status_counts[res.status] = self._status_counts.get(res.status, 0) + 1
                    return res
                finally:
                    with self._dedup_lock:
                        self._inflight_futures.pop(req.rollout_id, None)

            new_fut = self._executor.submit(_run_and_commit)
            self._inflight_futures[req.rollout_id] = new_fut
            return new_fut, False

    def evaluate_item(self, req: EvalItemRequest) -> EvalItemResult:
        fut, is_dup = self._submit_single_flight(req)
        res = fut.result()
        if is_dup:
            dup = EvalItemResult(**res.to_dict())
            dup.deduplicated = True
            return dup
        return res

    def _run_scoring_protocol(
        self,
        req: EvalItemRequest,
        effective_test_cmd: str,
        exec_cmd_fn: Callable[[str, int], ExecResult],
        ws_dir: Optional[Path],
        combined: List[str],
        build_cmds: List[Tuple[str, str]],
        cache_hit: bool,
        wait_ms: float,
        attach_ms: float,
    ) -> EvalItemResult:
        if ws_dir is not None:
            for label, patch_txt in (("test_patch", req.test_patch), ("pred_patch", req.pred_patch)):
                ok, err = _apply_patch_in_dir(ws_dir, patch_txt)
                if not ok:
                    return EvalItemResult(
                        rollout_id=req.rollout_id,
                        task_id=req.task_id,
                        backend=self.job_cfg.backend,
                        status=EvalStatus.PATCH_APPLY_ERR.value,
                        reward=0.0,
                        cache_hit=cache_hit,
                        wait_ms=round(wait_ms, 2),
                        attach_ms=round(attach_ms, 2),
                        combined_touched_files=combined,
                        detail=f"{label} apply failed: {err}",
                    )

        rebuild_ms = 0.0
        rebuilt = False
        try:
            for dep_root, bcmd in build_cmds:
                cmd = bcmd if dep_root in (".", "") else f"cd {dep_root} && {bcmd}"
                er_b = exec_cmd_fn(cmd, req.timeout_s)
                rebuild_ms += er_b.wall_ms
                if er_b.rc != 0:
                    return EvalItemResult(
                        rollout_id=req.rollout_id,
                        task_id=req.task_id,
                        backend=self.job_cfg.backend,
                        status=EvalStatus.BUILD_ERR.value,
                        reward=0.0,
                        cache_hit=cache_hit,
                        rebuilt=True,
                        wait_ms=round(wait_ms, 2),
                        attach_ms=round(attach_ms, 2),
                        rebuild_ms=round(rebuild_ms, 2),
                        test_exec_ms=round(rebuild_ms, 2),
                        combined_touched_files=combined,
                        detail=f"rebuild failed (rc={er_b.rc}): {cmd}",
                        stdout_tail=er_b.stdout[-800:],
                        stderr_tail=er_b.stderr[-800:],
                    )
                rebuilt = True

            er_t = exec_cmd_fn(effective_test_cmd, req.timeout_s)
            total_exec_ms = rebuild_ms + er_t.wall_ms
            combined_out = (er_t.stdout or "") + "\n" + (er_t.stderr or "")

            ok_prot, n_exec, missing_ids = verify_protected_tests(
                combined_out,
                req.required_test_ids,
                min_executed_tests=max(1, req.min_executed_tests),
                custom_regex=req.test_count_regex,
            )
            if not ok_prot:
                return EvalItemResult(
                    rollout_id=req.rollout_id,
                    task_id=req.task_id,
                    backend=self.job_cfg.backend,
                    status=EvalStatus.TEST_NOT_FOUND.value,
                    reward=0.0,
                    cache_hit=cache_hit,
                    rebuilt=rebuilt,
                    wait_ms=round(wait_ms, 2),
                    attach_ms=round(attach_ms, 2),
                    rebuild_ms=round(rebuild_ms, 2),
                    test_exec_ms=round(total_exec_ms, 2),
                    executed_tests=n_exec,
                    missing_protected_ids=missing_ids,
                    combined_touched_files=combined,
                    detail=f"protected test verification failed: executed_non_skipped={n_exec}, missing_or_skipped={missing_ids}",
                    stdout_tail=er_t.stdout[-800:],
                    stderr_tail=er_t.stderr[-800:],
                )

            if er_t.rc != 0:
                return EvalItemResult(
                    rollout_id=req.rollout_id,
                    task_id=req.task_id,
                    backend=self.job_cfg.backend,
                    status=EvalStatus.FAIL.value,
                    reward=0.0,
                    cache_hit=cache_hit,
                    rebuilt=rebuilt,
                    wait_ms=round(wait_ms, 2),
                    attach_ms=round(attach_ms, 2),
                    rebuild_ms=round(rebuild_ms, 2),
                    test_exec_ms=round(total_exec_ms, 2),
                    executed_tests=n_exec,
                    combined_touched_files=combined,
                    stdout_tail=er_t.stdout[-800:],
                    stderr_tail=er_t.stderr[-800:],
                )

            if req.regression_cmd:
                er_r = exec_cmd_fn(req.regression_cmd, req.timeout_s)
                total_exec_ms += er_r.wall_ms
                if er_r.rc != 0:
                    return EvalItemResult(
                        rollout_id=req.rollout_id,
                        task_id=req.task_id,
                        backend=self.job_cfg.backend,
                        status=EvalStatus.FAIL.value,
                        reward=0.0,
                        cache_hit=cache_hit,
                        rebuilt=rebuilt,
                        wait_ms=round(wait_ms, 2),
                        attach_ms=round(attach_ms, 2),
                        rebuild_ms=round(rebuild_ms, 2),
                        test_exec_ms=round(total_exec_ms, 2),
                        executed_tests=n_exec,
                        combined_touched_files=combined,
                        detail=f"regression test failed (rc={er_r.rc})",
                        stdout_tail=er_r.stdout[-800:],
                        stderr_tail=er_r.stderr[-800:],
                    )

            return EvalItemResult(
                rollout_id=req.rollout_id,
                task_id=req.task_id,
                backend=self.job_cfg.backend,
                status=EvalStatus.PASS.value,
                reward=1.0,
                cache_hit=cache_hit,
                rebuilt=rebuilt,
                wait_ms=round(wait_ms, 2),
                attach_ms=round(attach_ms, 2),
                rebuild_ms=round(rebuild_ms, 2),
                test_exec_ms=round(total_exec_ms, 2),
                executed_tests=n_exec,
                combined_touched_files=combined,
                stdout_tail=er_t.stdout[-800:],
                stderr_tail=er_t.stderr[-800:],
            )
        except subprocess.TimeoutExpired as exc:
            return EvalItemResult(
                rollout_id=req.rollout_id,
                task_id=req.task_id,
                backend=self.job_cfg.backend,
                status=EvalStatus.TIMEOUT.value,
                reward=0.0,
                cache_hit=cache_hit,
                rebuilt=rebuilt,
                wait_ms=round(wait_ms, 2),
                attach_ms=round(attach_ms, 2),
                rebuild_ms=round(rebuild_ms, 2),
                combined_touched_files=combined,
                detail=f"command timeout after {req.timeout_s}s: {exc}",
            )
        except Exception as exc:
            return EvalItemResult(
                rollout_id=req.rollout_id,
                task_id=req.task_id,
                backend=self.job_cfg.backend,
                status=EvalStatus.INFRA_EXC.value,
                reward=0.0,
                cache_hit=cache_hit,
                rebuilt=rebuilt,
                wait_ms=round(wait_ms, 2),
                attach_ms=round(attach_ms, 2),
                rebuild_ms=round(rebuild_ms, 2),
                combined_touched_files=combined,
                detail=f"{type(exc).__name__}: {exc}",
            )

    def _eval_via_nodelite(
        self,
        req: EvalItemRequest,
        effective_test_cmd: str,
        combined: List[str],
        build_cmds: List[Tuple[str, str]],
    ) -> EvalItemResult:
        assert self.engine is not None
        handle = None
        try:
            plan = self.engine.resolve_profile(req.profile, Path(req.source_dir))
            handle, hit, wait_ms = self.engine.acquire_sandbox(plan, bug_patch=req.bug_patch)
            res = self._run_scoring_protocol(
                req=req,
                effective_test_cmd=effective_test_cmd,
                exec_cmd_fn=lambda cmd, to: self.engine.exec_in_sandbox(handle, cmd, timeout=to),  # type: ignore[union-attr]
                ws_dir=handle.workspace_dir,
                combined=combined,
                build_cmds=build_cmds,
                cache_hit=hit,
                wait_ms=wait_ms,
                attach_ms=handle.attach_ms,
            )
            return res
        except BudgetExceededError as exc:
            return EvalItemResult(
                rollout_id=req.rollout_id,
                task_id=req.task_id,
                backend=self.job_cfg.backend,
                status=EvalStatus.INFRA_EXC.value,
                reward=0.0,
                combined_touched_files=combined,
                detail=f"BudgetExceededError: {exc}",
            )
        except Exception as exc:
            return EvalItemResult(
                rollout_id=req.rollout_id,
                task_id=req.task_id,
                backend=self.job_cfg.backend,
                status=EvalStatus.INFRA_EXC.value,
                reward=0.0,
                combined_touched_files=combined,
                detail=f"{type(exc).__name__}: {exc}",
            )
        finally:
            if handle is not None:
                c_ms = self.engine.release_sandbox(handle.sandbox_id)
                if "res" in locals():
                    res.cleanup_ms = round(c_ms, 2)

    def _acquire_tarball_cold_lru(self, req: EvalItemRequest) -> Tuple[Optional[Path], bool, float]:
        """Job-private cold-start bounded LRU cache for `tarball_js`.

        - Starts empty per job (first access to any profile is ALWAYS `cache_hit = False`).
        - Admits a private copy into `store_root/layers/` iff `alloc_bytes <= budget_bytes`
          (evicting LRU entries first so `cached_bytes <= budget_bytes` strictly holds).
        - Oversize tarballs (`alloc_bytes > budget_bytes`) are NEVER admitted and ALWAYS
          charged as `cache_hit = False` (uncached stream extract).
        """
        t0 = time.perf_counter()
        pid = str(req.profile.get("profile_id") or req.task_id)
        with self._ext_cache_lock:
            entry = self._ext_lru.get(pid)
            if entry is not None and Path(entry[0]).is_file():
                self._ext_lru.move_to_end(pid)
                return Path(entry[0]), True, (time.perf_counter() - t0) * 1000.0

        # Cold miss: check provided tarball or build fresh tarball into staging
        ext_tar = req.profile.get("tarball_path")
        src_tar: Optional[Path] = Path(ext_tar) if (ext_tar and Path(ext_tar).is_file()) else None
        if src_tar is None:
            return None, False, (time.perf_counter() - t0) * 1000.0

        alloc = measure_dir_usage(src_tar).allocated_bytes
        if alloc <= self.job_cfg.budget_bytes:
            dst_tar = self.job_cfg.store_root / "layers" / f"{re.sub(r'[^A-Za-z0-9_.-]+', '_', pid)}_{uuid.uuid4().hex[:6]}.tar"
            shutil.copy2(src_tar, dst_tar)
            real_alloc = measure_dir_usage(dst_tar).allocated_bytes
            with self._ext_cache_lock:
                if real_alloc <= self.job_cfg.budget_bytes:
                    while self._ext_cached_bytes + real_alloc > self.job_cfg.budget_bytes and self._ext_lru:
                        _, (old_p, old_b) = self._ext_lru.popitem(last=False)
                        Path(old_p).unlink(missing_ok=True)
                        self._ext_cached_bytes -= old_b
                        self._ext_evictions += 1
                        self._ext_evicted_bytes += old_b
                    if pid in self._ext_lru:
                        old_p, old_b = self._ext_lru.pop(pid)
                        Path(old_p).unlink(missing_ok=True)
                        self._ext_cached_bytes -= old_b
                    self._ext_lru[pid] = (dst_tar, real_alloc)
                    self._ext_cached_bytes += real_alloc
                    return dst_tar, False, (time.perf_counter() - t0) * 1000.0
            dst_tar.unlink(missing_ok=True)

        # Oversize tarball (> budget_bytes): do NOT admit into cache; stream uncached as a miss!
        return src_tar, False, (time.perf_counter() - t0) * 1000.0

    def _eval_via_tarball_js(
        self,
        req: EvalItemRequest,
        effective_test_cmd: str,
        combined: List[str],
        build_cmds: List[Tuple[str, str]],
    ) -> EvalItemResult:
        """Tarball-JS runner with job-private cold-start LRU budget + bounded unpack semaphore."""
        rdir = self.job_cfg.store_root / "rollouts" / f"tb-{uuid.uuid4().hex[:10]}"
        ws = rdir / "ws"
        home = rdir / "home"
        home.mkdir(parents=True, exist_ok=True)
        try:
            tar_path, cache_hit, wait_ms = self._acquire_tarball_cold_lru(req)
            at0 = time.perf_counter()
            with self._tarball_sem:
                if tar_path is not None and tar_path.is_file():
                    ws.mkdir(parents=True, exist_ok=True)
                    p = subprocess.run(["tar", "-xf", str(tar_path), "-C", str(ws)], capture_output=True, text=True)
                    if p.returncode != 0:
                        raise RuntimeError(f"tar extract failed: {p.stderr[:400]}")
                else:
                    shutil.copytree(Path(req.source_dir), ws, symlinks=True)
            if req.bug_patch:
                ok, err = _apply_patch_in_dir(ws, req.bug_patch)
                if not ok:
                    raise RuntimeError(f"bug_patch apply failed: {err}")
            attach_ms = (time.perf_counter() - at0) * 1000.0

            def _exec(cmd: str, to: int) -> ExecResult:
                et0 = time.perf_counter()
                env = dict(os.environ)
                env.update({"TZ": "UTC", "LC_ALL": "C.UTF-8", "CI": "1", "NO_COLOR": "1", "HOME": str(home)})
                p = subprocess.run(["sh", "-c", cmd], cwd=str(ws), env=env, capture_output=True, text=True, timeout=to)
                return ExecResult(rc=p.returncode, stdout=p.stdout, stderr=p.stderr, wall_ms=(time.perf_counter() - et0) * 1000.0)

            res = self._run_scoring_protocol(
                req=req,
                effective_test_cmd=effective_test_cmd,
                exec_cmd_fn=_exec,
                ws_dir=ws,
                combined=combined,
                build_cmds=build_cmds,
                cache_hit=cache_hit,
                wait_ms=wait_ms,
                attach_ms=attach_ms,
            )
            return res
        except Exception as exc:
            return EvalItemResult(
                rollout_id=req.rollout_id,
                task_id=req.task_id,
                backend=self.job_cfg.backend,
                status=EvalStatus.INFRA_EXC.value,
                reward=0.0,
                cache_hit=False,
                combined_touched_files=combined,
                detail=f"{type(exc).__name__}: {exc}",
            )
        finally:
            ct0 = time.perf_counter()
            shutil.rmtree(rdir, ignore_errors=True)
            if "res" in locals():
                res.cleanup_ms = round((time.perf_counter() - ct0) * 1000.0, 2)

    def _eval_via_docker(
        self,
        req: EvalItemRequest,
        effective_test_cmd: str,
        combined: List[str],
        build_cmds: List[Tuple[str, str]],
    ) -> EvalItemResult:
        """Docker baseline runner with job-private cold-start LRU admission/eviction tracking."""
        image = str(req.profile.get("docker_image", "")).strip()
        if not image:
            return EvalItemResult(
                rollout_id=req.rollout_id,
                task_id=req.task_id,
                backend="docker",
                status=EvalStatus.INFRA_EXC.value,
                reward=0.0,
                cache_hit=False,
                combined_touched_files=combined,
                detail="profile missing `docker_image` for docker backend",
            )
        pid = str(req.profile.get("profile_id") or image)
        wt0 = time.perf_counter()
        cache_hit = False
        with self._ext_cache_lock:
            if pid in self._ext_lru:
                self._ext_lru.move_to_end(pid)
                cache_hit = True
        if not cache_hit:
            r_sz = subprocess.run(["docker", "image", "inspect", image, "--format", "{{.Size}}"], capture_output=True, text=True)
            img_sz = int(r_sz.stdout.strip()) if (r_sz.returncode == 0 and r_sz.stdout.strip().isdigit()) else 0
            if img_sz > 0 and img_sz <= self.job_cfg.budget_bytes:
                with self._ext_cache_lock:
                    while self._ext_cached_bytes + img_sz > self.job_cfg.budget_bytes and self._ext_lru:
                        _, (old_tag, old_b) = self._ext_lru.popitem(last=False)
                        if str(old_tag).startswith("nlv3-"):
                            subprocess.run(["docker", "rmi", "-f", str(old_tag)], capture_output=True)
                        self._ext_cached_bytes -= old_b
                        self._ext_evictions += 1
                        self._ext_evicted_bytes += old_b
                    self._ext_lru[pid] = (image, img_sz)
                    self._ext_cached_bytes += img_sz
        wait_ms = (time.perf_counter() - wt0) * 1000.0

        t0 = time.perf_counter()
        cname = f"nlv3-ev-{re.sub(r'[^a-z0-9]+', '-', self.job_cfg.job_id.lower()).strip('-')[:8]}-{uuid.uuid4().hex[:8]}"
        workdir = str(req.profile.get("docker_workdir", "/workspace"))
        rdir = self.job_cfg.store_root / "rollouts" / cname
        rdir.mkdir(parents=True, exist_ok=True)
        try:
            p_start = subprocess.run(
                ["docker", "run", "-d", "--name", cname, "-w", workdir, image, "sleep", str(max(600, req.timeout_s * 3))],
                capture_output=True,
                text=True,
                timeout=120,
            )
            if p_start.returncode != 0:
                raise RuntimeError(f"docker run failed: {p_start.stderr[:400]}")
            attach_ms = (time.perf_counter() - t0) * 1000.0

            def _dexec(cmd: str, to: int) -> ExecResult:
                et0 = time.perf_counter()
                p = subprocess.run(
                    [
                        "docker", "exec",
                        "-e", "TZ=UTC", "-e", "LC_ALL=C.UTF-8", "-e", "CI=1", "-e", "NO_COLOR=1",
                        cname, "sh", "-c", cmd,
                    ],
                    capture_output=True,
                    text=True,
                    timeout=to,
                )
                return ExecResult(rc=p.returncode, stdout=p.stdout, stderr=p.stderr, wall_ms=(time.perf_counter() - et0) * 1000.0)

            for label, patch_txt in (("bug_patch", req.bug_patch), ("test_patch", req.test_patch), ("pred_patch", req.pred_patch)):
                if patch_txt and patch_txt.strip():
                    pf = rdir / f"{label}.diff"
                    pf.write_text(patch_txt, encoding="utf-8")
                    subprocess.run(["docker", "cp", str(pf), f"{cname}:/tmp/{label}.diff"], check=True, capture_output=True)
                    er_p = _dexec(f"git apply --whitespace=nowarn /tmp/{label}.diff || patch -p1 --batch --forward < /tmp/{label}.diff", 60)
                    if er_p.rc != 0:
                        return EvalItemResult(
                            rollout_id=req.rollout_id,
                            task_id=req.task_id,
                            backend="docker",
                            status=EvalStatus.PATCH_APPLY_ERR.value,
                            reward=0.0,
                            cache_hit=cache_hit,
                            wait_ms=round(wait_ms, 2),
                            attach_ms=round(attach_ms, 2),
                            combined_touched_files=combined,
                            detail=f"docker {label} apply failed: {er_p.stderr[:400]}",
                        )

            res = self._run_scoring_protocol(
                req=req,
                effective_test_cmd=effective_test_cmd,
                exec_cmd_fn=_dexec,
                ws_dir=None,
                combined=combined,
                build_cmds=build_cmds,
                cache_hit=cache_hit,
                wait_ms=wait_ms,
                attach_ms=attach_ms,
            )
            return res
        except Exception as exc:
            return EvalItemResult(
                rollout_id=req.rollout_id,
                task_id=req.task_id,
                backend="docker",
                status=EvalStatus.INFRA_EXC.value,
                reward=0.0,
                cache_hit=cache_hit,
                wait_ms=round(wait_ms, 2),
                combined_touched_files=combined,
                detail=f"{type(exc).__name__}: {exc}",
            )
        finally:
            ct0 = time.perf_counter()
            subprocess.run(["docker", "rm", "-f", cname], capture_output=True)
            shutil.rmtree(rdir, ignore_errors=True)
            if "res" in locals():
                res.cleanup_ms = round((time.perf_counter() - ct0) * 1000.0, 2)

    def evaluate_batch(self, items: List[EvalItemRequest]) -> Dict[str, Any]:
        t0 = time.perf_counter()
        submissions: List[Tuple[concurrent.futures.Future, bool]] = [
            self._submit_single_flight(it) for it in items
        ]
        results: List[EvalItemResult] = []
        for fut, is_dup in submissions:
            res = fut.result()
            if is_dup:
                dup = EvalItemResult(**res.to_dict())
                dup.deduplicated = True
                results.append(dup)
            else:
                results.append(res)
        batch_wall_s = time.perf_counter() - t0
        self.telemetry.record_disk_snapshot()

        # Count unique non-deduplicated trajectories so duplicate rollout_ids NEVER inflate Valid Traj!
        status_bucket: Dict[str, int] = {}
        valid_traj = 0
        for r in results:
            if r.deduplicated:
                continue
            status_bucket[r.status] = status_bucket.get(r.status, 0) + 1
            if r.status in VALID_TRAJ_STATUSES:
                valid_traj += 1
        env_prep_s = sum((r.wait_ms + r.attach_ms) for r in results if not r.deduplicated) / 1000.0
        return {
            "job_id": self.job_cfg.job_id,
            "backend": self.job_cfg.backend,
            "batch_wall_s": round(batch_wall_s, 4),
            "sum_env_prepare_s": round(env_prep_s, 4),
            "valid_traj_count": valid_traj,
            "unique_items_in_batch": sum(1 for r in results if not r.deduplicated),
            "status_counts": status_bucket,
            "results": [r.to_dict() for r in results],
        }

    def metrics_snapshot(self) -> Dict[str, Any]:
        self.telemetry.record_disk_snapshot()
        with self._dedup_lock:
            status_counts = dict(self._status_counts)
            total_unique = len(self._results_by_rollout_id)
        out: Dict[str, Any] = {
            "job_id": self.job_cfg.job_id,
            "backend": self.job_cfg.backend,
            "budget_bytes": self.job_cfg.budget_bytes,
            "fg_concurrency": self.job_cfg.fg_concurrency,
            "unique_rollouts_evaluated": total_unique,
            "valid_traj_total": sum(status_counts.get(s, 0) for s in VALID_TRAJ_STATUSES),
            "status_counts": status_counts,
            "host_telemetry": self.telemetry.summary(),
        }
        if self.engine is not None:
            out["engine"] = {
                "allocated_bytes": self.engine.rg.total_allocated_bytes(),
                "reserved_bytes": self.engine.p2.ledger.total_reserved_bytes(),
                "active_pins": self.engine.rg.total_active_pins(),
                "p2_metrics": dict(self.engine.p2.metrics),
                "ledger_lock_wait_s": round(self.engine.p2.ledger.lock_wait_s, 6),
                "costdb_sim_calls": self.engine.costdb.sim_calls,
                "costdb_sim_total_s": round(self.engine.costdb.sim_total_s, 6),
            }
        else:
            with self._ext_cache_lock:
                out["external_cache"] = {
                    "cached_bytes": self._ext_cached_bytes,
                    "entries": len(self._ext_lru),
                    "evictions": self._ext_evictions,
                    "evicted_bytes": self._ext_evicted_bytes,
                }
        return out

    def close(self) -> None:
        self._executor.shutdown(wait=True)
        self.telemetry.stop()
        if self.engine is not None:
            self.engine.close()


def create_app(coordinator_or_engine: Union[JobEvalCoordinator, NodeLiteEngine]):
    """Create a FastAPI app exposing /health, /window/register, /batch/eval, /metrics, and legacy /batch/*."""
    from fastapi import FastAPI, HTTPException

    if not _HAS_PYDANTIC:
        raise RuntimeError("pydantic is required for create_app()")

    if isinstance(coordinator_or_engine, NodeLiteEngine):
        eng = coordinator_or_engine
        coord = JobEvalCoordinator(
            ServerJobConfig(
                job_id="legacy-engine",
                backend="nodelite_v3",
                store_root=eng.cfg.store_root,
                budget_bytes=eng.cfg.cache_budget_bytes,
                fg_concurrency=eng.cfg.fg_concurrency,
                backend_mode=eng.cfg.backend_mode,
            ),
            engine=eng,
        )
    else:
        coord = coordinator_or_engine
        eng = coord.engine

    app = FastAPI(title=f"NodeLite V3 Execution Server ({coord.job_cfg.job_id})")

    @app.get("/health")
    def health():
        out: Dict[str, Any] = {
            "status": "ok",
            "job_id": coord.job_cfg.job_id,
            "backend": coord.job_cfg.backend,
            "budget_bytes": coord.job_cfg.budget_bytes,
            "fg_concurrency": coord.job_cfg.fg_concurrency,
        }
        if eng is not None:
            out.update(
                {
                    "allocated_bytes": eng.rg.total_allocated_bytes(),
                    "reserved_bytes": eng.p2.ledger.total_reserved_bytes(),
                    "active_pins": eng.rg.total_active_pins(),
                    "metrics": eng.p2.metrics,
                }
            )
        return out

    @app.get("/metrics")
    def metrics():
        return coord.metrics_snapshot()

    @app.post("/window/register")
    def register_window(items: List[WindowItemPayload]):
        n = coord.register_window([it.model_dump() for it in items])
        return {"registered": n}

    @app.post("/batch/eval")
    def batch_eval(items: List[EvalItemPayload]):
        reqs = [EvalItemRequest(**it.model_dump()) for it in items]
        return coord.evaluate_batch(reqs)

    @app.post("/batch/create")
    def batch_create(reqs: List[CreateReqPayload]):
        if eng is None:
            raise HTTPException(status_code=400, detail="/batch/create requires a NodeLite engine backend")
        out = []
        for r in reqs:
            plan = eng.resolve_profile(r.profile, Path(r.source_dir))
            handle, hit, wait_ms = eng.acquire_sandbox(plan, bug_patch=r.bug_patch)
            out.append({"sandbox_id": handle.sandbox_id, "cache_hit": hit, "wait_ms": round(wait_ms, 2)})
        return {"sandboxes": out}

    @app.post("/batch/exec")
    def batch_exec(reqs: List[ExecReqPayload]):
        if eng is None:
            raise HTTPException(status_code=400, detail="/batch/exec requires a NodeLite engine backend")
        out = []
        for r in reqs:
            handle = eng._active_sandboxes.get(r.sandbox_id)
            if handle is None:
                raise HTTPException(status_code=404, detail=f"Unknown sandbox_id: {r.sandbox_id}")
            er = eng.exec_in_sandbox(handle, r.cmd, timeout=r.timeout)
            out.append({"sandbox_id": r.sandbox_id, "rc": er.rc, "stdout": er.stdout, "stderr": er.stderr, "wall_ms": round(er.wall_ms, 2)})
        return {"results": out}

    @app.post("/batch/close")
    def batch_close(req: CloseReqPayload):
        if eng is None:
            raise HTTPException(status_code=400, detail="/batch/close requires a NodeLite engine backend")
        closed = []
        for sid in req.sandbox_ids:
            ms = eng.release_sandbox(sid)
            closed.append({"sandbox_id": sid, "cleanup_ms": round(ms, 2)})
        return {"closed": closed}

    return app


def main(argv: Optional[List[str]] = None) -> None:
    ap = argparse.ArgumentParser(description="NodeLite V3 5-Backend Job-Isolated Concurrent Eval Server")
    ap.add_argument("--job-id", required=True)
    ap.add_argument("--port", type=int, default=8443)
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--store-root", required=True)
    ap.add_argument(
        "--backend",
        required=True,
        choices=sorted(JobEvalCoordinator.SUPPORTED_BACKENDS),
    )
    ap.add_argument("--budget-bytes", type=int, required=True)
    ap.add_argument("--fg-concurrency", type=int, default=16)
    ap.add_argument("--pm-cache-snapshot", default=None)
    ap.add_argument("--backend-mode", default="auto", choices=["auto", "overlay_priv", "overlay_bwrap", "mock"])
    ap.add_argument("--tarball-unpack-concurrency", type=int, default=8)
    ap.add_argument("--ssl-certfile", default=None)
    ap.add_argument("--ssl-keyfile", default=None)
    args = ap.parse_args(argv)

    cfg = ServerJobConfig(
        job_id=args.job_id,
        backend=args.backend,
        store_root=Path(args.store_root),
        budget_bytes=args.budget_bytes,
        fg_concurrency=args.fg_concurrency,
        pm_cache_snapshot=Path(args.pm_cache_snapshot) if args.pm_cache_snapshot else None,
        backend_mode=args.backend_mode,
        tarball_unpack_concurrency=args.tarball_unpack_concurrency,
        port=args.port,
        host=args.host,
    )
    coord = JobEvalCoordinator(cfg)
    app = create_app(coord)
    import uvicorn

    try:
        uvicorn.run(
            app,
            host=args.host,
            port=args.port,
            ssl_certfile=args.ssl_certfile,
            ssl_keyfile=args.ssl_keyfile,
        )
    finally:
        coord.close()


if __name__ == "__main__":
    main()
