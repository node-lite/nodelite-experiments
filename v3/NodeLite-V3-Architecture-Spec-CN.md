# NodeLite V3 系统架构与工程实现规格说明书（Rev. 3.1）

> **文档用途**：本规格书定义新版 **NodeLite V3** 系统的完整架构、核心算法、数据结构、并发与存储安全契约、模块接口及验收标准。任何具备 Linux/Python 系统开发能力的工程师或 Coding Agent，仅依据本文档即可从零完整实现并验证新版 NodeLite V3 系统。
> **范围说明**：本文档**仅涵盖系统架构与代码实现规范**，不包含具体实验跑数流程与排期（实验执行方案另行编写），但在配置层强制保留各组件独立开关（支持无缝切换 `B7-OD / B7+P2 / F00 / F10 / F01 / F11 / F11-E`）。

---

## 1. 系统定位与核心设计原则

### 1.1 核心研究与系统问题
在**存在跨版本资源共享、有限物理存储与后台计算重叠**的条件下，面向大规模 Coding Agent 强化学习（RL）与持续评估任务流（包含同一仓库的多历史 commit、多依赖根、异构包管理器、安装期构建产物与高并发 rollout 隔离需求），**如何根据资源对未来关键路径的实际影响，联合优化环境构建、缓存保留与任务调度**，最小化 Agent 的端到端环境等待成本，同时保持与官方容器环境的执行一致性与严格写隔离。

### 1.2 核心架构总览
NodeLite V3 将系统解耦为 **三大紧密耦合的核心组件** + **底层可插拔 CoW 沙箱运行时**：

1. **组件一 · Resource Graph（回答“哪些东西能复用？”）**：管理不可变只读环境对象（运行时、依赖根、构建产物、受控增量叠层）的有向无环图（DAG）、物理依赖闭包、引用计数与输入指纹失效。
2. **组件二 · CostDB（回答“在有限资源下，复用、保留和构建哪些最划算？”）**：零离线压测开销，运行时被动采集耗时与真实磁盘占用；联合 Resource Graph 拓扑与 P2 后台覆盖能力，统一驱动 **基于仿真关键路径增量的图感知驱逐（`F11-E`）**、**候选集合中预测成本最低的父环境选择** 与 **面向多并发前台的滚动 Makespan 后台派发**。
3. **组件三 · P2（回答“如何提前完成剩余的必要工作？”）**：无全局预热屏障，首任务同步启动，后续任务按 CostDB 决策由有界后台工位池异步构建，通过原子空间账本、Single-Flight 去重、原子发布与消费前保护锁（Prefetch Pin）保证并发一致性。
4. **底层底座 · Pluggable CoW Sandbox Runtime**：默认去 Docker（支持特权内核 `OverlayFS + unshare` 与无 root 共享集群 `bwrap --overlay` 双模式），同时保留薄基础镜像容器回退接口（`Thin-Docker`）。

```mermaid
flowchart LR
    Q["Task Queue / RL Batch<br/>(Visible Window W, F Foreground Slots)"] --> RG["组件一: Resource Graph<br/>(DAG / 对象寻址 / 闭包引用 / 候选父层)"]
    Q --> CDB["组件二: CostDB 联合决策大脑<br/>(在线EWMA成本 / 父层选择 /<br/>F11-E仿真驱逐 / 并发Makespan派发)"]
    RG <-->|"共享拓扑 / 可释放字节 /<br/>候选父节点"| CDB
    CDB -->|"1. 原子预留 & Evict(S)<br/>2. Dispatch(node, parent)"| P2["组件三: P2 有界后台流水线<br/>(k个Worker / 原子空间账本 /<br/>Single-Flight / 原子发布 / Pin)"]
    P2 -->|"构建 & 原子发布只读层"| STORE[("Bounded Physical Store<br/>(硬容量上限 B_max)")]
    RG --- STORE
    STORE -->|"多层只读 lowerdir (depth<=2)"| SB["CoW Sandbox Runtime<br/>Privileged OverlayFS /<br/>Rootless bwrap / Thin-Docker"]
    SB -->|"被动遥测回流<br/>(build_ms, delta_ms, test_ms, bytes)"| CDB
```

### 1.3 五条强制工程不变量（Invariants）
1. **不可变与写隔离**：所有发布到 `STORE` 的对象层均为只读；任何 Rollout 执行与构建过程绝不得原地修改已发布层，所有写操作落入私有 CoW `upperdir`。
2. **以语义等价为目标并严格回退**：增量构建仅在完整输入闭包可校验时启用；遇到会清空依赖目录或无法确认等价的命令/脚本变更（如 `npm ci`、`postinstall` 脚本或 `.npmrc` 变动），自动回退到干净全量构建，并通过独立参考构建抽样验证一致性。
3. **并发控制与故障恢复保证一致性**：相同内容键的并发构建合并为单次执行（Single-Flight）；所有构建在隔离 `staging/` 完成校验后通过原子 `rename` 发布；异常或中断路径通过 `finally` 卸载并清理残留，确保不暴露半成品 `READY` 状态。
4. **物理字节精确计量与原子预算控制**：缓存容量控制严格区分 `logical_bytes`、`allocated_bytes` 与 `reclaimable_bytes`；空间检查、驱逐与预留（`reserved_bytes`）在全局单锁内原子完成；`check-ready + acquire-pin` 合并为原子操作；任何处于 `active_pin > 0` 或有效 `prefetch_pin` 的节点禁止驱逐。
5. **环境确定性对齐**：所有沙箱统一注入 `TZ=UTC`、`LC_ALL=C.UTF-8`、`CI=1`、`NO_COLOR=1`，精确匹配目标仓库所需运行时主/次版本（Node 18/20/22、Python 3.x 等），隔离 `$HOME`、`$TMPDIR` 与 `XDG_CACHE_HOME`。

---

## 2. 组件一：Resource Graph（跨版本依赖图与快照层管理）

### 2.1 核心思路
摒弃旧版用户态逐小文件拆包搬运的做法，将 Resource Graph 构建为**面向 Linux 内核 OverlayFS 的只读对象层 DAG**：
- **粒度**：图的节点是可直接由内核 OverlayFS 挂载的只读目录层（避免逐文件复制，限制最大叠层深度）。
- **两级复用**：
  1. **精确子对象节点复用（P0 优先，默认开启）**：当不同 commit/任务的某个依赖根（`DEP_ROOT`）或构建产物（`BUILD_ARTIFACT`）的规范化输入闭包完全一致时，直接复用已有节点，彻底跳过该步安装/构建。
  2. **受控多层 OverlayFS 增量叠层（`INCREMENTAL_DELTA`，P1 可选开启）**：当同仓新 commit B 与驻留父层 `V_A` 依赖高度重叠且满足全部安全守卫条件时，以 `V_A` 为只读 `lowerdir`、空 `upperdir` 挂出合并视图，直接注入目标 commit B 的源码、manifest 和 lockfile 执行受控增量构建，冻结 `upperdir` 为只读增量层 `delta_B`。
- **单版本整仓退化路径**：当某仓库仅含单依赖根且无独立构建产物时，支持直接退化为单平坦整仓复用路径（类似 `B7 Whole-tree OverlayFS`），减少不必要拆分（额外封装开销需在具体负载上实测监控）。

### 2.2 节点类型与完整输入闭包（Schema）

| `kind` | 含义 | 内容寻址键（SHA-256 规范化输入闭包） | 物理目录形态 |
|---|---|---|---|
| `RUNTIME` | 共享只读运行时与工具链 | `(lang, runtime_exact_ver, os, arch, libc, abi, pm_name, pm_ver)` | `store/runtimes/<key>/`（常驻，不驱逐） |
| `DEP_ROOT` | 单个依赖根的完整平坦依赖树 | `(repo_family, dep_root, runtime_key, lockfile_sha256, manifest_sha256, pm_configs_sha256, lifecycle_scripts_sha256, local_deps_sha256, install_cmd_norm)` | `store/layers/<key>/root/` |
| `BUILD_ARTIFACT` | 依赖目录之外的安装/构建产物层（如 `.nuxt`、`dist/`、编译输出） | `(dep_root_keys, build_input_tree_sha256, pm_configs_sha256, build_cmd_norm)` | `store/layers/<key>/overlay/` |
| `INCREMENTAL_DELTA` | 基于驻留父层构建的受控增量层 | `(parent_node_id, target_spec_key, compat_mode)` | `store/layers/<key>/delta/` |

> **完整输入闭包必须包含的字段（修复隐藏漏判风险）**：
> - `pm_configs_sha256`：`.npmrc`、`.yarnrc.yml`、`.pnpmfile.cjs`、`pyproject.toml` 等包管理器配置文件；
> - `lifecycle_scripts_sha256`：`package.json` 中所有 `preinstall / install / postinstall / prepare` 脚本定义及其引用的本地脚本文件内容哈希；
> - `local_deps_sha256`：workspace 子包与 `file:` / `link:` 本地路径依赖列表及对应 manifest 哈希；
> - `runtime_key`：显式包含操作系统、CPU 架构、libc 与运行时 ABI。

### 2.3 核心数据结构定义（Python Dataclass）

```python
from __future__ import annotations
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Optional

class NodeKind(str, Enum):
    RUNTIME = "runtime"
    DEP_ROOT = "dep_root"
    BUILD_ARTIFACT = "build_artifact"
    INCREMENTAL_DELTA = "incremental_delta"

class NodeState(str, Enum):
    ABSENT = "absent"
    BUILDING = "building"
    READY = "ready"
    EVICTED = "evicted"

@dataclass(frozen=True)
class ResourceSpec:
    node_id: str                       # kind 前缀 + SHA-256 前 24 位
    kind: NodeKind
    repo_family: str                   # 例如 "advplyr/audiobookshelf"
    dep_root: str                      # 例如 ".", "client"
    runtime_key: str
    input_fingerprint: str             # 完整规范化输入闭包哈希
    pm_configs_hash: str               # .npmrc / .yarnrc.yml 等配置哈希
    lifecycle_scripts_hash: str        # preinstall/install/postinstall/prepare 闭包哈希
    local_deps_hash: str               # workspace / file: / link: 依赖哈希
    lockfile_packages: frozenset[str]  # (pkg@ver) 集合，用于候选父层相似度初筛
    install_cmd: tuple[str, ...]
    supports_incremental: bool         # 默认保守为 False，仅通过安全检查的 PM/命令置 True
    required_parent_ids: tuple[str, ...] = ()

@dataclass
class ResourceNode:
    spec: ResourceSpec
    state: NodeState = NodeState.ABSENT
    physical_parent_id: Optional[str] = None
    overlay_depth: int = 0             # 0=平坦层, 1..max_overlay_depth=叠层深度
    disk_path: Optional[Path] = None
    # 明确区分三种字节计量（修复 du -sb 误计表观大小问题）
    logical_bytes: int = 0             # 逻辑表观大小（仅作诊断）
    allocated_bytes: int = 0           # 实际分配物理块字节 (st_blocks * 512 / du --block-size=1)
    active_pins: int = 0               # 正被活跃沙箱或构建引用的计数（>0 禁止驱逐）
    prefetch_pin_until: float = 0.0    # 后台预取保护截止时间戳（消费后立刻清零）
    last_access_ts: float = 0.0
    access_count: int = 0
    children_physical: set[str] = field(default_factory=set)

@dataclass(frozen=True)
class ProfilePlan:
    profile_id: str
    repo_family: str
    commit: str
    source_path: Path
    ordered_node_ids: tuple[str, ...]  # 拓扑序所需就绪节点
```

### 2.4 物理存储精确计量与增量叠层安全规则

1. **三层字节计量与真实可释放字节（修复 `du -sb` 问题）**：
   - `logical_bytes`：所有文件 `st_size` 之和（表观大小，仅作日志参考，**不参与缓存预算与驱逐计算**）。
   - `allocated_bytes`：遍历目录累加唯一 inode 的 `st_blocks * 512`（等价于 GNU `du --block-size=1 -s`，**严禁加 `-b` / `--apparent-size`**），反映文件系统的实际块分配；若底层使用 XFS reflink 产生跨对象块共享，优先通过 `FIEMAP` / 独立物理层隔离（确保每个已发布只读层内部无跨层 reflink 共享块）来保证 `allocated_bytes` 具备严格可加性。
   - `reclaimable_bytes(S)`：对物理闭合且全部零 Pin 的候选集合 $S$，精确计算删除 $S$ 后实际归还给存储池的物理字节 $\sum_{u \in S} \text{node}[u].\text{allocated\_bytes}$，**绝不把仍被未驱逐子层引用的共享父层字节计入可释放空间**；并周期性用 `os.statvfs(store_root)` 实际空闲增量核验，防止账本漂移。
2. **增量构建语义等价守卫（强化验证，不仅查隐藏锁文件）**：
   - 仅当目标节点 $u$ 与候选父层 $p$ 满足 **全部 4 条前置门槛** 时才允许进入 `INCREMENTAL_DELTA`：
     1. `u.spec.pm_configs_hash == p.spec.pm_configs_hash`（PM 配置未变）；
     2. `u.spec.lifecycle_scripts_hash == p.spec.lifecycle_scripts_hash`（`postinstall`/`prepare` 脚本及输入文件未变，防止隐藏源码读取造成产物陈旧）；
     3. `u.spec.local_deps_hash == p.spec.local_deps_hash`（workspace 与本地路径依赖未变）；
     4. 包管理器支持受控增量且不会删除已有目录（`pnpm install --frozen-lockfile`、`yarn install --immutable`、`uv sync --frozen`；对于 `npm ci`，默认走干净全量构建，仅当配置显式开启 `npm_incremental_compat=True` 时使用目标 Commit B 的完整源码、manifest 与 lockfile 挂载在合并视图上运行受控增量安装）。
   - **构建后多层验证（任一失败立即作废并回退干净全量构建）**：
     - 在**完整合并视图**上同时校验：① 包版本树与目标 Commit B 锁文件完全一致（无缺包、无版本错配、无孤儿残留包）；② 关键生成物/二进制插件目录的清单与摘要校验；③ 验收阶段对抽样多 commit 对与独立干净构建执行端到端测试输出比对验证。
3. **叠层深度上限与 Copy-Up 膨胀扁平化**：
   - 限制物理叠层深度 $\le$ `cfg.max_overlay_depth`（初始工程默认 `2`，可配置），叠加 rollout 私有 `upperdir` 后总层数 $\le 4$。
   - 构建结束后检查 `delta.allocated_bytes / parent.allocated_bytes`：若超过 `cfg.compaction_ratio`（初始工程默认 `0.60`，可配置），自动执行**扁平化合并**生成独立 `depth=0` 平坦层（并提前预留扁平化峰值空间，见第 4.2 节），解除对父层的物理绑定。

### 2.5 Resource Graph 对外接口契约
- `resolve_profile(profile_manifest) -> ProfilePlan`：解析配置与完整输入闭包，注册节点与依赖边。
- `acquire_or_pin_ready(node_ids) -> tuple[bool, list[str]]`：**原子操作（图锁内完成）**——若全部 `node_ids` 均为 `READY`，立即将它们的 `active_pins += 1`、清零 `prefetch_pin_until` 并返回 `(True, [])`；否则不修改任何 pin 并返回缺失节点列表（彻底消除检查与 Pin 之间的 TOCTOU 竞态）。
- `unpin(node_ids, kind="active" | "prefetch")`：原子释放引用计数。
- `find_candidate_parents(target_node_id, min_jaccard=None) -> list[tuple[str, float]]`：筛选满足 `repo_family / dep_root / runtime_key / pm_configs_hash / lifecycle_scripts_hash / local_deps_hash` 全部匹配、`state == READY`、`overlay_depth < cfg.max_overlay_depth` 且 `Jaccard >= cfg.parent_min_jaccard`（初始默认 `0.35`，可配置）的候选父层。
- `get_mount_stack(node_id) -> list[Path]`：返回按从顶到底排序的只读 `lowerdir` 列表。
- `enumerate_evictable_candidates() -> list[set[str]]`：枚举所有满足物理依赖闭包且所有节点 `active_pins == 0` 且 `now >= prefetch_pin_until` 的合法可驱逐闭合集合。

---

## 3. 组件二：CostDB（在线被动成本模型与联合决策引擎）

### 3.1 核心定位与职责演进
先前的单版本 W30 离线反事实穷举模拟（在固定耗时假设下遍历全部 $7!=5{,}040$ 种后台准备顺序）表明，在该特定时间线上仅重排后台顺序的模拟上限仅约 4.7%–6.5%。因此 **NodeLite V3 将 CostDB 的重心转向更高价值的「联合缓存保留与构建路径决策」**，并通过在线被动遥测免除繁重的离线预压测：
- **决策 A（核心，P0）**：**基于仿真关键路径增量的图感知联合驱逐（`F11-E`）**——决定有限磁盘下保留和淘汰哪些共享对象集合；
- **决策 B（P1）**：**候选集合中预测成本最低的父环境选择**——决定增量叠层还是干净全量构建；
- **决策 C（P1）**：**支持并发前台的滚动 Makespan 后台派发**——决定下一个后台准备动作以降低无法隐藏的前台等待。

### 3.2 在线被动遥测与冷启动先验

#### 3.2.1 SQLite + 内存热表（按仓库/动作聚合，不按单题 ID）
```sql
CREATE TABLE cost_stats (
    repo_family      TEXT NOT NULL,
    dep_root         TEXT NOT NULL,
    action_kind      TEXT NOT NULL, -- 'cold_build' | 'warm_cache_build' | 'delta_build' | 'build_artifact' | 'attach' | 'test' | 'cleanup'
    pm_name          TEXT NOT NULL,
    n_samples        INTEGER NOT NULL DEFAULT 0,
    ewma_ms          REAL NOT NULL,
    p50_ms           REAL NOT NULL,
    p90_ms           REAL NOT NULL,
    avg_alloc_bytes  REAL NOT NULL, -- 实际 allocated_bytes 均值
    avg_copyup_ratio REAL NOT NULL DEFAULT 0.0,
    updated_at       REAL NOT NULL,
    PRIMARY KEY (repo_family, dep_root, action_kind, pm_name)
);
```

#### 3.2.2 冷启动静态先验（`n_samples == 0` 时返回，参数均可配置）
- 全量构建先验：$\widehat{T}_{\text{fresh}}^{(0)} = c_0(\text{pm}) + c_1(\text{pm}) \cdot N_{\text{pkgs}} + c_2 \cdot \mathbb{I}[\text{has\_build\_or\_codegen}]$（初始工程默认值：`c0=4000ms, c1=18ms, c2=35000ms`）；
- 增量构建先验（给定相似度 $J$）：$\widehat{T}_{\text{delta}}^{(0)}(A \to B) = \max(c_{\min},\; (1 - J) \cdot \widehat{T}_{\text{fresh}}(B) + c_{\text{overhead}}(\text{pm}))$；
- 单测/挂载/清理先验：默认 `test=3000ms, attach=150ms, cleanup=100ms`，首次执行后立刻切为实测 EWMA。

---

### 3.3 统一底座：多并发前台 Makespan 离散事件仿真器（修复串行局限）

为了同时支持**单前台串行队列（$F=1$）**与**真实多并发 RL Batch（$F=32 / 64 / 128$）**，CostDB 内置一个毫秒级离散事件仿真器 `simulate_makespan(resident_set, window_tasks, fg_slots_free, bg_slots_free, first_bg_action=None)`：

- **输入**：
  - 当前驻留节点集合 $\mathcal{R}$；
  - 可见窗口任务列表 $W = \{i\}$，每项包含任务释放时刻 $a_i$（同 RL Batch 中所有任务可设为同一释放时刻 $a_i = t_{\text{batch}}$；流式到达队列按真实到达时刻）与逻辑依赖集合 $\text{plan}(i)$；
  - $F$ 个前台并发执行槽位的当前预计空闲时刻数组 `fg_free[0..F-1]`；
  - $k$ 个后台准备工位的当前预计空闲时刻数组 `bg_free[0..k-1]`（包含已在途构建节点的预计完成时刻 $r_u$）。
- **前向推演规则**：
  1. 后台工位在空出时按 `first_bg_action`（若指定）及后续 `first-need` 顺序领取未就绪且未在途的节点 $u$，使用 Single-Flight 去重（**窗口内同一节点只构建一次，所有引用该节点的任务共享同一个就绪时刻 $r_u$**！），更新 $r_u = \text{bg\_free}[b^*] + \widehat{T}_{\text{build}}(u \mid \mathcal{R})$；
  2. 前台任务 $i$ 分配到最早空闲的前台槽位 $w_i$，其开始时刻与完成时刻为：
     $$r_i = \max_{u \in \text{plan}(i)} r_u, \qquad s_i = \max\big(a_i,\; \operatorname{free}(w_i),\; r_i\big)$$
     $$f_i = s_i + \widehat{t}_i^{\text{attach}} + \widehat{t}_i^{\text{exec}} + \widehat{t}_i^{\text{cleanup}}$$
  3. 更新 $\operatorname{free}(w_i) \leftarrow f_i$；最终窗口/同步 RL Batch 的预计完成时间为：
     $$\widehat{T}_{\text{makespan}}(\mathcal{R}, W) = \max_{i \in W} f_i$$
  *(当 $F=1$ 且 $a_i = 0$ 时，该模型自然退化为串行 FIFO 公式 $s_i = \max(f_{i-1}, r_i)$。)*

---

### 3.4 决策 A：图感知 + 成本感知联合缓存驱逐（`F11-E`，修复重复计算问题）

当物理空间需要驱逐时，对合法可驱逐闭合集合 $S \in \mathcal{C}_{\text{evict}}$ 定义单位物理字节的关键路径保护价值：

$$\operatorname{Value}(S) = \frac{\mathbb{E}\big[\Delta T_{\mathrm{crit\_wait}}(S)\big]}{\operatorname{ReclaimBytes}_{\mathrm{phys}}(S)}$$

为彻底消除“窗口内多次重复请求同一对象被重复乘以重建耗时”的错误，分子 $\mathbb{E}[\Delta T_{\mathrm{crit\_wait}}(S)]$ 拆分为**窗口内精确仿真项**与**窗口外长期期望项**两段：

$$\mathbb{E}\big[\Delta T_{\mathrm{crit\_wait}}(S)\big] = \underbrace{\Big(\widehat{T}_{\text{makespan}}(\mathcal{R} \setminus S,\; W) - \widehat{T}_{\text{makespan}}(\mathcal{R},\; W)\Big)}_{\text{窗口 } W \text{ 内精确仿真增量 }\Delta T_{\text{window}}(S)} \;+\; \underbrace{\sum_{u \in S} p_{\text{oob}}(u) \cdot \widehat{T}_{\text{rebuild}}(u \mid \mathcal{R} \setminus S) \cdot \rho_{\text{oob}}(u)}_{\text{窗口 } W \text{ 之外的单次期望暴露重建损失}}$$

- **为什么彻底解决了重复计算？**
  - 若对象 A（重建 12s）在窗口 $W$ 内被 10 个任务请求，仿真器严格模拟 Single-Flight + 复用，仅在第一次缺失时构建一次（计入 $\le 12\text{s}$ 关键路径影响，而非 $10 \times 12\text{s} = 120\text{s}$），同时自动计入 P2 后台并行覆盖、多任务等待重叠和资源共享！
  - 窗口 $W$ 之外的长期项仅以衰减再访概率 $p_{\text{oob}}(u) = 1 - \exp(-\hat{\lambda}_u H_{\text{oob}}) \in [0, 1]$（其中 $\hat{\lambda}_u$ 为该节点或其依赖家族的历史到达率，$H_{\text{oob}}$ 为配置前瞻时长，默认 `300s`）乘以单次重建耗时与后台暴露系数 $\rho_{\text{oob}}(u) = \min(1.0,\; \widehat{T}_{\text{rebuild}}(u) / T_{\text{hide\_cap}})$，绝不重复叠乘。
- **两阶段计算加速（保持毫秒级决策）**：
  1. **粗筛**：若 $|\mathcal{C}_{\text{evict}}| > M_{\text{evict}}$（默认 `24`），先用无重复计数的单次重建上界 $\frac{\sum_{u \in S} \mathbb{I}[u \in W] \widehat{T}_{\text{rebuild}}(u) + \text{oob}(u)}{\operatorname{ReclaimBytes}_{\text{phys}}(S)}$ 筛出价值最低的前 $M_{\text{evict}}$ 个候选集合；
  2. **精算**：对粗筛集合逐一运行 `simulate_makespan` 计算精确 $\operatorname{Value}(S)$，选取 `argmin Value(S)` 执行驱逐。

---

### 3.5 决策 B：候选集合中预测成本最低的父环境选择

当节点 $u$ 满足第 2.4 节全部增量安全门槛且 `cfg.enable_rg_incremental == True` 时：
1. 调用 `rg.find_candidate_parents(u.node_id)` 获取驻留候选父层列表；
2. 对比各候选父层的预测增量成本与干净全量构建成本：
   $$\operatorname{Cost}(p_i \to u) = \widehat{T}_{\text{delta}}(p_i \to u) + \lambda_{\text{depth}} \cdot (\text{depth}(p_i) + 1), \qquad \operatorname{Cost}(\varnothing \to u) = \widehat{T}_{\text{warm\_cache\_build}}(u)$$
3. 选取预测成本最低的父层 $p^*$：仅当 $\operatorname{Cost}(p^* \to u) < (1 - \delta_{\text{inc}}) \cdot \operatorname{Cost}(\varnothing \to u)$（初始工程默认门槛 $\delta_{\text{inc}} = 0.15$，可配置）时选择增量叠层，否则回退干净全量构建。

---

### 3.6 决策 C：滚动 Makespan 后台派发（支持并发前台）

当后台 $k$ 个工位出现空闲，且可见窗口 $W$ 存在拓扑可执行的未就绪节点集合 $\mathcal{A}$ 时：
1. 选取紧凑候选集 $\mathcal{A}_{\text{cand}}$（按 First-Need 前 $M_1=6$ 与按预计构建耗时最大前 $M_2=4$ 的并集，均需通过依赖就绪检查）；
2. 对每个 $a \in \mathcal{A}_{\text{cand}}$ 调用第 3.3 节的并发仿真器计算 $\widehat{T}_{\text{makespan}}(\mathcal{R}, W;\; \text{first\_bg}=a)$；
3. 记默认 `first-need` 动作为 $a_{\text{fn}}$、最优候选为 $a^* = \arg\min_{a \in \mathcal{A}_{\text{cand}}} \widehat{T}_{\text{makespan}}(a)$：
   - 仅当 $\widehat{T}_{\text{makespan}}(a_{\text{fn}}) - \widehat{T}_{\text{makespan}}(a^*) > \max(\Delta_{\text{abs}},\; \Delta_{\text{rel}} \cdot \widehat{T}_{\text{makespan}}(a_{\text{fn}}))$（初始默认 $\Delta_{\text{abs}} = 2.0\text{s},\; \Delta_{\text{rel}} = 0.02$，可配置）时改派 $a^*$，以降低预测误差引起的无效调度与抖动；否则坚持 `first-need`。

---

## 4. 组件三：P2（有界后台流水线预准备引擎）

### 4.1 流水线并发与 Single-Flight 机制
- **零全局屏障**：队列首任务缺失节点立即同步构建并启动前台，同时唤醒后台 $k$ 个工位（默认 $k=2$，可配置）持续按 CostDB 决策异步预准备可见窗口 $W$ 内的后续节点。
- **Single-Flight 去重**：维护锁保护的 `inflight: dict[str, Future]`，前台 `ensure_ready` 与后台 `dispatch` 对同一 `node_id` 严格复用唯一一次构建。
- **原生单遍缓存**：共享受控原生包管理器缓存目录（`npm_config_cache` / `YARN_CACHE_FOLDER` / `PNPM_STORE_DIR` / `UV_CACHE_DIR` / `CCACHE_DIR`），不额外搭建代理转发层。

### 4.2 原子空间预算账本与防死锁协议（修复并发超限与 Pin 死锁）

为彻底消除并发构建导致的容量超限与父子 Pin 死锁，P2 内置受全局单锁 `budget_lock` 保护的 **Atomic Space Ledger**：

```python
@dataclass
class SpaceLedger:
    budget_bytes: int                           # 硬物理容量上限 B_max
    reservations: dict[str, int]                # build_tx_id -> 当前预留峰值字节 (含 staging / 扁平化峰值)
```

- **硬约束**：任意时刻必须严格满足：
  $$\text{rg.total\_allocated\_bytes()} + \sum \text{ledger.reservations.values()} \le \text{budget\_bytes}$$
- **原子预留流程 `try_reserve_and_evict(tx_id, est_bytes, allow_cancel_prefetch=True)`**：
  1. 在 `budget_lock` 内检查当前已用 + 已预留 + `est_bytes` 是否超限（若计划执行增量构建且可能触发扁平化，按 `max(est_delta, parent_bytes + est_delta)` 预留峰值空间；全量构建按 `1.2 * est_fresh_bytes` 预留）；
  2. 若超限，在锁内循环调用 CostDB `F11-E` 驱逐合法候选集合直至满足空间需求（目标是留出 `5%` 缓冲水位）；
  3. **死锁解除协议（当所有现有对象均被 Pin、无法腾出空间时）**：
     - **步骤 1**：若当前申请方是**前台同步任务**，立即取消非关键的**后台预取任务**（释放其 `reservations` 与 `prefetch_pin`），重新尝试驱逐；
     - **步骤 2**：若当前是**增量构建**导致父层被 Pin 住而空间不足（例如重型父层占 90% 预算、子层需 20% 预算），立即**放弃增量模式、释放父层 `active_pin`**，改为等待活跃前台释放后执行干净全量构建（或直接降级全量构建）；
     - **步骤 3**：若单次构建的 `est_bytes` 本身就超过整个 `budget_bytes`，绝不无限死等，直接抛出显式 `BudgetExceededError` 并记录告警；
     - **步骤 4**：若因并发前台全部活跃占满预算，进入带超时（`cfg.space_wait_timeout_s`）的条件变量等待队列，任一前台 `release_sandbox` 释放 pin 后唤醒重试。
- **单次构建生命周期**：
  1. 若走增量模式，先通过 `rg.acquire_or_pin_ready([parent_id])` 原子 Pin 住父层（若父层恰好已被驱逐，立即重选父层或回退全量构建）；
  2. 调用 `ledger.try_reserve_and_evict(...)` 原子预留空间；
  3. 在 `staging/<node_id>-<tx_id>/` 中构建（增量模式需挂载父层只读栈 + 注入目标 Commit B 的源码/manifest/lockfile；必要时轻量 `git init -q`）；
  4. 执行第 2.4 节语义校验；失败则清理 staging 并无缝回退干净全量构建；
  5. 若需扁平化，在已预留峰值空间内合并输出 `depth=0` 平坦层；
  6. 实测真实 `allocated_bytes`，原子 `os.replace` 发布到 `store/layers/<node_id>`；
  7. 在图锁与预算锁内原子完成：`state = READY`、登记 `allocated_bytes`、设置 `prefetch_pin`（仅后台预取）、释放 `ledger.reservations[tx_id]` 与父层 `active_pin`；
  8. 向 CostDB 上报被动遥测 `observe(...)`；任何异常路径在 `finally` 中强制卸载、清 staging、释放所有 reservation 与 pin。

---

## 5. 执行底座：CoW 沙箱运行时与统一接口

### 5.1 三种可插拔隔离后端（实现 `SandboxBackend` 抽象基类）

| 后端模式 | 适用环境 | 核心机制 |
|---|---|---|
| **`PrivilegedOverlayBackend`（默认）** | 独立 CPU 执行机（有 `CAP_SYS_ADMIN`） | XFS `cp --reflink=auto`（或整仓 OverlayFS）+ `mount -t overlay` 多层只读 `lowerdir` + 私有 `upperdir/workdir` + `unshare --pid --fork --mount-proc` |
| **`RootlessBwrapBackend`（无 root 默认）** | 共享 GPU 集群（无 Docker、无 root） | `bwrap --unshare-pid --ro-bind / / --dev /dev --proc /proc --overlay-src <L1> [--overlay-src <L2>] --overlay <up> <wk> <target>` |
| **`ThinDockerBackend`（P2 可选强隔离）** | 强合规或需完整系统服务/特殊内核依赖场景 | 公共薄基础镜像（如 `node:18-slim`）+ 宿主机预拼装 CoW 目录 `-v` 绑定挂载进 `/testbed` |

### 5.2 沙箱生命周期（`start` / `exec` / `cleanup`）
- **`start(plan, bug_patch="")`**：调用 `p2.ensure_ready_and_pin(plan)`（原子确保就绪并拿到全部 `active_pins`）→ 组装私有源码与构建产物层 → 多层 OverlayFS 只读挂载依赖根 → 若需 git 操作则 `git init -q` 且强制在 `.git/info/exclude` 排除 `node_modules/` 与 `**/node_modules/` → 应用 `bug_patch` → 注入统一确定性环境变量（含 `TZ=UTC`、`LC_ALL=C.UTF-8`、私有 `$HOME/$TMPDIR`）。
- **`exec(cmd, timeout=60)`**：在隔离命名空间执行命令并返回 `(rc, stdout, stderr, wall_ms, timed_out)`；记录被动遥测。
- **`cleanup()`**：杀残留进程组 → 卸载全部 OverlayFS 挂载点（`umount -l` 兜底）→ 删除私有 `upperdir / workdir / workspace` → 调用 `rg.unpin(plan.ordered_node_ids, kind="active")` 并唤醒预算等待队列。

---

## 6. 代码工程结构、独立开关与实施优先级

### 6.1 模块目录结构（Python $\ge 3.10$）

```text
nodelite_v3/
├── config.py              # 全局配置与独立组件开关（见 6.2 节）
├── models.py              # NodeKind, NodeState, ResourceSpec, ResourceNode, ProfilePlan, ExecResult
├── fingerprinting.py      # 完整输入闭包哈希（lockfile / manifest / .npmrc / lifecycle scripts / local deps / ABI）
├── storage_meter.py       # 精确物理空间计量（allocated_bytes / reclaimable_bytes / statvfs 校准）
├── resource_graph.py      # 组件一：ResourceGraph（DAG、原子 acquire_or_pin_ready、闭包可释放字节、候选父层）
├── costdb.py              # 组件二：CostDB（SQLite+EWMA、并发 Makespan 仿真器、F11-E 驱逐、父层选择、滚动派发）
├── pipeline_p2.py         # 组件三：P2Pipeline（SpaceLedger 原子预算、防死锁协议、Single-Flight、原子发布、回退与扁平化）
├── runtime/
│   ├── base.py            # SandboxBackend 抽象基类
│   ├── overlay_priv.py    # PrivilegedOverlayBackend
│   ├── overlay_bwrap.py   # RootlessBwrapBackend
│   └── thin_docker.py     # ThinDockerBackend
├── parsers.py             # Mocha JSON / Jest --outputFile JSON / Pytest 解析器
├── server.py              # 批量 HTTP/443 执行服务端（/health, /window/register, /batch/{create,exec,evaluate,close}）
└── tests/
    └── test_v3_suite.py   # 必过 10 项核心验收测试（见第 7 节）
```

### 6.2 独立组件开关规范（`config.py`）
为保证任意组合消融（`B7-OD / B7+P2 / F00 / F10 / F01 / F11 / F11-E`）均可通过纯配置一键切换且共用同一执行与计时路径，`NodeLiteConfig` **必须提供以下独立开关与可配参数**：

```python
@dataclass
class NodeLiteConfig:
    store_root: Path
    cache_budget_bytes: int               # 硬物理存储上限 B_max
    backend_mode: str = "overlay_priv"    # "overlay_priv" | "overlay_bwrap" | "thin_docker"
    fg_concurrency: int = 1               # 前台并发槽位数 F（1=串行FIFO, 32/64/128=并发RL）
    bg_workers: int = 2                   # 后台准备工位数 k（0 表示关闭 P2 后台准备）

    # 独立功能开关（严格解耦，区分 F11 与 F11-E）
    use_whole_tree_view: bool = False     # True=退化为整仓单层模式 (B7)
    enable_p2: bool = True                # P2 后台流水线
    enable_rg_exact: bool = True          # Resource Graph 精确子对象（依赖根/构建产物）复用
    enable_rg_incremental: bool = True    # Resource Graph 多层 OverlayFS 增量叠层
    npm_incremental_compat: bool = False  # npm ci 受控增量兼容模式（默认 False 保守回退）
    enable_costdb_dispatch: bool = True   # CostDB 滚动 Makespan 后台派发（False=first-need）
    eviction_policy: str = "f11_e"        # "lru" | "gdsf" | "f11_e"（图感知+仿真关键路径驱逐）

    # 初始工程默认阈值（均支持配置调优，不硬编码为理论最优）
    max_overlay_depth: int = 2
    compaction_ratio: float = 0.60
    parent_min_jaccard: float = 0.35
    incremental_gain_margin: float = 0.15
    dispatch_hysteresis_abs_s: float = 2.0
    dispatch_hysteresis_rel: float = 0.02
    oob_horizon_s: float = 300.0
    hide_cap_s: float = 30.0
    space_wait_timeout_s: float = 300.0
```

### 6.3 推荐开发实施优先级

| 优先级 | 模块 | 交付目标 |
|---|---|---|
| **P0** | `fingerprinting` + `storage_meter` + `resource_graph`（精确对象复用） | 跨 commit 精确跳过未变依赖根与构建产物；精确物理字节与原子 Pin |
| **P0** | `pipeline_p2`（含 `SpaceLedger` 原子预留与防死锁）+ `overlay_priv` / `overlay_bwrap` | 保留已有 CoW 与 P2 稳定收益，杜绝并发爆盘与竞态 |
| **P0** | `costdb`（在线 EWMA + 并发 Makespan 仿真器 + **`F11-E` 联合驱逐**） | 落地核心三组件耦合假设，支持 `lru / gdsf / f11_e` 一键对比 |
| **P1** | `INCREMENTAL_DELTA` 多层叠层 + 完整等价性校验/回退 + 父层选择 | 降低多 commit 切换构建耗时与物理占盘 |
| **P1** | `CostDB` 并发滚动 Makespan 后台派发 | 在 $F \ge 1$ 并发前台下减少无法隐藏的前台等待 |
| **P2** | `ThinDockerBackend` + 跨语言适配器（Python/C/C++）+ `server.py` | 补齐强隔离部署兼容性与跨语言泛化 |

---

## 7. 实现完成度验收清单（10 项必过自测）

实现完成后，`tests/test_v3_suite.py` 必须全部通过以下 **10 项自动化验收测试**：

1. **CoW 写隔离测试（Privileged & Rootless `bwrap`）**：Rollout A 篡改并删除 `node_modules` 内真实文件；验证 Rollout A 可见修改，只读 `lowerdir` 与并发/后续 Rollout B 的文件 SHA-256 未受污染。
2. **精确子对象跨 Commit 复用测试**：构造两个不同 commit（仅改代码或仅改单个子根，另一子根输入闭包一致），验证未变子根与构建产物 **0 次重建** 直接命中复用。
3. **多层叠层深度上限与自动扁平化测试**：验证 `depth=0 -> 1 -> 2` 挂载读取与 whiteout 隔离正确；第 3 层请求自动阻断叠加；`delta / parent > 0.60` 自动触发扁平化压缩。
4. **完整输入闭包失效与 `npm ci` 回退测试**：分别修改 `.npmrc`、`postinstall` 脚本内容、workspace 本地依赖、`package-lock.json`，验证 `input_fingerprint` 必然变化且阻止错误增量复用；验证 `npm ci` 默认安全全量构建及校验失败自动清理回退。
5. **物理字节计量准确性测试**：构造含稀疏文件或硬链接的目录，验证 `storage_meter` 报告的 `allocated_bytes` 匹配 `st_blocks * 512`（非表观大小），且与 `statvfs` 实际释放量一致。
6. **并发空间预算原子性与防死锁测试**：设 `budget = 1000 MB`、已占 `700 MB`，2 个后台 Worker 并发请求各 `200 MB` 构建，断言绝不突破 `1000 MB` 上限；再构造 `900 MB` 父层被 Pin + `200 MB` 增量请求场景，验证死锁解除协议触发（取消非关键预取或释放父层回退重规划），不发生永久挂起。
7. **Single-Flight 与原子 `acquire_or_pin_ready` 竞态测试**：8 线程并发请求同一缺失节点断言仅构建 1 次；同时压测前台 `acquire_or_pin_ready` 与后台高频 `evict` 并发交错，断言 0 次读到已删目录错误。
8. **`F11-E` 驱逐防重复计算与 P2 暴露折扣测试**：
   - 验证同大小对象 A（窗口内请求 10 次、重建 12s）与 B（请求 1 次、重建 60s）在可单飞复用条件下，优先保留 **B** 而非被 $10 \times 12\text{s}$ 误导保留 A；
   - 验证同大小对象 C（重建 100s，P2 可覆盖 95s → 暴露 5s）与 D（重建 40s，P2 覆盖 0s → 暴露 40s），优先保留 **D**；
   - 验证删除共享父层的 1 个子层时，`reclaimable_bytes` 仅计该子层物理字节。
9. **并发前台 Makespan 调度测试（$F=1$ 与 $F=16$）**：验证 $F=1$ 下面对前序小任务阻塞场景不会盲目插队，面对全局 makespan 缩短超滞后门槛时正确改派；验证 $F=16$ 同步 RL Batch 场景下仿真器准确估算 `max_i f_i`。
10. **开关矩阵与高并发冒烟测试**：验证通过纯 `NodeLiteConfig` 开关可无错实例化并运行 `B7-OD / B7+P2 / F00 / F10 / F01 / F11 / F11-E` 全部 7 种模式；验证 `N=32` 并发 `create -> exec -> close` 全部通过（含 `TZ=UTC` 与 `.git/info/exclude` 校验），退出后残留挂载点 = 0、残留 `active_pins` = 0、残留 `reservations` = 0。
