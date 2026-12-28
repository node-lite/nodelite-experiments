"""Host, Three-Tier Disk, Docker Cgroup, and NVML GPU Telemetry for NodeLite V3 (Rev. 4).

Strictly separates measurement scopes (Rev. 4 Section 1.2 & Section 6.2):
  1. Process-tree CPU time (`cpu_user_s`, `cpu_sys_s`) and Peak RSS (`peak_rss_mib`)
  2. Process-level I/O (`proc_read_bytes`, `proc_write_bytes`, `proc_rchar_bytes`, `proc_wchar_bytes`)
     from `/proc/<pid>/io` — never attributes host-wide `/proc/net/dev` to a single run.
  3. Optional Docker daemon cgroup v2 attribution (`docker_cgroup_cpu_s`, `docker_cgroup_io_read_bytes`,
     `docker_cgroup_io_write_bytes`) clearly separated from local driver process counters.
  4. Three strictly separated physical disk peak tiers (using shared-inode `st_blocks * 512`):
     - `peak_ledger_committed_bytes`:  max_t(ready + reserved)
     - `peak_store_plus_staging_bytes`: max_t(layers + layers_extra + staging)
       (EXPLICITLY excludes `rollouts/`, `pm_cache/`, `costdb.sqlite`)
     - `peak_scratch_bytes`:           max_t(rollouts)
  5. Optional GPU-side 1s `pynvml` utilization sampler (`NvmlGpuMonitor`):
     - `nvml_gpu_idle_pct` (% of 1s samples with GPU util < 5%)
     - `allocated_gpu_hours = sum(allocated_gpus_k * dt_k) / 3600`
"""

from __future__ import annotations

import os
import resource
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional, Sequence

from .storage_meter import measure_dir_usage, measure_paths_usage


def _list_descendant_pids(root_pid: int) -> list[int]:
    """Return [root_pid] + all descendant PIDs via Linux `/proc`; fallback `[root_pid]`."""
    proc = Path("/proc")
    if not proc.is_dir():
        return [root_pid]
    children_map: dict[int, list[int]] = {}
    try:
        for entry in os.scandir("/proc"):
            if not entry.name.isdigit():
                continue
            pid = int(entry.name)
            try:
                stat_txt = (Path(entry.path) / "stat").read_text(encoding="utf-8", errors="ignore")
                rp = stat_txt.rfind(")")
                if rp < 0:
                    continue
                fields = stat_txt[rp + 2 :].split()
                if len(fields) >= 2:
                    ppid = int(fields[1])
                    children_map.setdefault(ppid, []).append(pid)
            except OSError:
                continue
    except OSError:
        return [root_pid]

    out = [root_pid]
    stack = [root_pid]
    seen = {root_pid}
    while stack:
        cur = stack.pop()
        for ch in children_map.get(cur, ()):
            if ch not in seen:
                seen.add(ch)
                out.append(ch)
                stack.append(ch)
    return out


def _read_proc_rss_kib(pid: int) -> int:
    p = Path(f"/proc/{pid}/status")
    try:
        for line in p.read_text(encoding="utf-8", errors="ignore").splitlines():
            if line.startswith("VmRSS:"):
                parts = line.split()
                if len(parts) >= 2 and parts[1].isdigit():
                    return int(parts[1])
    except OSError:
        pass
    return 0


def _read_proc_io(pid: int) -> dict[str, int]:
    """Read Linux `/proc/<pid>/io` counters (process-level read/write bytes)."""
    p = Path(f"/proc/{pid}/io")
    out = {"rchar": 0, "wchar": 0, "read_bytes": 0, "write_bytes": 0}
    try:
        for line in p.read_text(encoding="utf-8", errors="ignore").splitlines():
            if ":" not in line:
                continue
            k, v = line.split(":", 1)
            k = k.strip()
            v = v.strip()
            if k in out and v.isdigit():
                out[k] = int(v)
    except OSError:
        pass
    return out


def _read_cgroup_v2_stats(cgroup_dir: Path) -> dict[str, int]:
    """Read cgroup v2 `cpu.stat` (usage_usec) and `io.stat` (rbytes/wbytes) if accessible."""
    res = {"usage_usec": 0, "rbytes": 0, "wbytes": 0, "available": 0}
    if not cgroup_dir.is_dir():
        return res
    cpu_stat = cgroup_dir / "cpu.stat"
    io_stat = cgroup_dir / "io.stat"
    found = False
    try:
        if cpu_stat.is_file():
            for line in cpu_stat.read_text(encoding="utf-8", errors="ignore").splitlines():
                parts = line.split()
                if len(parts) == 2 and parts[0] == "usage_usec" and parts[1].isdigit():
                    res["usage_usec"] = int(parts[1])
                    found = True
    except OSError:
        pass
    try:
        if io_stat.is_file():
            r_sum = 0
            w_sum = 0
            for line in io_stat.read_text(encoding="utf-8", errors="ignore").splitlines():
                for tok in line.split():
                    if tok.startswith("rbytes=") and tok[7:].isdigit():
                        r_sum += int(tok[7:])
                        found = True
                    elif tok.startswith("wbytes=") and tok[7:].isdigit():
                        w_sum += int(tok[7:])
                        found = True
            res["rbytes"] = r_sum
            res["wbytes"] = w_sum
    except OSError:
        pass
    res["available"] = 1 if found else 0
    return res


def _detect_docker_cgroup_dir() -> Optional[Path]:
    candidates = [
        Path("/sys/fs/cgroup/system.slice/docker.service"),
        Path("/sys/fs/cgroup/docker"),
    ]
    for c in candidates:
        if c.is_dir() and ((c / "cpu.stat").is_file() or (c / "io.stat").is_file()):
            return c
    return None


@dataclass
class DiskPeakSnapshot:
    ts: float
    ledger_committed_bytes: int
    store_plus_staging_bytes: int
    scratch_bytes: int


class HostResourceMonitor:
    """Samples process CPU/RSS/IO, optional Docker cgroup delta, and 3-tier disk peaks."""

    def __init__(
        self,
        store_root: Optional[Path] = None,
        ledger_bytes_fn: Optional[Callable[[], int]] = None,
        extra_store_dirs: Sequence[Path] = (),
        interval_s: float = 0.5,
        disk_sample_every_n: int = 4,
        track_docker_cgroup: bool = False,
        docker_cgroup_dir: Optional[Path] = None,
    ) -> None:
        self.store_root = Path(store_root) if store_root is not None else None
        self.ledger_bytes_fn = ledger_bytes_fn
        self.extra_store_dirs = [Path(p) for p in extra_store_dirs]
        self.interval_s = max(0.05, float(interval_s))
        self.disk_sample_every_n = max(1, int(disk_sample_every_n))
        self.track_docker_cgroup = bool(track_docker_cgroup)
        self.docker_cgroup_dir = docker_cgroup_dir or (_detect_docker_cgroup_dir() if track_docker_cgroup else None)

        self._pid = os.getpid()
        self._lock = threading.Lock()
        self._stop_ev = threading.Event()
        self._thread: Optional[threading.Thread] = None

        self._t0 = 0.0
        self._t1 = 0.0
        self._rusage_self_0: Optional[resource.struct_rusage] = None
        self._rusage_child_0: Optional[resource.struct_rusage] = None
        self._proc_io_0: dict[str, int] = {}
        self._docker_cg_0: dict[str, int] = {}

        self.peak_rss_mib: float = 0.0
        self.peak_ledger_committed_bytes: int = 0
        self.peak_store_plus_staging_bytes: int = 0
        self.peak_scratch_bytes: int = 0
        self.samples_count: int = 0
        self.disk_samples_count: int = 0

    def _store_plus_staging_paths(self) -> list[Path]:
        if self.store_root is None:
            return list(self.extra_store_dirs)
        # Strictly layers + layers_extra + staging (NEVER rollouts/, pm_cache/, costdb.sqlite)
        paths = [
            self.store_root / "layers",
            self.store_root / "layers_extra",
            self.store_root / "staging",
        ]
        paths.extend(self.extra_store_dirs)
        return paths

    def _scratch_path(self) -> Optional[Path]:
        if self.store_root is None:
            return None
        return self.store_root / "rollouts"

    def record_disk_snapshot(self) -> DiskPeakSnapshot:
        """Synchronously measure and update all 3 disk peak tiers."""
        ledger_b = 0
        if self.ledger_bytes_fn is not None:
            try:
                ledger_b = max(0, int(self.ledger_bytes_fn()))
            except Exception:
                ledger_b = 0

        store_b = measure_paths_usage(self._store_plus_staging_paths()).allocated_bytes
        scratch_p = self._scratch_path()
        scratch_b = measure_dir_usage(scratch_p).allocated_bytes if scratch_p is not None else 0

        snap = DiskPeakSnapshot(
            ts=time.time(),
            ledger_committed_bytes=ledger_b,
            store_plus_staging_bytes=store_b,
            scratch_bytes=scratch_b,
        )
        with self._lock:
            self.peak_ledger_committed_bytes = max(self.peak_ledger_committed_bytes, ledger_b)
            self.peak_store_plus_staging_bytes = max(self.peak_store_plus_staging_bytes, store_b)
            self.peak_scratch_bytes = max(self.peak_scratch_bytes, scratch_b)
            self.disk_samples_count += 1
        return snap

    def _sample_once(self, include_disk: bool) -> None:
        rss_mib = 0.0
        if Path("/proc").is_dir():
            pids = _list_descendant_pids(self._pid)
            rss_kib = sum(_read_proc_rss_kib(pid) for pid in pids)
            rss_mib = rss_kib / 1024.0
        else:
            # macOS ru_maxrss is in bytes; Linux is in KiB
            ru = resource.getrusage(resource.RUSAGE_SELF)
            rss_mib = ru.ru_maxrss / (1024.0 * 1024.0)

        ledger_b = 0
        if self.ledger_bytes_fn is not None:
            try:
                ledger_b = max(0, int(self.ledger_bytes_fn()))
            except Exception:
                ledger_b = 0

        with self._lock:
            self.peak_rss_mib = max(self.peak_rss_mib, rss_mib)
            self.peak_ledger_committed_bytes = max(self.peak_ledger_committed_bytes, ledger_b)
            self.samples_count += 1

        if include_disk:
            self.record_disk_snapshot()

    def _loop(self) -> None:
        tick = 0
        while not self._stop_ev.wait(self.interval_s):
            tick += 1
            self._sample_once(include_disk=(tick % self.disk_sample_every_n == 0))

    def start(self) -> "HostResourceMonitor":
        self._t0 = time.perf_counter()
        self._rusage_self_0 = resource.getrusage(resource.RUSAGE_SELF)
        self._rusage_child_0 = resource.getrusage(resource.RUSAGE_CHILDREN)
        self._proc_io_0 = _read_proc_io(self._pid)
        if self.track_docker_cgroup and self.docker_cgroup_dir is not None:
            self._docker_cg_0 = _read_cgroup_v2_stats(self.docker_cgroup_dir)
        self._sample_once(include_disk=True)
        self._stop_ev.clear()
        self._thread = threading.Thread(target=self._loop, name="nlv3-telemetry", daemon=True)
        self._thread.start()
        return self

    def stop(self) -> dict[str, Any]:
        self._stop_ev.set()
        if self._thread is not None:
            self._thread.join(timeout=max(2.0, self.interval_s * 4))
            self._thread = None
        self._sample_once(include_disk=True)
        self._t1 = time.perf_counter()
        return self.summary()

    def summary(self) -> dict[str, Any]:
        ru_s1 = resource.getrusage(resource.RUSAGE_SELF)
        ru_c1 = resource.getrusage(resource.RUSAGE_CHILDREN)
        ru_s0 = self._rusage_self_0 or ru_s1
        ru_c0 = self._rusage_child_0 or ru_c1

        cpu_user_s = max(0.0, (ru_s1.ru_utime - ru_s0.ru_utime) + (ru_c1.ru_utime - ru_c0.ru_utime))
        cpu_sys_s = max(0.0, (ru_s1.ru_stime - ru_s0.ru_stime) + (ru_c1.ru_stime - ru_c0.ru_stime))

        io1 = _read_proc_io(self._pid)
        io0 = self._proc_io_0 or io1
        proc_read_bytes = max(0, io1["read_bytes"] - io0.get("read_bytes", 0))
        proc_write_bytes = max(0, io1["write_bytes"] - io0.get("write_bytes", 0))
        proc_rchar_bytes = max(0, io1["rchar"] - io0.get("rchar", 0))
        proc_wchar_bytes = max(0, io1["wchar"] - io0.get("wchar", 0))

        docker_cg: dict[str, Any] = {"available": False}
        if self.track_docker_cgroup and self.docker_cgroup_dir is not None and self._docker_cg_0.get("available"):
            cg1 = _read_cgroup_v2_stats(self.docker_cgroup_dir)
            if cg1.get("available"):
                docker_cg = {
                    "available": True,
                    "cgroup_dir": str(self.docker_cgroup_dir),
                    "docker_daemon_cpu_s": round(max(0, cg1["usage_usec"] - self._docker_cg_0["usage_usec"]) / 1e6, 4),
                    "docker_daemon_io_read_bytes": max(0, cg1["rbytes"] - self._docker_cg_0["rbytes"]),
                    "docker_daemon_io_write_bytes": max(0, cg1["wbytes"] - self._docker_cg_0["wbytes"]),
                }

        t_end = self._t1 if self._t1 > 0 else time.perf_counter()
        wall_s = max(0.0, t_end - self._t0) if self._t0 > 0 else 0.0

        with self._lock:
            return {
                "wall_s": round(wall_s, 4),
                "cpu_user_s": round(cpu_user_s, 4),
                "cpu_sys_s": round(cpu_sys_s, 4),
                "cpu_total_s": round(cpu_user_s + cpu_sys_s, 4),
                "peak_rss_mib": round(self.peak_rss_mib, 2),
                "io_scope": "process_proc_io",
                "proc_read_bytes": proc_read_bytes,
                "proc_write_bytes": proc_write_bytes,
                "proc_rchar_bytes": proc_rchar_bytes,
                "proc_wchar_bytes": proc_wchar_bytes,
                "docker_daemon_cgroup": docker_cg,
                "peak_ledger_committed_bytes": self.peak_ledger_committed_bytes,
                "peak_store_plus_staging_bytes": self.peak_store_plus_staging_bytes,
                "peak_scratch_bytes": self.peak_scratch_bytes,
                "store_plus_staging_excludes": ["rollouts", "pm_cache", "costdb.sqlite"],
                "samples_count": self.samples_count,
                "disk_samples_count": self.disk_samples_count,
            }

    def __enter__(self) -> "HostResourceMonitor":
        return self.start()

    def __exit__(self, exc_type, exc, tb) -> None:
        self.stop()


class NvmlGpuMonitor:
    """1-second NVML GPU utilization monitor for RL experiments (Rev. 4 Section 6.2).

    Separates hardware NVML idle ratio (`util < 5%`) from trainer-side `Env-Blocked (%)`
    and computes exact `Allocated GPU-h = sum(allocated_gpus_k * dt_k) / 3600`.
    """

    def __init__(
        self,
        gpu_indices: Optional[Sequence[int]] = None,
        interval_s: float = 1.0,
        idle_threshold_pct: float = 5.0,
    ) -> None:
        self.interval_s = max(0.2, float(interval_s))
        self.idle_threshold_pct = float(idle_threshold_pct)
        self._explicit_indices = list(gpu_indices) if gpu_indices is not None else None
        self._stop_ev = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._lock = threading.Lock()
        self._nvml = None
        self._handles: list[Any] = []
        self._gpu_indices: list[int] = []
        self._available = False
        self._t0 = 0.0
        self._t1 = 0.0
        self._util_samples: list[float] = []
        self._idle_samples: int = 0

    def _init_nvml(self) -> bool:
        try:
            import pynvml  # type: ignore

            pynvml.nvmlInit()
            count = int(pynvml.nvmlDeviceGetCount())
            if self._explicit_indices is not None:
                idxs = [i for i in self._explicit_indices if 0 <= i < count]
            else:
                cvd = os.environ.get("CUDA_VISIBLE_DEVICES", "").strip()
                if cvd:
                    idxs = [int(x.strip()) for x in cvd.split(",") if x.strip().isdigit() and int(x.strip()) < count]
                else:
                    idxs = list(range(count))
            self._handles = [pynvml.nvmlDeviceGetHandleByIndex(i) for i in idxs]
            self._gpu_indices = idxs
            self._nvml = pynvml
            self._available = len(self._handles) > 0
            return self._available
        except Exception:
            self._available = False
            return False

    def _sample_once(self) -> None:
        if not self._available or self._nvml is None:
            return
        utils = []
        for h in self._handles:
            try:
                u = self._nvml.nvmlDeviceGetUtilizationRates(h)
                utils.append(float(u.gpu))
            except Exception:
                continue
        if not utils:
            return
        with self._lock:
            for u in utils:
                self._util_samples.append(u)
                if u < self.idle_threshold_pct:
                    self._idle_samples += 1

    def _loop(self) -> None:
        while not self._stop_ev.wait(self.interval_s):
            self._sample_once()

    def start(self) -> "NvmlGpuMonitor":
        self._t0 = time.perf_counter()
        if self._init_nvml():
            self._sample_once()
            self._stop_ev.clear()
            self._thread = threading.Thread(target=self._loop, name="nlv3-nvml", daemon=True)
            self._thread.start()
        return self

    def stop(self) -> dict[str, Any]:
        self._stop_ev.set()
        if self._thread is not None:
            self._thread.join(timeout=3.0)
            self._thread = None
        self._t1 = time.perf_counter()
        out = self.summary()
        if self._nvml is not None:
            try:
                self._nvml.nvmlShutdown()
            except Exception:
                pass
            self._nvml = None
        return out

    def summary(self) -> dict[str, Any]:
        t_end = self._t1 if self._t1 > 0 else time.perf_counter()
        wall_s = max(0.0, t_end - self._t0) if self._t0 > 0 else 0.0
        with self._lock:
            n = len(self._util_samples)
            mean_u = (sum(self._util_samples) / n) if n else 0.0
            idle_pct = (100.0 * self._idle_samples / n) if n else 0.0
            n_gpus = len(self._gpu_indices)
        return {
            "available": self._available,
            "gpu_indices": list(self._gpu_indices),
            "allocated_gpu_count": n_gpus,
            "wall_s": round(wall_s, 4),
            "allocated_gpu_hours": round(n_gpus * wall_s / 3600.0, 6),
            "nvml_samples": n,
            "nvml_gpu_mean_util_pct": round(mean_u, 2),
            "nvml_gpu_idle_pct": round(idle_pct, 2),
            "idle_threshold_pct": self.idle_threshold_pct,
        }

    def __enter__(self) -> "NvmlGpuMonitor":
        return self.start()

    def __exit__(self, exc_type, exc, tb) -> None:
        self.stop()
