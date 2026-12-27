"""Component 1: ResourceGraph — Immutable OverlayFS Layer DAG, Atomic Pinning & Closure Accounting."""

from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import Any, Iterable, Optional

from .config import NodeLiteConfig
from .fingerprinting import build_profile_specs
from .models import NodeKind, NodeState, ProfilePlan, ResourceNode, ResourceSpec


class ResourceGraph:
    """Thread-safe DAG of immutable read-only environment layers.

    Guarantees:
      - `acquire_or_pin_ready` checks READY state and increments active_pins atomically
        across requested nodes AND their physical ancestor chains (zero TOCTOU).
      - `enumerate_evictable_candidates` only yields physically closed, zero-pin,
        expired-prefetch-pin subsets.
      - `reclaimable_bytes(S)` sums exact `allocated_bytes` of nodes in closed set S
        and never counts shared parent bytes if any child outside S remains.
    """

    def __init__(self, cfg: NodeLiteConfig) -> None:
        self.cfg = cfg
        self.lock = threading.RLock()
        self.nodes: dict[str, ResourceNode] = {}
        self.profiles: dict[str, ProfilePlan] = {}

    def register_spec(self, spec: ResourceSpec) -> ResourceNode:
        with self.lock:
            existing = self.nodes.get(spec.node_id)
            if existing is not None:
                return existing
            node = ResourceNode(spec=spec)
            self.nodes[spec.node_id] = node
            return node

    def resolve_profile(
        self,
        profile: dict[str, Any],
        source_dir: Path,
        extra_locks: dict[str, Path] | None = None,
    ) -> ProfilePlan:
        plan, specs = build_profile_specs(profile, source_dir, self.cfg, extra_locks=extra_locks)
        with self.lock:
            for spec in specs:
                self.register_spec(spec)
            self.profiles[plan.profile_id] = plan
        return plan

    def get_node(self, node_id: str) -> Optional[ResourceNode]:
        with self.lock:
            return self.nodes.get(node_id)

    def get_spec(self, node_id: str) -> ResourceSpec:
        with self.lock:
            return self.nodes[node_id].spec

    def _physical_ancestors_locked(self, node_id: str) -> list[str]:
        """Return [node_id, parent, grandparent, ...] while holding self.lock."""
        chain: list[str] = []
        seen: set[str] = set()
        cur: Optional[str] = node_id
        while cur is not None and cur not in seen:
            seen.add(cur)
            chain.append(cur)
            node = self.nodes.get(cur)
            if node is None:
                break
            cur = node.physical_parent_id
        return chain

    def _expand_with_physical_ancestors_locked(self, node_ids: Iterable[str]) -> list[str]:
        expanded: list[str] = []
        seen: set[str] = set()
        for nid in node_ids:
            for anc in self._physical_ancestors_locked(nid):
                if anc not in seen:
                    seen.add(anc)
                    expanded.append(anc)
        return expanded

    def acquire_or_pin_ready(self, node_ids: Iterable[str]) -> tuple[bool, list[str]]:
        """Atomically verify all requested nodes (and physical parents) are READY, then pin them.

        Clears prefetch_pin_until upon first consumption and updates LRU/frequency stats.
        Returns (True, []) on success, or (False, missing_node_ids) without modifying pins.
        """
        req = list(dict.fromkeys(node_ids))
        now = time.monotonic()
        with self.lock:
            missing: list[str] = []
            for nid in req:
                node = self.nodes.get(nid)
                if node is None or node.state != NodeState.READY or node.disk_path is None:
                    missing.append(nid)
                    continue
                # Verify entire physical parent chain is READY
                for anc_id in self._physical_ancestors_locked(nid)[1:]:
                    anc = self.nodes.get(anc_id)
                    if anc is None or anc.state != NodeState.READY or anc.disk_path is None:
                        missing.append(nid)
                        break
            if missing:
                return False, missing

            # Atomic pin of all requested nodes and their physical ancestors
            to_pin = self._expand_with_physical_ancestors_locked(req)
            for nid in to_pin:
                node = self.nodes[nid]
                node.active_pins += 1
                node.prefetch_pin_until = 0.0
                node.last_access_ts = now
                node.access_count += 1
            return True, []

    def unpin(self, node_ids: Iterable[str], kind: str = "active") -> None:
        """Atomically release active_pins (across physical ancestor chain) or prefetch_pin."""
        req = list(dict.fromkeys(node_ids))
        with self.lock:
            if kind == "active":
                to_unpin = self._expand_with_physical_ancestors_locked(req)
                for nid in to_unpin:
                    node = self.nodes.get(nid)
                    if node is not None and node.active_pins > 0:
                        node.active_pins -= 1
            elif kind == "prefetch":
                for nid in req:
                    node = self.nodes.get(nid)
                    if node is not None:
                        node.prefetch_pin_until = 0.0
            else:
                raise ValueError(f"Unknown unpin kind: {kind}")

    def clear_all_prefetch_pins(self) -> int:
        """Clear all prefetch_pin_until locks (used by deadlock breaker step 1)."""
        cleared = 0
        now = time.monotonic()
        with self.lock:
            for node in self.nodes.values():
                if node.prefetch_pin_until > now:
                    node.prefetch_pin_until = 0.0
                    cleared += 1
        return cleared

    def mark_building(self, node_id: str) -> None:
        with self.lock:
            node = self.nodes[node_id]
            if node.state in (NodeState.ABSENT, NodeState.EVICTED):
                node.state = NodeState.BUILDING

    def mark_absent_if_building(self, node_id: str) -> None:
        with self.lock:
            node = self.nodes.get(node_id)
            if node is not None and node.state == NodeState.BUILDING:
                node.state = NodeState.ABSENT

    def mark_ready(
        self,
        node_id: str,
        disk_path: Path,
        allocated_bytes: int,
        logical_bytes: int,
        physical_parent_id: Optional[str] = None,
        overlay_depth: int = 0,
        prefetch_pin_s: float = 0.0,
        build_ms: float = 0.0,
        pin_active_immediately: bool = False,
    ) -> None:
        now = time.monotonic()
        with self.lock:
            node = self.nodes[node_id]
            # Detach old parent link if re-built differently
            if node.physical_parent_id and node.physical_parent_id != physical_parent_id:
                old_p = self.nodes.get(node.physical_parent_id)
                if old_p is not None:
                    old_p.children_physical.discard(node_id)

            node.state = NodeState.READY
            node.disk_path = Path(disk_path)
            node.allocated_bytes = int(allocated_bytes)
            node.logical_bytes = int(logical_bytes)
            node.physical_parent_id = physical_parent_id
            node.overlay_depth = int(overlay_depth)
            node.last_access_ts = now
            node.last_build_ms = float(build_ms)
            if prefetch_pin_s > 0.0 and not pin_active_immediately:
                node.prefetch_pin_until = now + prefetch_pin_s
            else:
                node.prefetch_pin_until = 0.0

            if physical_parent_id is not None:
                parent = self.nodes.get(physical_parent_id)
                if parent is not None:
                    parent.children_physical.add(node_id)

            if pin_active_immediately:
                for anc_id in self._physical_ancestors_locked(node_id):
                    anc = self.nodes[anc_id]
                    anc.active_pins += 1
                    anc.prefetch_pin_until = 0.0
                    anc.last_access_ts = now
                    anc.access_count += 1

    def mark_evicted(self, node_ids: Iterable[str]) -> list[Path]:
        """Atomically transition a closed, zero-pin set of nodes to EVICTED.

        Returns the list of disk paths to remove outside the lock.
        Raises RuntimeError if any node is pinned or has a surviving physical child outside S.
        """
        evict_set = set(node_ids)
        paths_to_delete: list[Path] = []
        with self.lock:
            for nid in evict_set:
                node = self.nodes.get(nid)
                if node is None or node.state != NodeState.READY:
                    continue
                if node.active_pins > 0:
                    raise RuntimeError(f"Attempted to evict active-pinned node {nid} (pins={node.active_pins})")
                surviving_children = node.children_physical - evict_set
                if surviving_children:
                    raise RuntimeError(
                        f"Attempted to evict parent {nid} with surviving children {surviving_children}"
                    )

            for nid in evict_set:
                node = self.nodes.get(nid)
                if node is None or node.state != NodeState.READY:
                    continue
                if node.physical_parent_id:
                    p = self.nodes.get(node.physical_parent_id)
                    if p is not None:
                        p.children_physical.discard(nid)
                if node.disk_path is not None:
                    paths_to_delete.append(node.disk_path)
                node.state = NodeState.EVICTED
                node.disk_path = None
                node.allocated_bytes = 0
                node.logical_bytes = 0
                node.physical_parent_id = None
                node.overlay_depth = 0
                node.prefetch_pin_until = 0.0
                node.children_physical.clear()
        return paths_to_delete

    def get_mount_stack(self, node_id: str) -> list[Path]:
        """Return top-to-bottom ordered read-only lowerdir paths for OverlayFS mounting."""
        with self.lock:
            stack: list[Path] = []
            for nid in self._physical_ancestors_locked(node_id):
                node = self.nodes.get(nid)
                if node is None or node.state != NodeState.READY or node.disk_path is None:
                    raise RuntimeError(f"Mount stack broken at {nid} for {node_id}")
                stack.append(node.disk_path)
            return stack

    def find_candidate_parents(
        self,
        target_node_id: str,
        min_jaccard: float | None = None,
        resident_override: set[str] | None = None,
    ) -> list[tuple[str, float]]:
        """Find eligible resident parent layers passing ALL 4 safety guards & depth limit."""
        mj = self.cfg.parent_min_jaccard if min_jaccard is None else min_jaccard
        with self.lock:
            target_node = self.nodes.get(target_node_id)
            if target_node is None:
                return []
            ts = target_node.spec
            if not ts.supports_incremental or ts.kind != NodeKind.DEP_ROOT or ts.is_whole_tree:
                return []
            if not ts.lockfile_packages:
                return []

            cands: list[tuple[str, float]] = []
            for nid, node in self.nodes.items():
                if nid == target_node_id:
                    continue
                if resident_override is not None:
                    if nid not in resident_override:
                        continue
                else:
                    if node.state != NodeState.READY:
                        continue
                if node.overlay_depth >= self.cfg.max_overlay_depth:
                    continue
                ps = node.spec
                if ps.kind != NodeKind.DEP_ROOT or ps.is_whole_tree:
                    continue
                # All 4 strict safety invariants (Rev. 3.1 Section 2.4)
                if ps.repo_family != ts.repo_family:
                    continue
                if ps.dep_root != ts.dep_root:
                    continue
                if ps.runtime_key != ts.runtime_key:
                    continue
                if ps.pm_configs_hash != ts.pm_configs_hash:
                    continue
                if ps.lifecycle_scripts_hash != ts.lifecycle_scripts_hash:
                    continue
                if ps.local_deps_hash != ts.local_deps_hash:
                    continue
                if not ps.lockfile_packages:
                    continue

                inter = len(ts.lockfile_packages & ps.lockfile_packages)
                union = len(ts.lockfile_packages | ps.lockfile_packages)
                j = inter / union if union > 0 else 0.0
                if j >= mj:
                    cands.append((nid, j))

            cands.sort(key=lambda x: (-x[1], x[0]))
            return cands

    def _physical_closure_locked(self, root_id: str) -> set[str]:
        closure: set[str] = set()
        stack = [root_id]
        while stack:
            cur = stack.pop()
            if cur in closure:
                continue
            closure.add(cur)
            node = self.nodes.get(cur)
            if node is not None:
                for ch in node.children_physical:
                    if ch not in closure:
                        stack.append(ch)
        return closure

    def enumerate_evictable_candidates(self, now: float | None = None) -> list[set[str]]:
        """Enumerate all physically closed, zero-pin, non-protected evictable subsets."""
        ts_now = time.monotonic() if now is None else now
        with self.lock:
            seen: set[frozenset[str]] = set()
            result: list[set[str]] = []
            for nid, node in self.nodes.items():
                if node.state != NodeState.READY or node.spec.kind == NodeKind.RUNTIME:
                    continue
                closure = self._physical_closure_locked(nid)
                ok = True
                for cid in closure:
                    cn = self.nodes.get(cid)
                    if (
                        cn is None
                        or cn.state != NodeState.READY
                        or cn.spec.kind == NodeKind.RUNTIME
                        or cn.active_pins > 0
                        or ts_now < cn.prefetch_pin_until
                    ):
                        ok = False
                        break
                if ok:
                    fs = frozenset(closure)
                    if fs not in seen:
                        seen.add(fs)
                        result.append(set(closure))
            return result

    def reclaimable_bytes(self, subset: Iterable[str]) -> int:
        """Exact physical bytes freed by evicting physically closed subset S."""
        s = set(subset)
        with self.lock:
            total = 0
            for nid in s:
                node = self.nodes.get(nid)
                if node is None or node.state != NodeState.READY:
                    continue
                # Defensive guard: never count parent bytes if any child survives outside S
                if node.children_physical - s:
                    continue
                total += node.allocated_bytes
            return total

    def total_allocated_bytes(self) -> int:
        with self.lock:
            return sum(
                n.allocated_bytes
                for n in self.nodes.values()
                if n.state == NodeState.READY and n.spec.kind != NodeKind.RUNTIME
            )

    def resident_node_ids(self) -> set[str]:
        with self.lock:
            return {
                nid
                for nid, n in self.nodes.items()
                if n.state == NodeState.READY and n.spec.kind != NodeKind.RUNTIME
            }

    def total_active_pins(self) -> int:
        with self.lock:
            return sum(n.active_pins for n in self.nodes.values())
