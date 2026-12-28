"""Global configuration and independent ablation toggles for NodeLite V3 (Rev. 3.1)."""

from __future__ import annotations

from dataclasses import dataclass, replace
from pathlib import Path


@dataclass
class NodeLiteConfig:
    store_root: Path
    cache_budget_bytes: int               # Hard physical storage limit B_max (allocated_bytes)
    backend_mode: str = "overlay_priv"    # "overlay_priv" | "overlay_bwrap" | "thin_docker" | "mock"
    fg_concurrency: int = 1               # Foreground concurrent slots F (1=serial FIFO, 32/64/128=RL)
    bg_workers: int = 2                   # Background P2 worker pool size k (0 disables bg workers)

    # Independent feature toggles (strictly decoupled; distinguishes F11 vs F11-E)
    use_whole_tree_view: bool = False     # True = B7 whole-tree single-layer view per commit
    enable_p2: bool = True                # P2 bounded background pre-preparation pipeline
    enable_rg_exact: bool = True          # Resource Graph exact sub-object (DEP_ROOT / BUILD_ARTIFACT) reuse
    enable_rg_incremental: bool = True    # Resource Graph multi-layer OverlayFS incremental delta
    npm_incremental_compat: bool = False  # Controlled incremental compat for npm ci (default False)
    enable_costdb_parent_select: bool = True  # CostDB cost-optimal parent selection (False = highest Jaccard)
    enable_costdb_dispatch: bool = True   # CostDB receding-horizon Makespan dispatch (False = first-need)
    eviction_policy: str = "f11_e"        # "lru" | "gdsf" | "w_gdsf" | "f11_e"
    transactional_evict_precheck: bool = True  # All-or-nothing eviction feasibility check (False = negative ablation)
    # C/C++ fair compiler cache settings (shared identically across B7 and NodeLite)
    use_ccache: bool = True
    ccache_max_size: str = "2G"

    # Configurable engineering thresholds (never hardcoded as universal optima)
    max_overlay_depth: int = 2
    compaction_ratio: float = 0.60
    parent_min_jaccard: float = 0.35
    incremental_gain_margin: float = 0.15
    depth_penalty_ms: float = 150.0
    dispatch_hysteresis_abs_s: float = 2.0
    dispatch_hysteresis_rel: float = 0.02
    oob_horizon_s: float = 300.0
    hide_cap_s: float = 30.0
    bg_work_penalty_beta: float = 0.20    # Weight on background worker rebuild work in F11-E Value(S)
    space_wait_timeout_s: float = 300.0
    prefetch_pin_ttl_s: float = 120.0
    eviction_headroom_frac: float = 0.05
    eviction_coarse_top_m: int = 24
    ewma_alpha: float = 0.35
    # Cold-start linear priors (ms)
    prior_fresh_base_ms: float = 4000.0
    prior_fresh_per_pkg_ms: float = 18.0
    prior_build_step_ms: float = 35000.0
    prior_delta_min_ms: float = 1200.0
    prior_delta_overhead_ms: float = 1500.0
    prior_test_ms: float = 3000.0
    prior_attach_ms: float = 150.0
    prior_cleanup_ms: float = 100.0
    # Toolchain root (defaults to /data/nodelite/toolchain when present)
    toolchain_root: Path = Path("/data/nodelite/toolchain")
    pm_cache_root: Path | None = None
    sqlite_path: Path | None = None

    def __post_init__(self) -> None:
        self.store_root = Path(self.store_root)
        self.toolchain_root = Path(self.toolchain_root)
        if self.pm_cache_root is not None:
            self.pm_cache_root = Path(self.pm_cache_root)
        else:
            self.pm_cache_root = self.store_root / "pm_cache"
        if self.sqlite_path is not None:
            self.sqlite_path = Path(self.sqlite_path)
        else:
            self.sqlite_path = self.store_root / "costdb.sqlite"

        if self.eviction_policy not in ("lru", "gdsf", "w_gdsf", "f11_e"):
            raise ValueError(f"Unsupported eviction_policy: {self.eviction_policy}")
        if self.backend_mode not in ("overlay_priv", "overlay_bwrap", "thin_docker", "mock"):
            raise ValueError(f"Unsupported backend_mode: {self.backend_mode}")

    @classmethod
    def preset(
        cls,
        mode: str,
        store_root: Path,
        cache_budget_bytes: int,
        **overrides,
    ) -> "NodeLiteConfig":
        """Create a standardized configuration for any ablation or baseline mode."""
        m = mode.upper().replace(" ", "")
        base = cls(store_root=store_root, cache_budget_bytes=cache_budget_bytes)
        mapping = {
            "B7-OD": dict(
                use_whole_tree_view=True,
                enable_p2=False,
                bg_workers=0,
                enable_rg_exact=False,
                enable_rg_incremental=False,
                enable_costdb_dispatch=False,
                eviction_policy="lru",
            ),
            "B7+P2": dict(
                use_whole_tree_view=True,
                enable_p2=True,
                enable_rg_exact=False,
                enable_rg_incremental=False,
                enable_costdb_dispatch=False,
                eviction_policy="lru",
            ),
            "B7+P2+LRU": dict(
                use_whole_tree_view=True,
                enable_p2=True,
                enable_rg_exact=False,
                enable_rg_incremental=False,
                enable_costdb_dispatch=False,
                eviction_policy="lru",
            ),
            "B7+P2+GDSF": dict(
                use_whole_tree_view=True,
                enable_p2=True,
                enable_rg_exact=False,
                enable_rg_incremental=False,
                enable_costdb_dispatch=False,
                eviction_policy="gdsf",
            ),
            "F00": dict(
                use_whole_tree_view=False,
                enable_p2=True,
                enable_rg_exact=False,
                enable_rg_incremental=False,
                enable_costdb_dispatch=False,
                eviction_policy="lru",
            ),
            "F10": dict(
                use_whole_tree_view=False,
                enable_p2=True,
                enable_rg_exact=True,
                enable_rg_incremental=False,
                enable_costdb_dispatch=False,
                eviction_policy="lru",
            ),
            "P2+RG-MAXJ+LRU": dict(
                use_whole_tree_view=False,
                enable_p2=True,
                enable_rg_exact=True,
                enable_rg_incremental=True,
                enable_costdb_parent_select=False,
                enable_costdb_dispatch=False,
                eviction_policy="lru",
            ),
            "P2+RG+LRU": dict(
                use_whole_tree_view=False,
                enable_p2=True,
                enable_rg_exact=True,
                enable_rg_incremental=True,
                enable_costdb_parent_select=True,
                enable_costdb_dispatch=False,
                eviction_policy="lru",
            ),
            "P2+RG+GDSF": dict(
                use_whole_tree_view=False,
                enable_p2=True,
                enable_rg_exact=True,
                enable_rg_incremental=True,
                enable_costdb_parent_select=True,
                enable_costdb_dispatch=False,
                eviction_policy="gdsf",
            ),
            "P2+RG+W-GDSF": dict(
                use_whole_tree_view=False,
                enable_p2=True,
                enable_rg_exact=True,
                enable_rg_incremental=True,
                enable_costdb_parent_select=True,
                enable_costdb_dispatch=False,
                eviction_policy="w_gdsf",
            ),
            "P2+RG-MAXJ+F11-E": dict(
                use_whole_tree_view=False,
                enable_p2=True,
                enable_rg_exact=True,
                enable_rg_incremental=True,
                enable_costdb_parent_select=False,
                enable_costdb_dispatch=False,
                eviction_policy="f11_e",
            ),
            "NODELITE-V3": dict(
                use_whole_tree_view=False,
                enable_p2=True,
                enable_rg_exact=True,
                enable_rg_incremental=True,
                enable_costdb_parent_select=True,
                enable_costdb_dispatch=False,
                eviction_policy="f11_e",
            ),
            "F01": dict(
                use_whole_tree_view=False,
                enable_p2=True,
                enable_rg_exact=False,
                enable_rg_incremental=False,
                enable_costdb_dispatch=True,
                eviction_policy="lru",
            ),
            "F11": dict(
                use_whole_tree_view=False,
                enable_p2=True,
                enable_rg_exact=True,
                enable_rg_incremental=True,
                enable_costdb_dispatch=True,
                eviction_policy="lru",
            ),
            "F11-E": dict(
                use_whole_tree_view=False,
                enable_p2=True,
                enable_rg_exact=True,
                enable_rg_incremental=True,
                enable_costdb_dispatch=True,
                eviction_policy="f11_e",
            ),
        }
        if m not in mapping:
            raise ValueError(f"Unknown preset mode '{mode}'. Valid: {sorted(mapping)}")
        params = dict(mapping[m])
        params.update(overrides)
        cfg = replace(base, **params)
        # Re-normalize Path fields
        cfg.__post_init__()
        return cfg
