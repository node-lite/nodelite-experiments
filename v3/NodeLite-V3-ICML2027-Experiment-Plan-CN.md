# NodeLite V3（ICML 2027）完整实验设计与零上下文执行手册

> **文档用途**：本文件是 **NodeLite V3** 投稿 ICML 2027 的**唯一权威实验执行规范**，完整定义 **Exp. 1 – Exp. 6** 全部六大实验。
> **阅读与使用约定**：
> 1. 每一项实验均**首先给出可直接填数入论文的标准表格模板**（明确纵轴/横轴、单位、聚合统计口径、脚注规范；已实测且符合最终协议的锚点数据标注 `✅`，开发诊断数据标注 `🔧 Dev`，待跑数据标注 `[TODO]`）。
> 2. 紧随表格之后给出**零上下文可执行操作手册**（精确机器、路径、配置开关、数据集、命令行、输出 JSON Schema、验证门禁与防坑条目），任何无历史对话上下文的 Coding Agent 均可直接按步骤复现并填表。
> 3. **科学诚实铁律**：严禁编造或跨实验推算任何数字；严禁将开发调参种子 `seed=2027` 混入正式留出测试主表（正式测试统一使用冻结后的留出种子 **`2028, 2029, 2030`**）；严禁隐藏任何负面消融或适用边界结果。

---

## 0. 零上下文启动指南：定位、资产索引与执行排期

### 0.1 论文核心定位与三大贡献
- **论文定位**：**以 JS/TS 生态作为深度核心评估主线，以 Python 与 C/C++ 作为跨语言泛化验证**（不对三种语言机械重复完整 20 格矩阵）。
- **核心研究问题**：*在有限物理存储与计算资源下，面对大量具有跨版本依赖重叠的 Coding Agent RL 环境任务，如何通过跨版本资源图复用、关键路径感知缓存管理与流水线提前准备，联合最小化环境等待与 GPU 空闲成本？*
- **三大紧耦合组件（默认主线配置：`enable_p2=True, enable_rg_exact=True, enable_rg_incremental=True, enable_costdb_parent_select=True, enable_costdb_dispatch=False, eviction_policy="f11_e"`）**：
  1. **P2（Pipelined Environment Preparation）**：有界后台工位（`k=2`）提前准备未来可见窗口内的环境、Single-Flight 去重与原子空间账本（`SpaceLedger`），将无法避免的构建时间与 Agent 执行重叠。
  2. **Resource Graph（Cross-Version Resource Reuse）**：内容寻址只读 OverlayFS 分层 DAG（`DEP_ROOT` / `BUILD_ARTIFACT` / 有界 `INCREMENTAL_DELTA`，`max_overlay_depth <= 2`、`compaction_ratio = 0.60`）与完整输入闭包指纹（锁文件 + manifest + `.npmrc`/PM 配置 + 生命周期脚本及本地引用脚本 + workspace/local deps + 运行时 ABI），在跨 Commit 间安全复用依赖与构建产物。
  3. **CostDB（`F11-E` Graph- & Pipeline-Aware Cache Management）**：零离线采样开销的在线被动 EWMA 成本模型 + 反事实并发 Makespan 仿真驱逐（`F11-E`）+ 最低预测成本父层选择。*(注：无容量约束的 CostDB 跨步派发 `enable_costdb_dispatch=True` 在紧预算下会产生反噬，已明确收敛为负面消融对照，不再作为默认配置。)*

### 0.2 必须正面回答的三大审稿人 Kill-Tests（优先级排序）
1. **Kill-Test #1（CostDB 独立归因）**：把同样的未来任务可见窗口 $W$ 给简单启发式策略 **`Window-aware GDSF (W-GDSF)`** 后，`F11-E` 关键路径反事实仿真是否仍能稳定胜出？且在 **容量 × 并发（2×3）** 交叉控制矩阵下表现如何？
2. **Kill-Test #2（跨仓泛化与去单一仓库依赖）**：在留出种子 `2028/2029/2030` 与多构建产物负载下，**去掉 `audiobookshelf` 后**，`NodeLite V3` 与 `CostDB F11-E` 是否仍能对强基线保持稳定正向收益？且能否泛化到 Python（对比官方 MiniSandbox）与 C/C++（对比同等磁盘预算 `ccache`）？
3. **Kill-Test #3（端到端 RL GPU 小时收益）**：在**多 Commit + 有界物理缓存**的真实在线 GRPO RL 训练中，CPU 侧环境加速最终能将 GPU 空闲占比降低多少、每 GPU-hour 有效轨迹提升多少、总 GPU-hours 节省多少，且官方 Docker 独立评测的训练质量（`Pass@1` / Reward）不掉点？

### 0.3 六大实验总览与论文图表映射

| 实验 | 对应论文图表 | 核心研究问题（RQ） | 优先级 | 执行机器 | 当前状态 |
|---|---|---|---|---|---|
| **Exp. 1** | **Table 1A**（三语言 36 仓复用审计）<br>**Table 1B**（物理存储与系统开销） | RQ1：跨版本复用机会有多大？真实物理存储压缩与 CPU/RAM/I/O/网络开销如何？ | P1 | `119.8.164.136` | Table 1A 三语言已完 ✅；Table 1B 已完 JS/TS 64 仓与 `Wmulti`，补 Polyglot + 资源开销 |
| **Exp. 2** | **Table 2A**（JS/TS 主表 + **去 `audiobookshelf` 子表**）<br>**Table 2B**（容量×并发 2×3 交叉控制）<br>**Table 2C**（Python & C/C++ 跨语言泛化） | RQ2：在多 Commit 有界物理缓存下，NodeLite V3 相对 Docker / MiniSandbox(-style) / B7+P2+GDSF / P2+RG+W-GDSF 加速多少？ | **P0** | `119.8.164.136` | 仅有 Dev Seed `2027` 探索数据；冻结后补全 `2028/2029/2030` 全部主表 |
| **Exp. 3** | **Table 3A**（单版本 W30 收益边界）<br>**Table 3B**（多版本组件精细消融）<br>**Table 3C**（负面消融与超参敏感性） | RQ3：P2、RG 精确/增量复用、CostDB 父层选择、CostDB `F11-E` 驱逐各自的独立净贡献是多少？ | **P0** | `119.8.164.136` | Table 3A 已完 ✅；Table 3B/3C 待冻结后在 `2028/2029/2030` 补全 |
| **Exp. 4** | **Table 4A**（高并发扩展与无 Root `bwrap`）<br>**Table 4B**（OverlayFS 叠层深度微基准） | RQ4：高并发（至 `N=256`）与无 root 共享 GPU 集群下扩展性如何？多层叠层延迟代价多大？ | P1 | `119.8.164.136` + `cluster-4090` | Table 4A JS/TS 已完 ✅；补 Python `N=64`（官方 MiniSandbox）与 Table 4B |
| **Exp. 5** | **Table 5A**（单版本预装 RL 边界）<br>**Table 5B**（多 Commit 有界缓存真实 RL） | RQ5：接入真实在线 Coding Agent RL 后，能节省多少 GPU-hours 并保持同等训练质量？ | **P0** | GPU 集群 + `119.8.164.136`:443 | Table 5A 已完 ✅；Table 5B 为核心必补主实验 |
| **Exp. 6** | **Table 6A**（三语言语义等价与自动回退）<br>**Table 6B**（对抗失效注入与隔离审计） | RQ6：与干净/Docker 环境是否语义等价？异常增量能否自动回退？是否零写污染、零缓存超限？ | **P0** | `119.8.164.136` + `cluster-4090` | 已有 65 Patch + 240 审计 + 5/5 隔离 + 14/14 契约 ✅；补三语言全量等价与对抗注入 |

### 0.4 硬件拓扑与代码/数据绝对路径索引（严禁写入任何明文密码）

> **安全说明**：所有远端连接统一使用本地已配置免密登录的 SSH 别名或密钥，**任何脚本、日志与文档中严禁出现明文密码或 Token**。

| 节点角色 | SSH 连接目标 | 硬件规格 | 存储与环境路径 | 用途 |
|---|---|---|---|---|
| **主 CPU 沙箱执行机** | `root@119.8.164.136` | 32 vCPU / 62 GiB RAM / 2 TB XFS (`reflink=1, ftype=1`) | `/data/nodelite/`（1.8 TB 可用）；venv `/data/nodelite/venv/bin/python`；Node 18/20/22 + yarn/pnpm/npm/bun 位于 `/data/nodelite/toolchain/`；Docker 可用；支持 root 内核 OverlayFS + `unshare` | Exp. 1–4、Exp. 6 主机；Exp. 5 的远程 HTTPS 环境执行服（`:443`） |
| **无 Root GPU 节点 A** | `cluster-4090`（`147.8.181.249`） | 4×RTX 4090 / 64 vCPU / 247 GiB RAM / NVMe | `/mnt/data/users/xingkun`；无 root；`bubblewrap 0.11.1` 支持 `--overlay-src/--overlay`；可达 `119.8.164.136:443` | Exp. 4 无 root `bwrap` 复核；Exp. 5 RL 调试 |
| **大显存 GPU 节点 B** | `cluster-a100`（`147.8.181.136`） | 8×A100-80GB | 根分区 `/` 紧张，**禁止向 `/` 或 `/dev/shm` 持久化大文件**；可达 `119.8.164.136:443` | Exp. 5 正式多 Commit RL 训练（首选之一） |
| **大算力 GPU 节点 C** | `cluster-5090`（`147.8.181.250`） | 8×RTX 5090 / 384 vCPU | `/mnt/Data`；可达 `119.8.164.136:443` | Exp. 5 正式多 Commit RL 训练（首选之一） |

**核心本地/远端/Git 资产位置**：
- **本地工作区**：`/Users/xingkunyin/Documents/GitHub/pl/project 01 进行中/[ICML 2027] 网页 Agent RL 系统/`
  - 架构规格书：`NodeLite-V3-Architecture-Spec-CN.md`（Rev. 3.1）
  - 评测数据集清单：`NodeLite-V3-Evaluation-Datasets-CN.md`（方案 B）
  - 阶段 0/1 报告：`STAGE0_STAGE1_REPORT_CN.md`
  - V3 核心源码：`nodelite_v3/`（含 `config.py`、`models.py`、`storage_meter.py`、`fingerprinting.py`、`resource_graph.py`、`costdb.py`、`pipeline_p2.py`、`engine.py`、`server.py`、`parsers.py`、`runtime/{base,overlay_priv,overlay_bwrap,thin_docker}.py`、`tests/test_v3_suite.py`）
  - 已有阶段 0/1 结果与脚本：`v3_stage0_stage1_artifacts/{results,scripts,figures}/`
  - 历史 Exp. 1/3/5 资产：`ICML 2027 Paper/exp_results/`
- **执行机目录（`119.8.164.136`）**：
  - 代码根目录：`/data/nodelite/nodelite_v3/`
  - SWE-smith 源码与 W30 清单：`/data/nodelite/sources/`、`/data/nodelite/repos/experiment_result/20261127-CTDP-p6-fresh-state/input/`
  - Stage 0A 审计数据集缓存：`/data/nodelite/datasets/v3_audit/`
  - `Wmulti` JS/TS 25 Commit 源码与共享 PM 缓存：`/data/nodelite/wmulti/`（`wmulti_catalog.json`、`shared_pm_cache/`）
  - 正式 ICML 结果统一输出目录（新建）：`/data/nodelite/results/icml2027_final/`
- **GitHub 归档仓库**：`https://github.com/node-lite/nodelite-experiments`（`main` 分支 `v3/` 目录）

**当前代码已就绪状态（切勿重复造轮子）**：
- `nodelite_v3/` **已完成**：`enable_costdb_parent_select` 独立开关（`test_11`）、严格 `pnpm` 合并视图与断链/版本校验（`test_12`）、Python 多语言闭包指纹与可重定位 `venv` + 原生扩展构建器（`test_13`）、C/C++ 闭包指纹与有界 `ccache` 公平构建器（`test_14`）。
- Stage 0A 三语言跨 Commit 静态审计 **已完成 36 仓 / 1,205 次切换**：JS/TS 13 仓（`v3_stage0a_multicommit_audit.json`）+ Python 16 仓与 C/C++ 7 仓（`v3_stage0a_polyglot_audit.json`）。

---

## 1. Phase 0：冻结算法前必做的 4 项代码补丁与冻结门禁

> **强制铁律**：以下 4 项补丁必须全部在跑任何留出测试种子（`2028, 2029, 2030`）**之前**完成并验证通过；一旦通过门禁并打标签 `v3-icml-frozen`，**严禁再根据 `2028/2029/2030` 的表现修改任何启发式阈值或算法逻辑**（`beta_work=0.20`、`max_overlay_depth=2`、`compaction_ratio=0.60`、`parent_min_jaccard=0.35` 等保持冻结）。

### Patch 1：实现 `Window-aware GDSF`（`eviction_policy="w_gdsf"`）强基线
- **目标**：消除审稿人“F11-E 只是因为能看到未来窗口 $W$ 才赢 GDSF”的质疑，给简单启发式 GDSF 提供与 `F11-E` **完全相同的未来可见窗口 $W$**。
- **修改文件**：
  1. `nodelite_v3/config.py`：
     - 将 `eviction_policy` 合法枚举扩展为 `("lru", "gdsf", "w_gdsf", "f11_e")`。
     - 在 `NodeLiteConfig.preset()` 中新增 `"P2+RG+W-GDSF"`（`use_whole_tree_view=False, enable_p2=True, enable_rg_exact=True, enable_rg_incremental=True, enable_costdb_parent_select=True, enable_costdb_dispatch=False, eviction_policy="w_gdsf"`）与 `"NodeLite-V3"`（同上仅 `eviction_policy="f11_e"`）。
  2. `nodelite_v3/costdb.py`（`select_eviction_set` 方法中 `if policy == "gdsf":` 之后新增 `if policy == "w_gdsf":` 分支）：
     - 构造当前窗口需求集合 $U_W = \bigcup_{t \in W} \text{ordered\_node\_ids}(t)$。
     - 将物理封闭可驱逐候选集 $\mathcal{C}_{\text{evict}}$ 分为两层：
       - **第 0 优先级（窗口外）**：$\mathcal{C}_{\text{out}} = \{S \in \mathcal{C}_{\text{evict}} \mid S \cap U_W = \emptyset\}$。
       - **第 1 优先级（窗口内）**：$\mathcal{C}_{\text{in}} = \{S \in \mathcal{C}_{\text{evict}} \mid S \cap U_W \neq \emptyset\}$。
     - 若 $\mathcal{C}_{\text{out}}$ 非空，仅在 $\mathcal{C}_{\text{out}}$ 中按标准 GDSF 优先级 $H(S)$ 最小者驱逐（更新老化时钟 $L \leftarrow \max(L, H(S^*))$）；仅当所有可驱逐候选均命中窗口时，才在 $\mathcal{C}_{\text{in}}$ 中按标准 GDSF $H(S)$ 最小者驱逐（或同 $H$ 时按最远窗口首次使用位置 tie-break）。
  3. `nodelite_v3/tests/test_v3_suite.py`：新增 `test_15_w_gdsf_eviction`，验证：
     - 场景 1：窗口外低成本对象必须先于窗口内对象被 `w_gdsf` 驱逐；
     - 场景 2：当窗口内存在两个对象 $A$（大重建时间但可被 P2 后台几乎完全掩盖）和 $B$（重建时间略短但处于临界路径无法被 P2 掩盖）时，`w_gdsf` 与 `f11_e` 做出可区分的决策。

### Patch 2：修复 `dayjs@de14682f` 跨零点漂移 + 核验 `svelte@b0374f88` 运行时回退 + 强制落盘失败日志
- **修改项**：
  1. 在 `/data/nodelite/wmulti/wmulti_catalog.json` 及 `stage1_build_wmulti.py` 中，将 `iamkun/dayjs` 全部 4 个 Commit 的测试命令由依赖当前系统时钟日期边界的 `test/display.test.js` 替换为无日期边界依赖的确定性单测 `./node_modules/.bin/jest 'test/parse.test.js' --ci --runInBand --silent`（或 `test/manipulate.test.js`），并确保执行环境始终注入 `TZ=UTC`、`LC_ALL=C.UTF-8`。
  2. 所有评测脚本的 `_exec()` 回调中：当 `er.rc != 0` 时，必须把**完整 `stdout` + `stderr`（至少最后 4,000 字符）与退出码、耗时、节点堆栈**写入独立失败日志文件 `failures/<run_tag>_<task_id>.log`，严禁只截断 250 字符丢弃根因。
  3. 在 `119.8.164.136` 上使用已加强的 `_validate_merged_node_modules`（`pipeline_p2.py:274-330`）实测 `sveltejs/svelte@b0374f88`（先加载同仓旧 `pnpm` 父层，再构建 `b0374f88`）：验证其增量后自动被校验拦截、触发 `fresh_fallbacks >= 1` 并以干净构建通过单测 `rc == 0`（若仍未拦截，补充对 `.pnpm` 存储中关键包解析目标的校验直至 `rc == 0`）。

### Patch 3：补齐宿主系统开销遥测与构建期峰值物理磁盘校验
- **新增模块**：`nodelite_v3/telemetry.py`（约 120 行，依赖标准库 + `resource` + `/proc` + `os.statvfs`）：
  - **进程与子进程资源监控器 `HostResourceMonitor`**（按 0.5s 后台采样线程 + `resource.getrusage(RUSAGE_CHILDREN)`）：
    - `cpu_user_s`、`cpu_sys_s`（含全部子进程）
    - `peak_rss_mb`（汇总主进程 + 子进程树 `/proc/<pid>/status` `VmRSS` 峰值）
    - `disk_read_gb`、`disk_write_gb`（统计主进程及子进程 `/proc/<pid>/io` 的 `read_bytes` / `write_bytes` 或 `rchar/wchar`；若为独立容器则读 cgroup `io.stat`）
    - `net_rx_mb`、`net_tx_mb`（采样 `/proc/net/dev` 在非回环网卡上的增量，验证热缓存场景下网络几乎为零，冷构建场景记录真实下载流量）
    - `f11e_sim_calls`、`f11e_sim_total_ms`、`ledger_lock_wait_ms`（在 `CostDB.select_eviction_set` 与 `SpaceLedger.reserve_and_evict` 中记录 `time.perf_counter()`，用于量化并发锁竞争与仿真开销！）
  - **真实构建期峰值磁盘校验**：在 `SpaceLedger` 构建 `staging_dir` 期间和压缩扁平化前，周期采样 `statvfs(store_root).f_bavail * f_frsize` 与 `staging_dir` 实际 `allocated_bytes`（`st_blocks * 512`），记录 `peak_staging_plus_store_bytes` 与 `statvfs_min_free_bytes`，写入输出 JSON。

### Patch 4：同步代码、全量验收门禁与算法冻结
在 `119.8.164.136` 上执行：
```bash
# 1. 从本地同步补丁后的 nodelite_v3 至执行机（在本地终端执行）
rsync -avz --delete \
  "/Users/xingkunyin/Documents/GitHub/pl/project 01 进行中/[ICML 2027] 网页 Agent RL 系统/nodelite_v3/" \
  root@119.8.164.136:/data/nodelite/nodelite_v3/

# 2. 在 119.8.164.136 上运行完整 15 项自动化验收测试（零警告、零残留挂载）
ssh -o ServerAliveInterval=30 root@119.8.164.136 '
  cd /data/nodelite &&
  /data/nodelite/venv/bin/python -W error::ResourceWarning -m unittest nodelite_v3/tests/test_v3_suite.py -v &&
  echo "LEFTOVER_MOUNTS=$(grep " overlay " /proc/mounts | grep "/rollouts/" | wc -l)"
'
```
**冻结通过条件**：`15/15 OK`、`0 ResourceWarning`、`LEFTOVER_MOUNTS=0`；在 `cluster-4090` 上额外运行 `test_01_cow_write_isolation`（`backend_mode="overlay_bwrap"`）通过；随后将代码提交并打 Tag `v3-icml-frozen`。

---

## 2. Exp. 1（RQ1）：跨版本复用机会、物理存储压缩与系统资源开销

### 2.1 可直接放入论文的表格模板

#### Table 1A：三语言真实基准跨 Commit 复用机会静态审计总表（36 仓，1,205 次切换）

| 语言生态 | 基准数据集 | 审计仓库数 | 抽样唯一 Commit | 跨 Commit 切换次数 | 精确 `DEP_ROOT` / 构建配置命中率 | 未命中安全增量率 (`J≥0.35` / `J≥0.70`) | 子根 / 原生扩展 / 未改源码复用特征 |
|---|---|---:|---:|---:|---:|---:|---|
| **JS / TS**（主线） | Multi-SWE-bench + SWE-PolyBench | `13` ✅ | `571` ✅ | `558` ✅ | **`19.5%`** (109/558) ✅ | **`75.1%` / `65.0%`** ✅ (`39.6%` `J≥0.90`) | Monorepo 子根精确命中：`vuejs` `51.4%`、`vscode` `48.9%`、`prettier` `37.4%` ✅ |
| **Python**（泛化） | SWE-bench Verified (12) + SWE-PolyBench (4) | `16` ✅ | `443` ✅ | `427` ✅ | **`30.0%`** (128/427) ✅ | `[TODO]` *(可选：pip 依赖包 Jaccard)* | 4 个含 C/Cython 扩展仓（144 次切换）原生扩展闭包精确命中 **`38.9%`** ✅ |
| **C / C++**（泛化） | Multi-SWE-bench (C 3 仓 + C++ 4 仓) | `7` ✅ | `227` ✅ | `220` ✅ | **`20.5%`** (45/220) ✅ *(构建配置)* | `—` *(源码级增量编译)* | 公共头文件不变率 `10.5%`；跨 Commit 源文件未改中位比例 **`74.9%`** ✅ |
| **三语言合计** | **3 大公开 SWE 多 Commit 基准** | **`36`** ✅ | **`1,241`** ✅ | **`1,205`** ✅ | **`23.4%`** (282/1,205) ✅ | — | **全生态均存在大量可被 DAG 捕获的跨版本复用机会** |

> *表注*：每仓按 Commit 时间均匀抽样最多 80（JS/TS）或 60（Python/C++）个唯一 Commit；严格按完整输入闭包（含 `.npmrc`/PM 配置、生命周期脚本、本地依赖或 `pyproject.toml`/构建脚本）判定精确命中。代表性单仓明细（如 `dayjs 89.6%`、`sphinx 53.5%`、`django 47.5%`、`zstd 65.6%` 未改源码）放附录 Table A1。

#### Table 1B：物理存储压缩与系统资源开销对比表（严格按唯一 inode `st_blocks × 512` 计量）

| 评测工作集 | 方法 | 环境数 / 任务数 | 物理占盘 (`GB`, `st_blocks×512`) | 每任务均摊 (`MB/task`) | 相对 Docker 节省 | 总 CPU 核时 (`CPU-s`, user+sys) | 峰值内存 (`GiB`, RSS) | 磁盘写流量 (`GB`, `write_bytes`) | 网络流量 (`MB`, 热缓存) |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|
| **SWE-smith JS/TS**（单 Commit 全量大盘） | Docker (`overlay2`) | 64 / 11,105 | `104.09` ✅ *(虚拟 `124.49`)* | `9.37` ✅ | `0.0%` | `[TODO]` | `[TODO]` | `[TODO]` | `—` |
| **SWE-smith JS/TS** | `MiniSandbox-style` (Tarball) | 64 / 11,105 | `15.62` ✅ *(tar `11.42`)* | `1.41` ✅ | `-85.0%` ✅ | `[TODO]` | `[TODO]` | `[TODO]` *(解压写放大)* | `—` |
| **SWE-smith JS/TS** | **NodeLite (Prepared View)** | 64 / 11,105 | **`48.50`** ✅ | **`4.37`** ✅ | **`-53.4%`** ✅ | `[TODO]` | `[TODO]` | `[TODO]` | `—` |
| **`Wmulti-JS+Build`**（多 Commit 主集） | Docker (One2One / 独立镜像) | `[TODO: ~28]` / 84 | `[TODO]` | `[TODO]` | `0.0%` | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` |
| **`Wmulti-JS+Build`** | `MiniSandbox-style` (逐 Commit tar) | `[TODO: ~28]` / 84 | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` |
| **`Wmulti-JS+Build`** | `B7`（整仓视图，无 RG 拆层） | 25 / 75 *(初版)* → `[TODO]` | `8.46` ✅ *(初版 25c)* → `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` |
| **`Wmulti-JS+Build`** | **NodeLite V3 (RG 分层 DAG)** | 25 / 75 *(初版)* → `[TODO]` | **`3.70`** ✅ *(初版 25c, `2.29×`)* → `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` |
| **`Wmulti-Python`**（SWE-bench Verified） | Docker / MiniSandbox(官方) / **NodeLite V3** | 8 / 24 | `[TODO]` / `[TODO]` / `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` |
| **`Wmulti-C/C++`**（Multi-SWE-bench） | Docker / B7+`ccache` / **NodeLite V3+`ccache`** | 8 / 24 | `[TODO]` / `[TODO]` / `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` |

> *表注*：物理存储严禁使用 `du -sb`（表观大小），全部通过 `nodelite_v3/storage_meter.py` 按 `(st_dev, st_ino)` 去重求和 `st_blocks * 512`；Docker 占盘按 `docker system df -v` + `/var/lib/docker/overlay2` 实际占盘核验；`SWE-smith` 64 仓 `node_modules` 文件数分布：中位数 `43,447`、均值 `72,829`、最大 `250,086`（来自 `exp1_storage_64.json`）。

### 2.2 零上下文执行手册（Exp. 1）

1. **复用已有审计结果（无需重跑 Table 1A）**：
   - JS/TS 13 仓原始 JSON：本地 `v3_stage0_stage1_artifacts/results/v3_stage0a_multicommit_audit.json`（远端 `/data/nodelite/results/v3_stage0a_multicommit_audit.json`）。
   - Python 16 仓 + C/C++ 7 仓原始 JSON：本地 `v3_stage0_stage1_artifacts/results/v3_stage0a_polyglot_audit.json`。
   - SWE-smith 64 仓存储原始 JSON：本地 `ICML 2027 Paper/exp_results/exp1_storage_64.json`。
2. **补测 `Wmulti-JS+Build`、`Wmulti-Python`、`Wmulti-C/C++` 的物理存储与宿主系统资源开销**：
   - 先完成 Exp. 2 的 `Wmulti-JS+Build`（约 28 个 Commit）、`Wmulti-Python`（8 个 Commit）与 `Wmulti-C/C++`（8 个 Commit）Catalog 构建（见第 3.2 节）。
   - 在 `119.8.164.136` 编写并运行 `/data/nodelite/scripts/icml_exp1_storage_and_overhead.py`：
     - 对每个工作集，分别在干净目录测量：
       1. `Docker`：为该工作集每个唯一 Commit 构建/实例化独立镜像并统计 `/var/lib/docker/overlay2` 增量物理占盘（或基于共享基础镜像的实测增量层总和，须同时报告共享基础层后的实际占盘与虚拟总和）；
       2. `MiniSandbox-style`（JS/TS）或 **官方 MiniSandbox**（Python）：统计压缩包 + 运行时临时解压目录占盘；
       3. `B7`（`use_whole_tree_view=True`）与 `NodeLite V3 RG`（`use_whole_tree_view=False, enable_rg_exact=True, enable_rg_incremental=True`）：用 `storage_meter.measure_tree_bytes()` 计算唯一 inode 物理字节 `allocated_bytes`（并在有界缓存运行 Exp. 2 时通过 `HostResourceMonitor` 同步采集 `cpu_user_s`、`cpu_sys_s`、`peak_rss_mb`、`disk_read_gb`、`disk_write_gb`、`net_rx_mb`、`net_tx_mb`）。
   - **输出路径**：`/data/nodelite/results/icml2027_final/exp1_storage_overhead.json`。
   - **验收门禁**：
     - 每次测量后检查 `allocated_bytes` 与 `statvfs` 实际已用磁盘差值误差 `< 5%`；
     - `Wmulti-JS+Build` 上 `RG` 物理工作集显著低于 `B7`（预期 `<= 50%`），且所有方法退出后 `LEFTOVER_MOUNTS == 0`。

---

## 3. Exp. 2（RQ2，P0 核心主实验）：多版本有界物理缓存主对比、容量×并发交叉控制与跨语言泛化

### 3.1 可直接放入论文的表格模板

#### Table 2A：JS/TS 多 Commit 有界物理缓存主实验（`Wmulti-JS+Build`，留出种子 `2028/2029/2030` 均值 ± 标准差）

> **工作负载说明**：包含 7 个真实 JS/TS 仓库约 **28–29 个已验通历史 Commit**（`audiobookshelf` 4c + `vuejs/core` 6c **[启用 `pnpm run build` 生成 `BUILD_ARTIFACT`]** + `sveltejs/svelte` 4–5c **[启用 `pnpm run build` 生成 `BUILD_ARTIFACT`]** + `axios` 3c + `dayjs` 4c [修复确定性单测] + `github-readme-stats` 4c + **未参与调参的新增 `yarn` 仓库 `prettier/prettier` 3–4c**）；每个种子遍历 3 个随机打乱 Epoch（~84–87 次真实任务执行），所有方法共享相同热本地 PM 缓存、冷启动在线 CostDB、相同硬物理缓存上限 `B_max`。

| 方法 | 预算档位 | 端到端总耗时 (`s`) ↓ | 前台环境等待 (`s`) ↓ | TTFE (`s`) ↓ | 缓存命中率 (`%`) ↑ | 总构建数 (增量数) | 物理驱逐量 (`GB`) ↓ | 相对 `B7+P2+GDSF` 加速 ↑ | 相对 `P2+RG+W-GDSF` 耗时变化 ↓ |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|
| `Docker` (One2One / 缓存受限) | `B_med` | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` | — |
| `MiniSandbox-style` (Tarball + LRU) | `B_med` | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` | — |
| `B7-OD + LRU` (无 P2) | `B_med` | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` | — |
| `B7 + P2 + LRU` | `B_med` | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` | — |
| `B7 + P2 + GDSF` *(整仓强基线)* | `B_med` | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` | `1.00×` | — |
| `P2 + RG + LRU` | `B_med` | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` | — |
| `P2 + RG + GDSF` | `B_med` | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` | — |
| `P2 + RG + W-GDSF` *(同窗口强基线)* | `B_med` | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` | `0.0%` |
| **`NodeLite V3 (P2 + RG + F11-E)`** | `B_med` | **`[TODO]`** | **`[TODO]`** | **`[TODO]`** | **`[TODO]`** | **`[TODO]`** | **`[TODO]`** | **`[TODO]`** | **`[TODO]`** |
| `B7 + P2 + GDSF` | `B_tight` | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` | `1.00×` | — |
| `P2 + RG + LRU` | `B_tight` | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` | — |
| `P2 + RG + GDSF` | `B_tight` | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` | — |
| `P2 + RG + W-GDSF` | `B_tight` | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` | `0.0%` |
| **`NodeLite V3 (P2 + RG + F11-E)`** | `B_tight` | **`[TODO]`** | **`[TODO]`** | **`[TODO]`** | **`[TODO]`** | **`[TODO]`** | **`[TODO]`** | **`[TODO]`** | **`[TODO]`** |

> *Dev 探索参考锚点（`seed=2027`，原始 25 Commit 未加 `vuejs/svelte` 构建产物与 `prettier`，**不计入主表均值**）*：在 `B_med=3.14 GB` 下，`B7+P2+GDSF = 1145.28s`、`P2+RG+LRU = 685.10s`、`P2+RG+GDSF = 567.52s`、`NodeLite V3 (P2+RG+F11-E) = 474.93s`（**`2.41×`** vs `B7+P2+GDSF`，**`-16.3%`** vs `P2+RG+GDSF`）；在 `B_tight=1.66 GB` 下，`B7+P2+GDSF = 1275.60s`、`P2+RG+GDSF = 970.09s`、`NodeLite V3 = 954.39s`（**`1.34×`**）。

#### Table 2A-sub（Kill-Test #2 必报子表）：**去掉 `audiobookshelf` 后** 的跨仓泛化汇总（留出种子 `2028/2029/2030`，`B_med`）

| 评估切分 | `B7 + P2 + GDSF` 前台等待 (`s`) | `P2 + RG + GDSF` 前台等待 (`s`) | `P2 + RG + W-GDSF` 前台等待 (`s`) | `NodeLite V3 (F11-E)` 前台等待 (`s`) | `F11-E` 相对 `GDSF` 降幅 | `F11-E` 相对 `W-GDSF` 降幅 |
|---|---:|---:|---:|---:|---:|---:|
| **全量 7 仓（含 `audiobookshelf`）** | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` |
| **仅非 `audiobookshelf`（6 仓：含 `vuejs`+build、`svelte`+build、`prettier` 等）** | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` |
| **独立验证：完全不含 `audiobookshelf` 的 6 仓独立流跑数** *(无干扰复核)* | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` |

#### Table 2B（Kill-Test #1 必报矩阵）：容量 × 并发 2×3 交叉控制矩阵（留出种子 `2028/2029/2030`）

| 物理缓存预算 `B_max` | 前台并发 `F` | `B7 + P2 + GDSF` 总耗时 (`s`) | `P2 + RG + GDSF` 总耗时 (`s`) | `P2 + RG + W-GDSF` 总耗时 (`s`) | `NodeLite V3 (F11-E)` 总耗时 (`s`) | `F11-E` 相对 `GDSF` | `F11-E` 相对 `W-GDSF` | `F11-E` 锁等待 / 仿真开销 (`s`) |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| `B_tight` (~45% RG WS) | `F = 1` | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` |
| `B_tight` (~45% RG WS) | `F = 4` | `N/A (OOB)`* | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` |
| `B_conc` (~64% RG WS) | `F = 1` | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` |
| `B_conc` (~64% RG WS) | `F = 4` | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` |
| `B_med` (~85% RG WS) | `F = 1` | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` |
| `B_med` (~85% RG WS) | `F = 4` | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` |

> *表注*：`N/A (OOB)` 表示在 `B_tight` 且 `F=4` 并发同时 Pin 住 4 个最大单 Commit 整仓视图时，`B7` 的最小活跃工作集（如 4 × 536 MB = 2.14 GB）超过 `B_tight` 导致必然死锁/超限，而 `RG` 因跨 Commit 共享只读层可在同预算下正常跑通；这也是 RG 在高并发紧预算下的结构性优势。同时记录 `ledger_lock_wait_ms` 与 `f11e_sim_total_ms`，直接诊断 `F=4` 下任何性能差异的根因。

#### Table 2C：跨语言泛化对比（Python & C/C++，留出种子 `2028/2029/2030`，`F = 1`、`B_med`）

| 语言生态 | 基准与仓库（真实 Commit 数 × 3 Epoch） | 方法 | 端到端总耗时 (`s`) ↓ | 前台环境等待 (`s`) ↓ | 物理工作集 (`GB`) | 缓存命中率 (`%`) ↑ | 驱逐量 (`GB`) ↓ | 相对强基线加速 ↑ |
|---|---|---|---:|---:|---:|---:|---:|---:|
| **Python** | SWE-bench Verified：`scikit-learn` (or `astropy`) 4c + `pytest` (or `django`) 4c（共 8c × 3 = 24 任务） | Docker (One2One) | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` |
| **Python** | 同上 | **MiniSandbox (官方实现)** | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` |
| **Python** | 同上 | `B7 + P2 + GDSF` | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` | `1.00×` |
| **Python** | 同上 | `P2 + RG + W-GDSF` | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` |
| **Python** | 同上 | **`NodeLite V3 (P2 + RG + F11-E)`** | **`[TODO]`** | **`[TODO]`** | **`[TODO]`** | **`[TODO]`** | **`[TODO]`** | **`[TODO]`** |
| **C / C++** | Multi-SWE-bench：`facebook/zstd` 4c + `fmtlib/fmt` (or `simdjson`) 4c（共 8c × 3 = 24 任务） | Docker (One2One) | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` |
| **C / C++** | 同上 | `B7 + P2 + GDSF + ccache(同等预算)`* | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` | `1.00×` |
| **C / C++** | 同上 | `P2 + RG + W-GDSF + ccache` | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` |
| **C / C++** | 同上 | **`NodeLite V3 (P2 + RG + F11-E) + ccache`** | **`[TODO]`** | **`[TODO]`** | **`[TODO]`** | **`[TODO]`** | **`[TODO]`** | **`[TODO]`** |

> *表注*：C/C++ 对照中，`B7` 与 `NodeLite V3` **必须在总物理磁盘预算 `B_total = B_env + B_ccache` 完全相等的条件下对比**（均启用 `use_ccache=True, ccache_max_size="2G"` 或按比例分配），严禁出现类似早期 `zlib` 关闭对手原生缓存的不公平对照。Python 对照优先直接安装并运行官方 `SWE-MiniSandbox`（参考 arXiv:2602.11210v3），若某功能受环境限制须明确标明差异。

### 3.2 零上下文执行手册（Exp. 2）

#### Step 2.1：升级 `Wmulti-JS+Build` Catalog（使 3 个以上仓库具备真实 `BUILD_ARTIFACT` + 加入未见 `yarn` 仓库）
在 `119.8.164.136` 上基于现有 `/data/nodelite/wmulti/wmulti_catalog.json` 与 `v3_stage0_stage1_artifacts/scripts/stage1_build_wmulti.py` 编写 `/data/nodelite/scripts/icml_build_wmulti_js_plus.py`：
1. 保留现有 6 个仓库的 25 个 Commit（其中 `dayjs` 4 个 Commit 的 `test_cmd` 改为 `./node_modules/.bin/jest 'test/parse.test.js' --ci --runInBand --silent`）。
2. 为 `vuejs/core`（6 个 Commit）与 `sveltejs/svelte`（4 个 Commit）在 Profile 中显式配置 `build_artifacts`（例如 `vuejs/core` 构建目标 `packages/shared/dist` 或 `pnpm run build shared reactivity`；`sveltejs/svelte` 构建目标 `packages/svelte/dist` 或 `pnpm --filter svelte build`），确保 `BUILD_ARTIFACT` 成为独立 RG 节点且单测实际依赖构建产物（在 `test_cmd` 前加 `test -d <artifact_dir>` 校验）。
3. 从 `SWE-PolyBench` 缓存中拉取未参与调参的新仓库 **`prettier/prettier`**（`yarn.lock`）3–4 个真实历史 Commit（含相同 lockfile 精确复用对 + 高重合变更对），验证干净构建 + Jest 确定性单测 + RG 等价性。
4. 逐一验证全部 ~28–29 个 Commit：干净构建 `rc==0` 且 RG 构建 `rc==0`，实测统计新的 `b7_total_working_set_bytes`、`rg_total_working_set_bytes`、`max_single_b7_bytes`，输出至 `/data/nodelite/wmulti_js_plus/catalog.json`。
5. 按统一公式固化三个物理预算（记录确切字节数，全部方法共用）：
   - `B_tight = max(int(1.85 * max_single_b7), int(0.45 * rg_ws))`（保证 `F=1` 下任意单任务不死锁，且对 RG 产生强驱逐压力）
   - `B_conc = max(int(4.4 * max_single_b7), int(0.64 * rg_ws))`（保证 `F=4` 下 `B7` 与 `RG` 均可合法运行）
   - `B_med = min(int(0.85 * rg_ws), int(0.65 * b7_ws))`（RG 核心工作集大致可驻留但需精细挑拣，`B7` 持续面临驱逐压力）

#### Step 2.2：实现 `Docker` 与 `MiniSandbox-style` 基线适配脚本
- **`Docker` 基线**：对 `Wmulti-JS+Build` 每个唯一 Commit 在缓存缺失时运行容器构建/安装（使用同等本地热 PM 缓存卷挂载，避免网速混杂！），超过 `B_max` 时按 LRU `docker rmi` 驱逐镜像层并核验 `overlay2` 占盘，执行相同 `test_cmd` 并记录每任务 `wait_ms / attach_ms / exec_ms / cleanup_ms`。
- **`MiniSandbox-style` 基线**：遵循 SWE-MiniSandbox（arXiv:2602.11210v3）原理，将已构建的环境按 Commit 打包为 `.tar.gz` 存于受 `B_max` 约束的缓存目录（带并发解压限流 `Semaphore(min(8, os.cpu_count()))`），每次任务从 tarball 解压至临时工作区执行测试后清理；缓存未命中时构建并压缩入库，满预算时按 LRU 淘汰最旧 tarball。*(注：论文与日志中严格命名为 `MiniSandbox-style`，不冒充官方 Python 实现。)*

#### Step 2.3：执行 Table 2A、Table 2A-sub 与 Table 2B（严守留出种子 `2028, 2029, 2030`）
在 `119.8.164.136` 编写 `/data/nodelite/scripts/icml_exp2_js_main.py`（支持 JSON 断点续跑、实时写入、每轮附带 `HostResourceMonitor`）：
- 任务流生成：沿用 `stage1_bounded_cache_eval.py:generate_stream(profiles, n_epochs=3, seed=seed)`，分别对 **`seed in [2028, 2029, 2030]`** 运行（共 3 个独立种子；`window_size = 16`，`bg_workers = 2`）。
- 精确 `NodeLiteConfig` 映射（所有模式 `backend_mode="overlay_priv"`、`pm_cache_root` 相同、`sqlite_path` 每次运行清空冷启动）：
  - `B7-OD+LRU`: `NodeLiteConfig.preset("B7-OD", ...)`
  - `B7+P2+LRU`: `NodeLiteConfig.preset("B7+P2+LRU", ...)`
  - `B7+P2+GDSF`: `NodeLiteConfig.preset("B7+P2+GDSF", ...)`
  - `P2+RG+LRU`: `NodeLiteConfig.preset("P2+RG+LRU", ..., enable_costdb_parent_select=True)` *(注：主表隔离驱逐策略时固定 `enable_costdb_parent_select=True`；父层选择的独立消融放到 Exp. 3 Table 3B！)*
  - `P2+RG+GDSF`: `NodeLiteConfig.preset("P2+RG+GDSF", ..., enable_costdb_parent_select=True)`
  - `P2+RG+W-GDSF`: `NodeLiteConfig.preset("P2+RG+W-GDSF", ...)`
  - `NodeLite V3 (P2+RG+F11-E)`: `NodeLiteConfig.preset("NodeLite-V3", ...)`（即 `enable_costdb_dispatch=False, eviction_policy="f11_e"`）
- **Table 2A-sub 独立验证**：额外跑一组仅包含 **非 `audiobookshelf` 6 仓** 的独立流（3 种子 `2028/2029/2030`、`B_med_no_abs = 0.85 * rg_ws_no_abs`），同时从全量 7 仓 `per_task` 日志中按 `repo_family != "advplyr/audiobookshelf"` 聚合出按仓库拆分的前台等待表。
- **Table 2B 2×3 矩阵**：对 `budget in [B_tight, B_conc, B_med]` × `fg_concurrency in [1, 4]` × `seed in [2028, 2029, 2030]` 运行 `P2+RG+GDSF`、`P2+RG+W-GDSF`、`NodeLite V3 (P2+RG+F11-E)`（并在 `budget >= B_conc` 或 `F=1` 时运行 `B7+P2+GDSF`）。
- **输出路径**：
  - `/data/nodelite/results/icml2027_final/exp2_table2a_js_main.json`
  - `/data/nodelite/results/icml2027_final/exp2_table2a_no_audiobookshelf.json`
  - `/data/nodelite/results/icml2027_final/exp2_table2b_2x3_matrix.json`

#### Step 2.4：构建并执行 Table 2C（Python 与 C/C++ 跨语言泛化）
1. **Python (`Wmulti-Python`)**：
   - 从 `v3_stage0a_polyglot_audit.json` 的 `recent_commits` 中筛选 **2 个 SWE-bench Verified 真实仓库**：
     - 含原生 C/Cython 扩展仓：`scikit-learn/scikit-learn` 或 `astropy/astropy`（选 4 个 2022–2024 年可稳定编译与 `pytest` 通过的历史 Commit，含 `DEP_ROOT` 命中对 + 原生扩展 `.so` `BUILD_ARTIFACT` 复用对）；
     - 纯 Python 仓：`pytest-dev/pytest` 或 `django/django`（选 4 个真实历史 Commit）。
   - 使用 `nodelite_v3` 已内置的 Python 适配器（`language="python"`, `_parse_python_dep_closure`, `_real_python_builder`, `_make_venv_relocatable`）验证 8/8 Commit 干净与 RG 等价通过。
   - 对比 **官方 SWE-MiniSandbox**（克隆官方仓库或按其 `venv` tarball + 并发解压限流原版模块运行）、`Docker`、`B7+P2+GDSF`、`P2+RG+W-GDSF`、`NodeLite V3`，在 `seed in [2028, 2029, 2030]`、`B_med = 0.85 * rg_ws`、`F=1` 下运行 3 Epoch（24 任务/种子）。
2. **C/C++ (`Wmulti-C/C++`)**：
   - 从 `v3_stage0a_polyglot_audit.json` 筛选 **`facebook/zstd`**（4 个真实 Commit）+ **`fmtlib/fmt` 或 `simdjson/simdjson`**（4 个真实 Commit），使用 `nodelite_v3` 已内置的 C/C++ 适配器（`language="c"` / `"cpp"`, `_collect_c_cpp_closure`, `_real_c_cpp_builder`）验证 8/8 Commit 编译与测试等价通过。
   - **公平 `ccache` 预算控制**：`B7+P2+GDSF`、`P2+RG+W-GDSF`、`NodeLite V3` 三者共享完全一致的 `use_ccache=True, ccache_max_size="2G"` 与完全一致的环境层预算 `B_med = 0.85 * rg_ws`（每次运行前清空独立 `CCACHE_DIR`，确保总物理占用上限完全对齐）。
3. **输出路径**：`/data/nodelite/results/icml2027_final/exp2_table2c_polyglot.json`。

#### Step 2.5：Exp. 2 强制验收门禁
- 每一组运行的 `tests_passed == n_tasks`（100% 确定性通过，0 个 clock-flaky 失败），`budget_respected == True`（`peak_committed_bytes <= B_max`），`final_active_pins == 0`，`final_reserved_bytes == 0`，`leftover_overlay_mounts == 0`；
- JSON 中必须保留每个任务的 `per_task` 明细（含 `repo_family`, `commit`, `cache_hit`, `wait_ms`, `attach_ms`, `exec_ms`, `rc`）与 `HostResourceMonitor` 指标，以便事后按仓库/按 Epoch 任意切片统计。

---

## 4. Exp. 3（RQ3，P0）：组件精细消融、强基线归因与设计选择敏感性

### 4.1 可直接放入论文的表格模板

#### Table 3A：单版本无限缓存边界消融（W30：8 仓 / 30 任务，统一 V3 引擎，全部已实测 ✅）

| 消融配置 | `P2` | `RG-Exact` | `CostDB-Dispatch` | 端到端总耗时 (`s`) | 前台等待 (`s`) | Attach (`s`) | 相对 `B7-OD` 加速 | 相对 `F00` 差值 | 结论 |
|---|:-:|:-:|:-:|---:|---:|---:|---:|---:|---|
| `B7-OD` | ✗ | ✗ | ✗ | `380.77` ✅ | `246.66` ✅ | `0.54` ✅ | `1.00×` ✅ | — | 基线 |
| `B7 + P2` | ✓ | ✗ | ✗ | **`222.09`** ✅ | `85.00` ✅ | `0.37` ✅ | **`1.71×`** ✅ | `-5.87s` ✅ | 单版本下 P2 独占全部收益 |
| `F00`（拆层 + P2） | ✓ | ✗ | ✗ | `227.95` ✅ | `77.87` ✅ | `4.28` ✅ | `1.67×` ✅ | `0.00s` ✅ | 拆层额外 attach 开销 `+3.9s` |
| `F10`（+RG 精确复用） | ✓ | ✓ | ✗ | `226.13` ✅ | `78.16` ✅ | `4.16` ✅ | `1.68×` ✅ | `-1.82s` ✅ | 单 Commit 无跨版本冗余 |
| `F01`（+CostDB 派发） | ✓ | ✗ | ✓ | `227.22` ✅ | `86.28` ✅ | `5.50` ✅ | `1.68×` ✅ | `-0.73s` ✅ | 符合 5,040 排列模拟上限 |
| `F11`（冷 CostDB） | ✓ | ✓ | ✓ | `224.61` ✅ | `82.23` ✅ | `4.93` ✅ | `1.70×` ✅ | `-3.35s` ✅ | 持平 `F00` |
| `F11-warmCDB`（暖 CostDB） | ✓ | ✓ | ✓ | `225.63` ✅ | `79.49` ✅ | `4.14` ✅ | `1.69×` ✅ | `-2.32s` ✅ | 界定 RG/CostDB 适用边界 |

#### Table 3B：多版本有界物理缓存组件单因子逐步消融（`Wmulti-JS+Build`，`B_med`，`F=1`，留出种子 `2028/2029/2030` 均值 ± 标准差）

| 编号 | 消融变体 | `P2` | `RG-Exact` | `RG-Incr` | `CostDB-Parent` | 驱逐策略 | 总耗时 (`s`) ↓ | 前台等待 (`s`) ↓ | 命中率 (`%`) ↑ | 相对前一行增量变化 |
|---|---|:-:|:-:|:-:|:-:|---|---:|---:|---:|---:|
| M0 | `B7-OD + LRU` | ✗ | ✗ | ✗ | ✗ | `LRU` | `[TODO]` | `[TODO]` | `[TODO]` | — |
| M1 | `+ P2` (`B7+P2+LRU`) | ✓ | ✗ | ✗ | ✗ | `LRU` | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` *(隔离 P2 净贡献)* |
| M2 | `+ RG-Exact` (`P2+RG-Exact+LRU`) | ✓ | ✓ | ✗ | ✗ | `LRU` | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` *(隔离 RG 精确复用)* |
| M3 | `+ RG-Incremental (Max-Jaccard)` | ✓ | ✓ | ✓ | ✗ | `LRU` | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` *(隔离 RG 增量叠层)* |
| M4 | `+ CostDB Parent Selection` | ✓ | ✓ | ✓ | ✓ | `LRU` | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` *(隔离 CostDB 父层选择)* |
| M5 | `Eviction: LRU → GDSF` | ✓ | ✓ | ✓ | ✓ | `GDSF` | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` *(历史成本启发式)* |
| M6 | `Eviction: GDSF → W-GDSF` | ✓ | ✓ | ✓ | ✓ | `W-GDSF` | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` *(仅加未来窗口 $W$)* |
| **M7** | **`Eviction: W-GDSF → F11-E` (Full V3)** | **✓** | **✓** | **✓** | **✓** | **`F11-E`** | **`[TODO]`** | **`[TODO]`** | **`[TODO]`** | **`[TODO]` *(隔离反事实关键路径仿真)*** |

#### Table 3C：关键设计选择、负面消融与超参数敏感性（`Wmulti-JS+Build`，留出种子 `2028/2029/2030`）

| 消融维度 | 测试取值 / 变体 | 预算 | 总耗时 (`s`) | 前台等待 (`s`) | 命中数 / 总任务 | 驱逐量 (`GB`) | 设计结论 |
|---|---|---|---:|---:|---:|---:|---|
| **负面消融 1：跨步派发** | `enable_costdb_dispatch=False` *(默认)* vs `True` | `B_tight` | `[TODO]` *(Dev `954.4s` vs `1331.6s` 🔧)* | `[TODO]` | `[TODO]` | `[TODO]` | 紧预算下无约束跨步派发锁死槽位与预算，反噬严重 |
| **负面消融 2：事务性驱逐** | 原子可行性预检 `ON` *(默认)* vs `OFF` | `B_tight` | `[TODO]` *(Dev `954.4s` vs `1143.8s` 🔧)* | `[TODO]` | `[TODO]` | `[TODO]` | 非事务驱逐在预取失败回滚前误杀高价值产物 |
| **敏感性 1：后台工作量权重 $\beta_{\text{work}}$** | `0.00` / `0.10` / **`0.20`** *(默认)* / `0.40` | `B_med` | `[TODO]` / `[TODO]` / `[TODO]` / `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` | 验证 $\beta_{\text{work}}$ 消除零成本并行重建幻觉且平台宽广 |
| **敏感性 2：最大叠层深度 $d_{\max}$** | `1` / **`2`** *(默认)* / `3` | `B_med` | `[TODO]` / `[TODO]` / `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` | 权衡增量复用命中率与叠层 copy-up / lookup 成本 |
| **敏感性 3：扁平化阈值 $\gamma_{\text{compact}}$** | `0.40` / **`0.60`** *(默认)* / `0.80` | `B_med` | `[TODO]` / `[TODO]` / `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` | 限制大增量 delta 造成的存储与延迟膨胀 |
| **敏感性 4：可见窗口大小 $W$** | `4` / `8` / **`16`** *(默认)* / `32` | `B_med` | `[TODO]` / `[TODO]` / `[TODO]` / `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` | 验证 `F11-E` 随任务前瞻视野变化的收益曲线 |

### 4.2 零上下文执行手册（Exp. 3）
1. **Table 3A 已完结无需重跑**：直接引用 `/data/nodelite/results/v3_stage0b_w30_ablations.json`（本地 `v3_stage0_stage1_artifacts/results/v3_stage0b_w30_ablations.json`）。
2. **编写并运行 `/data/nodelite/scripts/icml_exp3_ablations.py`**：
   - 复用 Exp. 2 中 M0、M1、M5、M6、M7 在 `B_med` 上已落盘的 `2028/2029/2030` 结果（**完全相同代码版本、相同 Catalog 与相同种子流即可直接复用，避免浪费机时**）。
   - 补跑 M2（`enable_rg_exact=True, enable_rg_incremental=False, enable_costdb_parent_select=False, eviction_policy="lru"`）、M3（`enable_rg_exact=True, enable_rg_incremental=True, enable_costdb_parent_select=False, eviction_policy="lru"`）、M4（`enable_rg_exact=True, enable_rg_incremental=True, enable_costdb_parent_select=True, eviction_policy="lru"`）。
   - 补跑 Table 3C 全部变体：
     - 跨步派发：`enable_costdb_dispatch=True, eviction_policy="f11_e"` 在 `B_tight`；
     - 非事务驱逐：通过临时构造参数 `transactional_evict_precheck: bool = True`（可在测试开关里暴露，默认 `True`）在 `B_tight` 对比 `False`；
     - 四组超参扫描均基于默认 `NodeLite-V3` 每次仅改动单个参数（`bg_work_penalty_beta`、`max_overlay_depth`、`compaction_ratio`、`window_size`）在 `seed in [2028, 2029, 2030]` 运行。
3. **输出路径**：`/data/nodelite/results/icml2027_final/exp3_ablations_sensitivity.json`。
4. **验收门禁**：M0→M7 每一行严格只改变一个开关变量；`tests_passed == n_tasks` 且 `budget_respected == True`；检查 `bg_work_penalty_beta` 曲线不存在过拟合尖峰（例如 `0.10 / 0.20 / 0.40` 均稳定优于 `0.00` 与 `GDSF`）。

---

## 5. Exp. 4（RQ4，P1）：高并发扩展性、无 Root 集群移植性（`bwrap`）与叠层深度微基准

### 5.1 可直接放入论文的表格模板

#### Table 4A：高并发沙箱启动与端到端批吞吐对比表

| 主机与隔离模式 | 并发数 `N` | 方法 | 成功数 | 整批耗时 (`s`) ↓ | 平均准备 (`s`) ↓ | 最大准备 (`s`) ↓ | 平均清理 (`s`) ↓ | 吞吐 (`env/s`) ↑ | 相对基线加速 |
|---|---:|---|---:|---:|---:|---:|---:|---:|---:|
| **32c 特权 OverlayFS** (`119.8.164.136`, JS/TS) | 16 | Docker / `MiniSandbox-style` / **NodeLite** | 16/16/16 ✅ | `3.73` / `19.48` / **`3.15`** ✅ | `0.52` / `3.26` / **`0.11`** ✅ | `0.76` / `4.44` / **`0.16`** ✅ | `0.20` / `10.80` / **`0.03`** ✅ | `4.29` / `0.82` / **`5.08`** ✅ | `1.19×` / `6.19×` ✅ |
| **32c 特权 OverlayFS** (JS/TS) | 32 | Docker / `MiniSandbox-style` / **NodeLite** | 32/32/32 ✅ | `5.62` / `43.88` / **`4.65`** ✅ | `0.99` / `7.37` / **`0.53`** ✅ | `2.00` / `12.30` / **`0.64`** ✅ | `0.25` / `29.17` / **`0.08`** ✅ | `5.70` / `0.73` / **`6.88`** ✅ | `1.21×` / `9.44×` ✅ |
| **32c 特权 OverlayFS** (JS/TS) | 64 | Docker / `MiniSandbox-style` / **NodeLite** | 64/64/64 ✅ | `11.37` / `84.58` / **`8.11`** ✅ | `3.26` / `18.69` / **`0.53`** ✅ | `8.28` / `34.35` / **`1.29`** ✅ | `0.40` / `53.03` / **`0.11`** ✅ | `5.63` / `0.76` / **`7.89`** ✅ | `1.40×` / `10.42×` ✅ |
| **32c 特权 OverlayFS** (JS/TS) | 128 | Docker / `MiniSandbox-style` / **NodeLite** | 128/128/128 ✅ | `20.28` / `174.71` / **`16.46`** ✅ | `8.61` / `54.89` / **`1.68`** ✅ | `16.79` / `107.13` / **`4.34`** ✅ | `0.42` / `85.79` / **`1.86`** ✅ | `6.31` / `0.73` / **`7.77`** ✅ | `1.23×` / `10.61×` ✅ |
| **64c 无 Root `bwrap`** (`cluster-4090`, JS/TS) | 32 | `MiniSandbox-style` / **NodeLite-bwrap** | 32/32 ✅ | `58.61` / **`11.43`** ✅ | `8.13` / **`6.21`** ✅ | `13.73` / **`6.54`** ✅ | `30.00` / **`0.14`** ✅ | `0.55` / **`2.80`** ✅ | **`5.13×`** ✅ |
| **64c 无 Root `bwrap`** (JS/TS) | 64 | `MiniSandbox-style` / **NodeLite-bwrap** | 64/64 ✅ | `188.41` / **`15.21`** ✅ | `41.32` / **`8.42`** ✅ | `121.60` / **`8.72`** ✅ | `113.36` / **`0.22`** ✅ | `0.34` / **`4.21`** ✅ | **`12.39×`** ✅ |
| **64c 无 Root `bwrap`** (JS/TS) | 128 | `MiniSandbox-style` / **NodeLite-bwrap** | 128/128 ✅ | `591.52` / **`28.14`** ✅ | `114.08` / **`17.03`** ✅ | `298.91` / **`18.22`** ✅ | `373.20` / **`0.41`** ✅ | `0.22` / **`4.55`** ✅ | **`21.02×`** ✅ |
| **64c 无 Root `bwrap`** (JS/TS) | 256 | `MiniSandbox-style` / **NodeLite-bwrap** | `[TODO: 复验]` | `EMFILE Crash` / `[TODO]` | `—` / `[TODO]` | `—` / `[TODO]` | `—` / `[TODO]` | `0` / `[TODO]` | `[TODO]` |
| **32c 特权 OverlayFS** (**Python** 对齐) | 64 | Docker / **MiniSandbox (官方)** / **NodeLite V3** | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` |

> *表注*：32c 与 64c `N=16..128` 实测数据已直接来自 `ICML 2027 Paper/exp_results/exp3_concurrency_32c.json` 与 `exp3_rootless_bwrap_concurrency.json`。`N=256` 需补落盘正式 JSON 并记录 `ulimit -n` 上限；Python `N=64` 用于在 MiniSandbox 原生主场做同机高并发对齐。

#### Table 4B：OverlayFS 叠层深度与自动扁平化微基准（`119.8.164.136`，每格 30 次重复中位数 / P95）

| 叠层形态（以 `vuejs/core` 与 `axios/axios` 为代表） | OverlayFS `lowerdir` 层数 | 沙箱 `attach` 延迟 (`ms`, P50 / P95) | 遍历 `stat` 延迟 (`ms`, 全 `node_modules`) | 真实单测 `exec` 延迟 (`ms`, P50 / P95) | 增量层物理占盘 (`MB`) | 增量构建相对全量加速 |
|---|---:|---:|---:|---:|---:|---:|
| **Depth = 0**（单层干净扁平 `DEP_ROOT`） | 1 | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` *(全量基准)* | `1.00×` |
| **Depth = 1**（1 层 `INCREMENTAL_DELTA`） | 2 | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` |
| **Depth = 2**（2 层 `INCREMENTAL_DELTA`，默认上限） | 3 | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` |
| **Depth = 3**（取消上限对照，仅作微基准） | 4 | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` |
| **Auto-Compacted → 0**（触发 `depth > 2` 或 `delta > 0.60 × parent` 自动扁平化） | 1 | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` |

### 5.2 零上下文执行手册（Exp. 4）
1. **复用已有 JS/TS 并发结果**：`N=16/32/64/128` 数据已在 `ICML 2027 Paper/exp_results/exp3_concurrency_32c.json` 和 `exp3_rootless_bwrap_concurrency.json`。
2. **补测 `cluster-4090` 无 root `bwrap` `N=256` 正式落盘**：
   - 在 `cluster-4090`（`/mnt/data/users/xingkun/nodelite_exp4/`）使用 `nodelite_v3` 的 `RootlessBwrapBackend`（确保 `chmod -R u+rwx` 清理已生效）与 `MiniSandbox-style` 在相同 `ulimit -n` 下运行 `N=256`，记录成功数、崩溃错误码（如 `EMFILE`）、`batch_wall_s`、`avg_prep_s`、`avg_clean_s`，写入 `exp4_rootless_n256.json`。
3. **补测 Python `N=64`（`119.8.164.136`）**：
   - 选用 `Wmulti-Python` 中 2 个已验通 Commit（1 个纯 Python 如 `pytest`/`django` + 1 个含扩展如 `scikit-learn`/`astropy`），同时并发启动 `N=64` 个沙箱运行真实单测，对比 `Docker`、**官方 MiniSandbox**、`NodeLite V3 (PrivilegedOverlayBackend)`，输出 `exp4_python_n64.json`。
4. **补测 Table 4B OverlayFS 叠层深度微基准（`119.8.164.136`）**：
   - 编写 `/data/nodelite/scripts/icml_exp4_overlay_depth_microbench.py`，使用 `vuejs/core`（`pnpm`）与 `axios/axios`（`npm`）的真实历史 Commit 链构建 `depth = 0, 1, 2, 3` 及自动扁平化层；每次测量前 `sync && echo 3 > /proc/sys/vm/drop_caches`（测冷页缓存）以及热页缓存两组，重复 30 次记录 P50/P95 的 `attach_ms`、全目录 `os.walk + lstat` 耗时、`exec_ms` 与唯一 inode 占盘；输出 `exp4_overlay_depth.json`。
5. **验收门禁**：所有测试完成后 `grep " overlay " /proc/mounts | grep "/rollouts/" | wc -l == 0`；无残留临时目录；`bwrap` 写隔离验证通过。

---

## 6. Exp. 5（RQ5，P0，ICML 核心门票）：真实端到端 Coding Agent RL 训练

### 6.1 可直接放入论文的表格模板

#### Table 5A：单版本预装场景收益边界（已有真实 RL 记录，全部已实测 ✅ —— 仅作适用边界说明）

| 训练设置与硬件 | 模型 | 步数 / 并发 | 对比方法 | 反馈等待 (`s`) | 整份作业墙钟 (`s`) | 每步沙箱准备 (`s`) | GPU-Hours 节省 | 科学边界说明 |
|---|---|---:|---|---:|---:|---:|---:|---|
| SWE-smith 单 Commit 预装 · 8×L40S（老白） | `Qwen3-4B-Instruct` | 10 steps / 同步 | Docker vs NodeLite (V2) | `477.3` vs **`448.4`** (`-6.1%`) ✅ | `4317.8` vs **`4291.6`** ✅ | `<1ms` *(全驻留)* | `0.61%` ✅ | 64 仓单 Commit 全部预装驻留，生成+更新占 87.5%，验证单版本环境非瓶颈 |
| SWE-smith 单 Commit · 8×A100（早期 GRPO） | `Qwen2.5-Coder-3B` | 12 steps / `N=64` | Docker vs NodeLite | — | — | `8.32` vs **`3.82`** (`2.18×`) ✅ | — | 仅报告批量沙箱准备加速；不作为质量提升证据 |
| SWE-smith 单 Commit · 8×A100（早期 GRPO） | `Qwen2.5-Coder-7B` | 6 steps / `N=32` | Docker vs NodeLite | — | — | `5.61` vs **`1.92`** (`2.91×`) ✅ | — | 仅报告批量沙箱准备加速 *(不夸大 24 题 `4/24→5/24` 涨点)* |

#### Table 5B（Kill-Test #3 核心主表）：多 Commit 有界物理缓存真实在线 GRPO RL 训练对比

> **实验设定**：CPU-GPU 分离架构（GPU 集群跑 `vLLM` Rollout + `GRPO` 策略更新，通过 HTTPS 并发请求 `119.8.164.136:443` 统一环境执行服）；训练集为 **多 Commit 真实任务集**（`Wmulti-JS+Build` 衍生出的多 Commit Buggy 任务池，或联合 `Multi-SWE-bench JS/TS` 可验证任务池，共 $\ge 40$ 个跨多 Commit 任务）；执行服施以**统一硬物理缓存预算 `B_max = B_med`（或紧预算 `B_conc`）**；训练步数 **$\ge 40$ steps**（每步 Rollout 批大小 $B_{\text{batch}} = 32$ 或 $64$，每题 $G = 4$ 或 $8$ 条轨迹），各方法使用完全相同的随机种子、模型初始权重与超参。

| 方法（仅替换环境执行服后端） | 模型与 GPU | 训练步数 / 每步并发 | 平均步耗时 (`s/step`) ↓ | 分段耗时：`Gen / EnvWait / Update` (`s`) | GPU 空闲占比 (`%`, EnvWait/Step) ↓ | 有效轨迹吞吐 (`Eff. Traj / GPU-h`) ↑ | 总训练 GPU-Hours ↓ | 节省 GPU-Hours (`%`) ↑ | **官方 Docker 独立评测** 留出集 `Pass@1` (`%`) | 最终平均 Reward |
|---|---|---:|---:|---|---:|---:|---:|---:|---:|---:|
| `Docker` (缓存受限) | `Qwen2.5-Coder-3B` *(或 `Qwen3-4B`)* · 8×A100/5090 | `40–50` / `32` | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` | `0.0%` | `[TODO]` | `[TODO]` |
| `MiniSandbox-style` | 同上 | `40–50` / `32` | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` |
| `B7 + P2 + GDSF` | 同上 | `40–50` / `32` | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` | `[TODO]` |
| **`NodeLite V3 (P2 + RG + F11-E)`** | 同上 | `40–50` / `32` | **`[TODO]`** | **`[TODO]`** | **`[TODO]`** | **`[TODO]`** | **`[TODO]`** | **`[TODO]`** | **`[TODO]`** *(持平无掉点)* | **`[TODO]`** |

> *表注*：每步同时记录 `gen_s`（模型推理生成）、`env_wait_s`（含环境准备排队 + 构建 + 挂载 + 沙箱测试执行 + 清理，且单独拆出 `env_prep_wait_s` 与 `test_exec_s`）、`update_s`（logprob/GRPO 反传更新）；**训练后的 Checkpoint 必须在独立未见测试集上全部统一送入官方 Docker 容器评测 `Pass@1`**，消除任何“自测自评”质疑。同时输出 **Fig. 5（双子图）**：(a) 随墙钟时间（GPU-Hours）推进的 Reward 与累计有效轨迹曲线；(b) 随训练步数推进的 Reward 曲线重合度（证明策略动力学等价）。

### 6.2 零上下文执行手册（Exp. 5）

#### Step 5.1：构造多 Commit 可评测 RL 任务池（训练集 + 独立留出测试集）
1. **任务池构建原则**：不能再使用每仓只有 1 个固定 Commit 的原始 SWE-smith 64 仓镜像！必须保证训练过程中每个 Step 采样的任务跨越多仓库的**不同历史 Commit**，从而在真实训练中触发跨 Commit 依赖/构建产物复用与有限缓存驱逐。
2. **具体构造路径（二选一，优先方案 A）**：
   - **方案 A（Multi-SWE-bench + `Wmulti-JS+Build` 真实多 Commit 任务池）**：
     - 直接从 `Wmulti-JS+Build` 的 7 仓 ~28 个已验通历史 Commit 对应的 `Multi-SWE-bench` / `SWE-PolyBench` 原始 Issue（含 `problem_statement`、`base_commit`、`test_patch`、`gold_patch`）及每个 Commit 上由 SWE-smith 风格 AST 故障注入（或真实历史 Bug Commit）生成的确定性任务中，构建 **训练集 $\ge 60$ 题（覆盖全部 ~28 Commit）** + **独立留出测试集 $\ge 30$ 题（优先独立 Commit 或独立函数模块）**。
     - 每一道题均需先在干净环境通过 `fail-to-pass` 门禁检查（不打补丁测试失败 `rc != 0`，打入 `gold_patch` 后测试通过 `rc == 0`）。
   - **方案 B（固定轨迹重放预热 + 在线全量 GRPO）**：若先在 `cluster-4090` 调试接口，可先跑 5 步小规模冒烟验证（`N=16`），打通后再在 `cluster-a100` 或 `cluster-5090` 跑正式 40–50 步。

#### Step 5.2：在 `119.8.164.136:443` 启动统一多后端 HTTP/HTTPS 执行服
- 基于现有 `nodelite_v3/server.py` 扩展为支持 4 种后端切换的统一评测服务（命令行参数 `--backend {docker, minisandbox_style, b7_p2_gdsf, nodelite_v3} --budget-bytes <B_max> --fg-concurrency <F>`）：
  - **关键接口**：
    - `POST /register_batch_window`：RL Trainer 在每步 `vLLM` 开始生成 Rollout **之前**，把当前 Step（及可选下一 Step 采样列表）的任务元数据 `(task_id, profile_id, repo, commit)` 推送给执行服——**让 P2 在 GPU 生成 Rollout 期间即可启动后台环境准备！**（对于不支持前瞻的 `Docker` / `MiniSandbox-style` 基线，保持标准按需执行；对于 `B7+P2+GDSF` 与 `NodeLite V3`，同等接收同一批次窗口，确保绝对公平！）
    - `POST /evaluate_batch`：接收模型生成的 `patch` 列表，并发调用 `engine.acquire_sandbox` → `git apply` → `exec_in_sandbox` → `release_sandbox`，返回每条轨迹的 `{task_id, rollout_id, reward, rc, env_wait_ms, attach_ms, exec_ms, cleanup_ms, cache_hit, build_triggered}`。
    - `GET /metrics`：返回本步累计 `evictions`、`evicted_bytes`、`peak_committed_bytes`、`host_cpu_s`、`host_ram_gb`。
- **安全与存储规范（GPU 机端）**：
  - 在 `cluster-a100` 上所有 Checkpoint、日志与 HuggingFace 缓存必须指向大容量数据盘，**严禁写入 `/` 或 `/dev/shm`**；在 `cluster-5090` 上统一写入 `/mnt/Data/nodelite_exp5/`。

#### Step 5.3：运行 4 组完整 RL 对照与独立官方 Docker 评测
1. 固定全部 RL 超参（`seed=2028`、模型 `Qwen2.5-Coder-3B-Instruct` 或 `Qwen3-4B-Instruct`、`lr=1e-6`、`G=4` 或 `8`、KL 系数、max tokens、相同批次采样顺序 `batch_schedule.json`）。
2. 依次切换 `119.8.164.136:443` 的 4 种后端（每次切换前清空对象缓存库与 `costdb.sqlite`，确保同等冷启动），运行完整 `40–50` 步，逐步落盘 `step_metrics.jsonl` 与最终模型权重。
3. **统一独立官方评测**：对 4 组训练产出的最终 Checkpoint（以及 Base 模型）在留出测试集上用 `vLLM` 生成确定性解（greedy 或 `Pass@1`），**全部统一在官方 Docker 容器中执行 `test_patch` 判定 `Pass@1`**。
4. **输出路径**：`/data/nodelite/results/icml2027_final/exp5_rl_multicommit.json` 及 `exp5_rl_curves/*.jsonl`。
5. **验收门禁**：
   - 4 组训练均完整跑满预定步数，0 崩溃、0 环境死锁、0 残留 Overlay 挂载；
   - 逐步日志中 `Gen + EnvWait + Update + Misc ≈ StepWall`（误差 `< 2%`）；
   - `NodeLite V3` 相对 `Docker` 的官方独立 `Pass@1` 与 Reward 波动在随机等价误差范围内（无系统性掉点），且实测 `EnvWait` 与总 GPU-Hours 降幅真实可复核。

---

## 7. Exp. 6（RQ6，P0）：语义等价性、运行时自动回退、对抗失效注入与写隔离安全审计

### 7.1 可直接放入论文的表格模板

#### Table 6A：跨语言干净构建 / 官方 Docker vs NodeLite V3 语义等价性与自动回退矩阵

| 审计工作集与语言 | 对比基线 | 评测样本数 | 判定一致率 (`%`) | 假阳性 `FP` ↓ | 假阴性 `FN` ↓ | 异常 `Exc` ↓ | 自动安全回退触发与通过率 | 状态 |
|---|---|---:|---:|---:|---:|---:|---|---|
| **SWE-smith 真实 LLM Patch (3B + 7B, JS/TS)** | 官方 Docker | `65` (42 + 23) | **`100.0%`** ✅ | **`0`** ✅ | **`0`** ✅ | **`0`** ✅ | `—` | 已完 ✅ |
| **SWE-smith Buggy + Golden 全量审计 (JS/TS)** | 官方 Docker | `240` (120 + 120) | `97.1%` *(精确失败集)* ✅ | **`0`** ✅ | `4` *(上游非确定性)* ✅ | `32/32` *(双边一致)* ✅ | `—` | 已完 ✅ |
| **`Wmulti-JS+Build` 全 Commit 等价校验 (JS/TS)** | 干净独立安装 | `[TODO: ~29]` *(含 `svelte@b0374f88`)* | `[TODO]` *(目标 `100%`)* | `[TODO: 0]` | `[TODO: 0]` | `[TODO: 0]` | `svelte@b0374f88` 校验拦截→自动 fresh 回退→`rc=0` `[TODO]` | 待跑 |
| **`Wmulti-Python` 全 Commit 等价校验 (Python)** | 干净 `venv` / 官方 Docker | `8` | `[TODO]` *(目标 `100%`)* | `[TODO: 0]` | `[TODO: 0]` | `[TODO: 0]` | `[TODO]` | 待跑 |
| **`Wmulti-C/C++` 全 Commit 等价校验 (C/C++)** | 干净编译 / 官方 Docker | `8` | `[TODO]` *(目标 `100%`)* | `[TODO: 0]` | `[TODO: 0]` | `[TODO: 0]` | `[TODO]` | 待跑 |

#### Table 6B：对抗式缓存失效注入、并发预算契约与 CoW 写隔离安全审计表

| 安全与正确性类别 | 审计测试项 | 注入 / 攻击方式 | 预期系统行为 | 实测结果 |
|---|---|---|---|---|
| **CoW 写隔离 (Root)** | `node_modules` 原地篡改隔离 | Rollout A 原地覆盖共享包文件并写哨兵文件 | Rollout B 与只读层哈希 100% 未变，0 哨兵泄漏 *(对比旧硬链接被污染)* | **PASS** ✅ (`test_01` + `exp5_isolation_suite`) |
| **CoW 写隔离 (Rootless)** | `bwrap --overlay` 无 root 写隔离 | 在 `cluster-4090` 无 root 环境下对 Rollout A 原地写破坏 | Rollout B 未受污染，退出后 `chmod -R u+rwx` 零残留 | **PASS** ✅ (`cluster-4090`) |
| **对抗失效注入 1** | `.npmrc` / `.yarnrc.yml` 篡改 | 锁文件不变，仅修改 `.npmrc` 配置项 | `pm_configs_hash` 变化，强制缓存失效并重建（绝不误复用） | `[TODO]` *(已有 `test_04`，补真实仓实测)* |
| **对抗失效注入 2** | `postinstall` 引用的本地脚本内容篡改 | 锁文件与 `package.json` 文本均不变，仅篡改 `scripts/postinstall.js` | `lifecycle_scripts_hash` 捕获脚本内容变化，强制重建 | `[TODO]` *(补真实仓实测)* |
| **对抗失效注入 3** | Workspace / `file:` 本地依赖修改 | 锁文件不变，仅修改本地子包 `package.json` | `local_deps_hash` 变化，强制重建 | `[TODO]` |
| **对抗失效注入 4** | `npm ci` 语义保护 | 存在相似父层但安装命令为 `npm ci` 且 `npm_incremental_compat=False` | 强制走全量干净安装（不违背 `npm ci` 语义） | **PASS** ✅ (`test_04`) |
| **对抗失效注入 5** | Python `pyproject.toml` / C 公共头文件篡改 | 仅修改依赖声明或 `.h` 头文件 | 对应闭包指纹变化，强制失效重建 | `[TODO]` *(已有 `test_13/14`，补真实仓实测)* |
| **并发与容量契约** | 硬容量原子预留 + 4 步死锁打破 | 并发超额预留 + 父层 Pin 阻塞子层构建 | 全程 `peak_committed_bytes <= B_max`，成功触发取消预取/释放父层回退 | **PASS** ✅ (`test_06/07`) |
| **物理存储真实性** | 稀疏文件 + 硬链接 + 驱逐 `statvfs` 核验 | 创建稀疏大文件与硬链接并触发驱逐 | 仅按 `st_blocks×512` 计费（不被 `du -sb` 欺骗），驱逐后 `statvfs` 空间真实释放 | **PASS** ✅ (`test_05` + `SpaceLedger`) |
| **资源无泄漏** | 全量 15 项自动化套件 + 长时运行审计 | `-W error::ResourceWarning` + `/proc/mounts` 核查 | `15/15 PASS`，0 警告，`final_active_pins=0`，`leftover_overlay_mounts=0` | `[TODO]` *(当前 14/14 ✅，补 `test_15` 后复验)* |

### 7.2 零上下文执行手册（Exp. 6）
1. **复用已有 JS/TS 保真度与隔离记录**：`ICML 2027 Paper/exp_results/exp5_llm_patch_fidelity.json`（65/65）、`exp5_eval_fidelity.json`（240 题）、`exp5_isolation_suite.json`（5/5）。
2. **编写并运行 `/data/nodelite/scripts/icml_exp6_equivalence_and_adversarial.py`**（在 `119.8.164.136` 运行）：
   - **Part A（三语言全量等价校验）**：遍历 `Wmulti-JS+Build`（含显式重新纳入测试的 **`sveltejs/svelte@b0374f88`**）、`Wmulti-Python`、`Wmulti-C/C++` 的全部真实 Commit：
     - 分别执行 ① 干净独立构建 + 单测（参考真值）与 ② `NodeLite V3`（启用精确复用 + 增量叠层 + 自动校验回退）+ 单测；
     - 比较退出码、测试通过数与关键构建产物文件存在性/摘要；专门记录 `sveltejs/svelte@b0374f88` 的 `validation_failure_reason`、`fresh_fallbacks` 计数与最终 `rc == 0`。
   - **Part B（真实仓库 5 项对抗式缓存失效注入）**：在真实克隆仓库（`axios`、`audiobookshelf`、`pytest`/`scikit-learn`、`facebook/zstd`）的临时副本上，逐一实施 Table 6B 中的 5 种篡改攻击，断言 `input_fingerprint` 与 `node_id` 严格变化、未命中旧缓存且重新构建后的单测结果与篡改后的干净构建完全一致。
   - **Part C（全量 15 项契约套件 + `cluster-4090` 无 root 隔离复核）**：运行 `python3 -W error::ResourceWarning -m unittest nodelite_v3/tests/test_v3_suite.py -v` 并保存完整输出。
3. **输出路径**：`/data/nodelite/results/icml2027_final/exp6_correctness_adversarial.json`。
4. **验收门禁**：`FP == 0`；全部 5 项对抗注入 100% 触发失效（0 静默误复用）；`svelte@b0374f88` 触发自动回退且最终 `rc == 0`；`15/15` 契约测试与 `LEFTOVER_MOUNTS == 0`。

---

## 8. 通用工程防坑清单与论文填表总验收 Checklist

### 8.1 历史上已踩过的高危工程陷阱（执行 Agent 必须严格遵守）
1. **严禁混淆开发种子与测试种子**：`seed=2027` 曾用于分析 `beta_work=0.20` 与事务性驱逐，**只可作为 Dev/诊断附录**；Exp. 2 与 Exp. 3 论文主表全部使用冻结后的留出种子 **`2028, 2029, 2030`** 报告 `mean ± std`。
2. **严禁使用 `du -sb`（表观大小）记账**：必须始终用 `nodelite_v3/storage_meter.py`（按 `(st_dev, st_ino)` 去重累加 `st_blocks * 512`），并在驱逐后保留 `statvfs` 核验记录。
3. **严禁在 `SpaceLedger.lock` 与 `P2._lock` 间引入 AB-BA 死锁**：修改任何代码时严格保持锁序（在 `ledger.lock` 之外快照窗口与槽位，在 `P2._lock` 之外读取 `total_reserved_bytes()`）。
4. **严禁在 SSH 命令串中自杀**：长命令务必加 `ssh -o ServerAliveInterval=30`；**绝不**把 `pkill -f <script_name>` 写在运行 `<script_name>` 的同一条 `bash -c` 字符串中（会杀掉自己）。
5. **无 Root `bwrap` 清理陷阱**：`bwrap --overlay` 在 userns 中生成的 `workdir/work` 目录权限为 `000`，删除前必须先执行 `chmod -R u+rwx`（已在 `overlay_bwrap.py` 内置，独立脚本同理）。
6. **Git 仓库与环境确定性**：沙箱工作区初始化必须使用 `git init -q` 且把 `node_modules/`、`.venv/`、`build/` 写入 `.git/info/exclude`；所有子进程强制注入 `TZ=UTC`、`LC_ALL=C.UTF-8`、`CI=1`、`NO_COLOR=1`。
7. **大规模 Git 树拉取陷阱**：对 `--filter=blob:none` 浅克隆仓库做批量 blob 读取前，务必先用一次 `git -c fetch.negotiationAlgorithm=noop fetch origin --no-tags --no-write-fetch-head --recurse-submodules=no --filter=blob:none --stdin` 单包预拉取，切勿让 `git cat-file --batch` 逐个触发网络请求。
8. **GPU 集群磁盘安全**：`cluster-a100` 根分区 `/` 极紧，且 `/dev/shm` 不可放持久化 Checkpoint，所有大文件统一写数据盘并在跑完后核对磁盘余量。
9. **每次运行结束必须执行残留挂载清零检查**：`grep " overlay " /proc/mounts | grep "/rollouts/" | wc -l` 必须等于 `0`；异常中断后用 `umount -l` 清理干净再续跑。

### 8.2 推荐执行顺序（最快验证 Kill-Tests）
1. **Day 1（Phase 0 冻结）**：完成 Patch 1–4（`w_gdsf`、`dayjs` 测试修复、`svelte@b0374f88` 回退复核、资源遥测），通过 `15/15` 测试并打 Tag `v3-icml-frozen`。
2. **Day 2–3（Kill-Test #1 & #2 先行）**：构建 `Wmulti-JS+Build`（含 `vuejs/svelte` `BUILD_ARTIFACT` + `prettier`），优先跑通 **Exp. 2 Table 2A（含去 `audiobookshelf` 子表）+ Table 2B（2×3 矩阵）** 的首轮测试种子 `2028`——第一时间确认 `F11-E` 能否在留出种子上战胜 `W-GDSF` 且去掉 `audiobookshelf` 后依然有效，随后补满 `2029, 2030` 与 **Exp. 3 Table 3B/3C**。
3. **Day 4–5（跨语言泛化 + 正确性 + 微基准）**：构建 `Wmulti-Python`（对齐官方 MiniSandbox）与 `Wmulti-C/C++`（公平 `ccache`），一次性跑完 **Exp. 2 Table 2C**、**Exp. 1 Table 1B**、**Exp. 4 Table 4A(补项)/4B**、**Exp. 6 Table 6A/6B**。
4. **Day 6–9（Kill-Test #3 端到端 RL）**：在 `119.8.164.136:443` 启动多后端 HTTPS 执行服，接入 `cluster-a100` 或 `cluster-5090` 跑完 **Exp. 5 Table 5B**（4 组后端 × 40–50 steps）及统一官方 Docker 独立评测。
5. **收尾归档**：将 `/data/nodelite/results/icml2027_final/` 全部 JSON、脚本与矢量 PDF 图表同步回本地并 push 至 `https://github.com/node-lite/nodelite-experiments`（提交前全局扫描确保 **0 明文密钥/密码**），最后逐格填入本文全部 `[TODO]` 并直接同步至 `ICML 2027 Paper/nodelite_icml2027.tex`。
