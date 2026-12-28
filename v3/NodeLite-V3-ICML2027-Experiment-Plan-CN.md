# NodeLite V3（ICML 2027）完整实验设计与零上下文执行手册（Rev. 4 定稿）

> **文档定位**：本文件是 **NodeLite V3** 投稿 ICML 2027 的**唯一权威实验执行规范（Rev. 4）**，已完整修复全部 **6 项已复现实现缺陷**（① 硬预算发布守卫、② `pnpm-workspace.yaml` 子包失效、③ 自动压平不污染 CostDB 全量构建统计、④ JS `postinstall` 间接引用脚本闭包、⑤ Python 递归 `-r/-c` requirements/constraints 闭包、⑥ C/C++ 模板/代码生成输入与 `build/cmake` 源码脚本目录保留），展开全部子表逐行格位，补齐三档缓存预算公式与 C++ `Max-Jaccard` 对照，锁定 **`veRL + vLLM + FSDP + LoRA (BF16, r=32, α=64, dropout=0, use_kl_loss=True)`** 训练配方，并覆盖 **Exp. 1 – Exp. 6** 全部六大实验。
> **阅读与使用铁律**：
> 1. 每一项实验均**先给出可直接填数入论文的标准表格模板**（全部展开至逐行格位，无压缩合并行；经原始 JSON 复算核验的历史锚点标注 `✅`，开发诊断数据标注 `🔧 Dev`，待冻结版实测标注 `□`，不适用或不可比较标注 `—`）。
> 2. 紧随表格之后给出**零上下文可执行手册**（精确到真实代码函数名、配置字段、上游仓库构建路径、评分协议、交接文件 Schema 与验证断言）。
> 3. **工程验收与科学假设严格分离**：工程门禁仅检验数据完整、硬预算守约、正确记账、无崩溃与无残留；任何性能胜负、节省幅度或模型质量均由实测数据客观判定。
> 4. **两步冻结与三层数据分离**：历史数据（`legacy`）、开发数据（`seed=2027`）与冻结留出测试数据（**`seeds = 2028, 2029, 2030`**）物理隔离；首次读取任何留出种子结果后严禁再改算法、超参或题目清单。

---

## 0. 零上下文启动指南：定位、总表、算力预算与资产字典

### 0.1 论文定位、三大贡献与三大审稿人 Kill-Tests
- **论文定位**：**以 JS/TS 生态作为深度核心评估主线，以 Python 与 C/C++ 作为跨语言泛化验证**。
- **默认主线配置（`NodeLite-V3`）**：`use_whole_tree_view=False, enable_p2=True, enable_rg_exact=True, enable_rg_incremental=True, enable_costdb_parent_select=True, enable_costdb_dispatch=False, eviction_policy="f11_e", transactional_evict_precheck=True`。
  1. **P2（Pipelined Environment Preparation）**：有界后台工位（`k=2`）提前准备未来可见窗口内的环境、Single-Flight 去重与原子空间账本（`SpaceLedger`）。
  2. **Resource Graph（Cross-Version Resource Reuse）**：内容寻址只读 OverlayFS 分层 DAG（`DEP_ROOT` / `BUILD_ARTIFACT` / 有界 `INCREMENTAL_DELTA`，`max_overlay_depth=2`、`compaction_ratio=0.60`）与完整输入闭包指纹（JS：锁文件 + manifest + `.npmrc`/PM 配置 + 生命周期脚本及静态递归引用的本地脚本/动态脚本保守隔离 + `package.json` 与 `pnpm-workspace.yaml` 全部工作区成员；Python：从实际安装命令出发递归解析 `-r/-c`、本地 `-e` 与 `--find-links`；C/C++：配置/模板/代码生成/源码全闭包并区分源码内 `build/cmake` 与构建输出目录；加运行时 ABI）。
  3. **CostDB（`F11-E` Graph- & Pipeline-Aware Cache Management）**：在线被动 EWMA 成本模型（压平后的增量构建端到端耗时与验证失败回退惩罚严格归入 `delta_build`、绝不污染 `warm_cache_build` 与 `_node_build_ms`，且采用样本数经验贝叶斯收缩权重 $w_{\text{obs}} = n/(n+0.5)$ 自主识别并拒绝 `fmt`/`zstd` 等头文件级联慢增量）+ 反事实并发 Makespan 仿真驱逐（`F11-E`）+ 最低预测成本父层选择。*(无容量约束跨步派发 `enable_costdb_dispatch=True` 仅作为 Exp. 3 负面消融对照。)*
- **必须正面回答的三大审稿人 Kill-Tests**：
  1. **Kill-Test #1（同窗口公平归因与容量×并发解耦）**：给简单启发式策略 **`Window-aware GDSF (W-GDSF)`** 完全相同的未来可见窗口 $W$ 后，`F11-E` 是否仍胜出？且在 **3 档容量 × 2 档并发（72 格）** 下表现如何？
  2. **Kill-Test #2（去 `audiobookshelf` 跨仓泛化与跨语言泛化）**：在留出种子 `2028/2029/2030` 去掉 `audiobookshelf` 后，以及 Python（对齐官方 SWE-MiniSandbox）与 C/C++（同等磁盘预算 `ccache`）上是否仍稳定有效？
  3. **Kill-Test #3（3 模型 × 3 种子端到端 RL GPU-Hours 收益）**：在 **`veRL + vLLM + FSDP + LoRA (BF16, r=32, α=64, dropout=0)`** 统一配方下，跨 3 个模型（Qwen 4B / Qwen 7B / 非 Qwen Llama 8B）× 3 个种子（`2028/2029/2030`）× 80 steps 的多 Commit 有界缓存在线 RL 中（主模型含第 5 组 `P2+RG+W-GDSF`），最终节省多少分配 `GPU-h` 并保持独立 Docker 评测 `Pass@1` 非劣？

### 0.2 六大实验总览、19 张具名表（21 表块）与运行规模总预算

| 实验 | 对应论文具名表格 | 核心研究问题（RQ） | 优先级 | 执行机器 | 规模与预估必做 GPU 卡时（LoRA BF16，8×L40S 基准，以 2-step 联调实测校准） | 当前状态 |
|---|---|---|---|---|---|---|
| **Exp. 1** | **Table 1A**（36 仓候选切换审计）<br>**Table 1B-Static**（14 行物理占盘）<br>**Table 1B-Dynamic**（5 行运行时开销） | RQ1：跨版本候选机会多大？真实物理块占盘与运行时 CPU/RAM/I/O 开销如何？ | P1 | `119.8.164.136` | `0 GPU-h`（纯 CPU） | 1A 已复算 ✅；1B 64 仓旧数系 `du -sb` 须用 `measure_dir_usage()` 重扫 |
| **Exp. 2** | **Table 2A**（面板 A 9 行 + 面板 B 7 行）<br>**Table 2A-sub**（去 `audiobookshelf` 4 行）<br>**Table 2B**（2×3 共 72 格矩阵）<br>**Table 2C**（Python 5 行 + C++ 5 行） | RQ2：在多 Commit 有界物理缓存下，NodeLite V3 相对外部与同构强基线加速多少？ | **P0** | `119.8.164.136` | `0 GPU-h`（纯 CPU，`150` 独立运行） | 冻结清单与驱动后跑 `2028/2029/2030` |
| **Exp. 3** | **Table 3A**（W30 32 GiB 无容量压力边界）<br>**Table 3B**（9 行单因子链含 `M1a`）<br>**Table 3B-LOO**（3 行去项消融）<br>**Table 3C**（18 行负面与敏感性） | RQ3：P2、拆层、RG 精确/增量、CostDB 父层选择、W-GDSF 与 `F11-E` 各自净贡献是多少？ | **P0** | `119.8.164.136` | `0 GPU-h`（纯 CPU，去重后新增 `54` 运行；Exp. 2+3 合计 **`204`** 运行） | 3A 已复核 ✅；3B/3C 待冻结后跑 `2028/2029/2030` |
| **Exp. 4** | **Table 4A**（25 行纯 CPU 高并发）<br>**Table 4B**（20 行叠层微基准）<br>**Table 4C（必做）**（15 行 RL 5-step 单变量压测 × 3 种子） | RQ4：高并发（至 `N=256`）、无 root 集群、叠层深度与真实 RL 并发压力下扩展性如何？ | **P0** | `119.8.164.136` + `cluster-4090` + GPU 节点 | **`90–120 GPU-h`** *(Table 4C 45 组×5 steps 必做；4A/4B 为 0)* | 4A 已有 20 行历史 ✅；补 5 行 + 4B + **必做 4C** |
| **Exp. 5** | **Table 5A**（附录双面板：A100 4 行 + L40S 2 行）<br>**Table 5B（必做）**（12 行：3 模型 × 3 种子 × 80 steps） | RQ5：在多模型多种子真实在线 RL 中，节省多少分配 `GPU-h` 并保持独立评测 `Pass@1` 非劣？ | **P0** | GPU 节点 + 隔离 CPU 执行服 | **`1,150–1,560 GPU-h`** *(LoRA BF16 27 组×80 steps + 30 次留出集推理)* | 5A 已复算 ✅；5B 为核心必做主实验 |
| **Exp. 6** | **Table 6A**（8 行：历史 2 + 三语言 3 + **3 模型分列**）<br>**Table 6A-Fallback**（4 行自动回退分面）<br>**Table 6B**（13 行可观察对抗与隔离断言） | RQ6：与干净/Docker 是否语义等价？异常增量能否自动回退？是否零写污染、零越界？ | **P0** | `119.8.164.136` + `cluster-4090` | `0 额外 GPU-h` *(复用 Exp. 5 全部 1,800 个留出集补丁机会)* | 6A 历史 2 行已纠偏 ✅；补正/负例、回退与对抗注入 |
| **总计（必做）** | **19 张具名表（21 个表块）** | 覆盖全部 RQ1–RQ6 与三大 Kill-Tests | — | 1 台 32c CPU 机 + 8 卡 GPU 节点（多 GPU 并行须独立 CPU 隔离） | **合计约 `1,240–1,680 GPU-h`** *(单台 8×L40S 约 6.46–8.75 天；须以 2-step 联调实测重估排期)* | 核心 6 项代码 Bug 已在本地修完并过 23/23 + 3/3×3 + 7/7×3 + 3/3×2 |

### 0.3 硬件拓扑与代码/数据路径字典（严禁写入任何明文密码或 Token）

| 节点角色 | SSH 连接目标 | 硬件规格 | 数据与工具链根路径 | 约束与用途 |
|---|---|---|---|---|
| **主 CPU 沙箱执行机** | `root@119.8.164.136` | 32 vCPU / 62 GiB RAM / 2 TB XFS (`reflink=1, ftype=1`) | `/data/nodelite/`；venv `/data/nodelite/venv/bin/python`；Node 18/20/22 + yarn/pnpm/npm/bun 在 `/data/nodelite/toolchain/`；Docker 可用 | Exp. 1–4、Exp. 6 主机；Exp. 4C/5B 远程 HTTPS 执行服（`:443`） |
| **无 Root 集群 A** | `cluster-4090` (`147.8.181.249`) | 4×RTX 4090 / 64 vCPU / 247 GiB RAM / NVMe | `/mnt/data/users/xingkun`；无 root；`bubblewrap 0.11.1` (`--overlay-src/--overlay`) | Exp. 4A `bwrap` `N=256` 正式落盘、Exp. 6 无 root 隔离复核、2-step RL 联调 |
| **GPU 训练节点 B** | 老白 `8×L40S` / `cluster-a100` (`147.8.181.136`) / `cluster-5090` (`147.8.181.250`) | 8×L40S 或 8×A100-80GB 或 8×RTX 5090 | `cluster-a100` **严禁向 `/` 或 `/dev/shm` 存大文件**；`cluster-5090` 用 `/mnt/Data` | Exp. 4C & Exp. 5B；若两台 GPU 并行，**严禁共享同一个未隔离的执行服**，必须按作业分配独立 `store_root`、`costdb.sqlite`、监听端口与 CPU 核配额（或两台独立 CPU 机） |

**真实代码模块与接口速查（`nodelite_v3/`）**：
- `config.py`：`NodeLiteConfig`（已含 `eviction_policy ∈ ("lru","gdsf","w_gdsf","f11_e")`、`transactional_evict_precheck: bool = True`）及 `.preset()`（含新增 `"P2+RG-MaxJ+LRU"`、`"P2+RG+W-GDSF"`、`"NodeLite-V3"`；固定 `P2+RG+LRU / P2+RG+GDSF / P2+RG+W-GDSF / NodeLite-V3` 均为 `enable_costdb_parent_select=True, enable_costdb_dispatch=False`）。
- `storage_meter.py`：导出 `measure_dir_usage(path)` → `DirUsage(allocated_bytes, logical_bytes, n_files, n_unique_inodes)` *(字段名为 `.n_files`，非 `.file_count`)*、`statvfs_free_bytes(path)`、`statvfs_used_bytes(path)`。
- `fingerprinting.py`：`build_profile_specs()` —— **仅通过 `roots[].build_commands` 生成 `BUILD_ARTIFACT`**；已支持解析 `pnpm-workspace.yaml` 与 `package.json` 的正/负向 `!` 工作区 glob 并哈希全部子包 `package.json`；已支持 JS 生命周期脚本静态 BFS 递归追踪（`require`/`import`/`export from`/`readFile[Sync]`/`patch-package`/`.sh` 及动态调用保守全树隔离 + `supports_incremental=False`）、Python 从实际安装命令递归解析 `-r/-c`/本地 `-e`/`--find-links`（防环，缺失/远程引用保守回退）、以及 C/C++ 模板/代码生成全输入闭包（包含 `.in` 与源码内 `build/cmake` 脚本目录，仅排除纯文档/媒体与真实构建输出目录）。
- `costdb.py`：`CostDB`（已实现 `w_gdsf`、反事实仿真计时 `sim_calls / sim_total_s`、经验贝叶斯增量预测收缩 $w_{\text{obs}} = n/(n+0.5)$，并确保 `delta_build` 绝不污染 `warm_cache_build` 与 `_node_build_ms`）。
- `pipeline_p2.py`：`SpaceLedger`（已实现 `lock_wait_s`、`transactional_evict_precheck` 与硬预算原子发布守卫，绝不允许超过 `B_max` 发布）+ `P2Pipeline`（已将自动压平归入 `delta_build` 端到端成本，并在校验失败回退全量时向 `warm_cache_build` 记真全量耗时、向 `delta_build` 记全流程失败惩罚）。
- `engine.py`：`NodeLiteEngine.run_task_stream(tasks, exec_fn=..., window_size=16)`（`window_size` 为入参）。
- `telemetry.py`：`HostResourceMonitor`（进程树 CPU/RSS、`/proc/<pid>/io` 进程级 I/O、可选 Docker daemon cgroup v2 归属，以及共享唯一 inode 去重的三层独立物理峰值：`peak_ledger_committed_bytes`、`peak_store_plus_staging_bytes` 严排 `rollouts/pm_cache/costdb.sqlite`、`peak_scratch_bytes`）与 `NvmlGpuMonitor`（1s `pynvml` 空闲采样与 `Allocated GPU-h`）。
- `server.py`：`JobEvalCoordinator` + FastAPI 5 后端并发作业隔离评估服（`--job-id`/`--port`/`--store-root`/`--backend`/`--budget-bytes`/`--fg-concurrency`/`--pm-cache-snapshot`；`/health`、`/window/register`、`/batch/eval`、`/metrics`；显式 `EvalStatus` 8 态枚举、依赖作用域拒绝、`bug_patch | test_patch | pred_patch` 合并有效改动重编、受保护测试 ID/非空执行数检验与幂等 `rollout_id` 去重）。
- `tests/test_v3_suite.py`：**25 项自动化验收测试**（含 `test_15` W-GDSF 反向 $H$、`test_16` 事务预检开关、`test_17` 硬预算后置拒绝、`test_18` `pnpm-workspace.yaml` 子包失效、`test_19` 自动压平 CostDB 隔离与验证失败回退计时/内存预测、`test_20` CostDB 自主拒绝慢压平增量 vs Max-Jaccard 盲选对照、`test_21` JS 生命周期间接引用脚本闭包与 `--ignore-scripts` 语义、`test_22` Python 递归 `-r/-c` requirements 与 extras、`test_23` C/C++ `config.h.in` 模板输入与 `build/cmake` 源码目录保留、`test_24` 三层物理占盘隔离与硬链接去重、`test_25` 5 后端合并改动重编/作用域守卫/幂等去重）。

---

## 1. Phase 0：代码修补现状、剩余工程项与两步冻结门禁

### 1.1 已完成并本地验证通过的核心代码修复（同步至执行机并 push GitHub 后即复验冻结）
1. **已修复 Bug #1（硬缓存上限原子发布守卫）**：`pipeline_p2.py` 的 `_reconcile_post_build_budget()` 与最终发布锁严格校验 `ready + other_res + actual_bytes <= B_max`；单任务自身必需层超过 `B_max` 或并发等待超时均直接抛 `BudgetExceededError` 并清理暂存、绝不越界发布（已通过 `test_17` + GPT `check_nodelite_rev2.py` 连续 3 轮 `7/7 PASS` + 并发 `36+36 MiB` 持锁/释放验证）。
2. **已修复 Bug #2（`pnpm-workspace.yaml` 子包依赖失效）**：`fingerprinting.py` 新增 `_parse_pnpm_workspace_globs()` 与 `_expand_workspace_manifests()`，支持正/负 `!` glob 展开并纳入 `local_deps_hash` 与 `DEP_ROOT`（已通过 `test_18` + `check_nodelite_rev2.py` `pnpm_yaml` & `package_json_workspaces_control`）。
3. **已修复 Bug #3（自动压平与失败回退的 CostDB 成本归属）**：`pipeline_p2.py` 与 `costdb.py` 将触发自动压平的增量构建端到端耗时归入 `action_kind = "delta_build"`（不污染 `warm_cache_build` 的内存 EWMA、SQLite 表、`_node_build_ms` 与 `predict_fresh_ms`，同时更新真实压平占盘 `_node_alloc_bytes`）；验证失败回退全量时向 `warm_cache_build` 仅记重置后的真全量耗时并向 `delta_build` 追加失败总惩罚；`predict_delta_ms` 采用样本数收缩 $w_{\text{obs}} = n/(n+0.5)$（已通过 `test_19`（含验证失败回退计时、内存预测与物理占盘更新断言）、`test_20` 与 GPT 原版 `check_nodelite_compaction.py` 默认与 `--cost-parent` 双模式各 **`3/3 PASS`**）。
4. **已修复 Bug #4（JS 生命周期间接引用脚本闭包）**：`fingerprinting.py` 新增 `_resolve_js_local_target()` 与 `_trace_js_lifecycle_closure()`，从 `postinstall`/`prepare` 等生命周期命令出发静态 BFS 追踪 `require('./...')`、`import`、`export ... from`、`readFile[Sync]`、`patch-package`（`patches/`）与 `.sh` 本地脚本；若存在动态 `require(expr)`、`eval`、`new Function`、`child_process` 或无法静态闭合的命令，仅对该类 profile 保守回退全树非文档输入哈希并置 `supports_incremental=False`（无关 `README.md` 在静态闭合场景下不误失效；已通过 `test_21` + GPT `check_nodelite_rev3_inputs.py --case js` 连续 3 轮 `correct=True, same_input_hit=True`）。
5. **已修复 Bug #5（Python 递归 `-r/-c` requirements 与 constraints 闭包）**：`fingerprinting.py` 新增 `_extract_python_cli_req_files()` 与 `_parse_python_req_files_recursive()`，从实际 `install_commands` 出发解析 `-r/--requirement/-c/--constraint/--find-links`，按引用文件相对路径防环递归哈希全部嵌套文件、本地 `-e` manifest 与本地 wheel；遇缺失或远程 include 时安全回退并置 `supports_incremental=False`（已通过 `test_22` + GPT `check_nodelite_rev3_inputs.py --case py` 连续 3 轮 `correct=True, same_input_hit=True`）。
6. **已修复 Bug #6（C/C++ 模板/代码生成输入与 `build/cmake` 源码目录保留）**：`fingerprinting.py` 升级 `_collect_c_cpp_closure(..., build_output_dir=...)`，将 `.in` 模板、代码生成脚本与全部非文档/非媒体仓库输入纳入构建配置键，且显式保留源码仓库中检入的 `build/cmake`、`build/meson` 等构建脚本目录（如 `zstd`），仅排除实际 `target_subpath` 编译输出目录与纯文档（已通过 `test_23` + GPT `check_nodelite_rev3_inputs.py --case cpp` 连续 3 轮 `correct=True, same_input_hit=True`）。
7. **已实现 Phase 0 算法开关与基线**：`eviction_policy="w_gdsf"`（`test_15` 含反向 $H$ 断言）、`transactional_evict_precheck`（`test_16`）与 `"P2+RG-MaxJ+LRU"` / `"P2+RG+W-GDSF"` / `"NodeLite-V3"` 预设。

### 1.2 已完成的 Phase 0 工程件（`telemetry.py`、`server.py` 与全套 `icml_*.py` 驱动）
- **已完成项 A（`nodelite_v3/telemetry.py` + `storage_meter.measure_paths_usage`）**：实现 `HostResourceMonitor`（`cpu_user_s`/`cpu_sys_s`/`peak_rss_mib`/进程 `/proc/<pid>/io`/Docker daemon cgroup v2 归属，绝不把整机 `/proc/net/dev` 归给单实验）、共享唯一 inode 去重的三层独立磁盘峰值（`peak_ledger_committed_bytes`、`peak_store_plus_staging_bytes` 严排 `rollouts/pm_cache/costdb.sqlite`、`peak_scratch_bytes`）与 `NvmlGpuMonitor`（已过 `test_24`）。
- **已完成项 B（`nodelite_v3/server.py` 5 后端作业隔离并发评估服）**：完整支持 `--job-id --port --store-root --backend {docker, tarball_js, b7_p2_gdsf, p2_rg_w_gdsf, nodelite_v3} --budget-bytes --fg-concurrency --pm-cache-snapshot` 与 `/health`、`/window/register`、`/batch/eval`、`/metrics`，覆盖合并有效改动重编、依赖作用域拒绝、受保护测试检验与幂等 `rollout_id` 去重（已过 `test_25`）。
- **已完成项 C（全套冻结与跑数驱动 `v3/scripts/icml_*.py`）**：`icml_freeze_catalogs_and_budgets.py`、`icml_exp1_static_storage.py`、`icml_exp2_exp3_runner.py`（精确去重 204 次 CPU 运行）、`icml_exp4_overlay_depth_microbench.py` 与 `icml_exp6_correctness_and_adversarial.py`。

### 1.3 两步冻结与强制门禁命令（程序化断言测试集 + 零残留安全计数）
```bash
# Step A：代码冻结门禁（119.8.164.136 独立检出目录，归档 SHA、diff、后端与原始日志）
set -euo pipefail
REPO_DIR=/data/nodelite/work_icml2027/v3
JOB_ROLLOUT_PREFIX="/rollouts/"   # 共用主机时替换为具体作业路径前缀，如 /data/nodelite/jobs/freeze/rollouts/
cd "$REPO_DIR"
git rev-parse HEAD > freeze_git_sha.txt
git diff --stat > freeze_git_diff_stat.txt

# 1) 程序化校验全部 27 项必选单测 ID、0 fail、0 error、0 skip，并记录实际执行的沙箱后端分支
/data/nodelite/venv/bin/python -W error::ResourceWarning - <<'PY'
import json, os, shutil, subprocess, unittest
from pathlib import Path

is_linux_root = (os.name == "posix" and hasattr(os, "geteuid") and os.geteuid() == 0 and Path("/proc/mounts").exists())
has_bwrap_overlay = False
if shutil.which("bwrap") is not None:
    r = subprocess.run(["bwrap", "--help"], capture_output=True, text=True)
    has_bwrap_overlay = "--overlay-src" in (r.stdout + r.stderr)
cow_backends = ["overlay_priv"] if is_linux_root else ["mock"]
if has_bwrap_overlay and Path("/proc/mounts").exists():
    cow_backends.append("overlay_bwrap")

suite = unittest.defaultTestLoader.loadTestsFromName("nodelite_v3.tests.test_v3_suite")
discovered = sorted(t.id().rsplit(".", 1)[-1] for g in suite for t in g)
required = [f"test_{i:02d}_" for i in range(1, 28)]
missing = [p for p in required if not any(name.startswith(p) for name in discovered)]
assert not missing, f"Missing required tests: {missing}"
res = unittest.TextTestRunner(verbosity=2).run(suite)
report = {
    "test_01_cow_backends_executed": cow_backends,
    "unit_suite_default_backend": "mock",
    "discovered_count": len(discovered),
    "discovered_ids": discovered,
    "tests_run": res.testsRun,
    "failures": len(res.failures),
    "errors": len(res.errors),
    "skipped": len(res.skipped),
}
print("UNIT_FREEZE_REPORT=" + json.dumps(report, ensure_ascii=False))
assert res.testsRun >= 27 and res.wasSuccessful() and len(res.skipped) == 0, report
PY

# 2) 全部外部回归脚本：rev4 全栈审核 (23/23) + rev3 输入闭包 (3/3) + rev2 硬预算/pnpm (7/7) + 压平双模式 (各 3/3)
/data/nodelite/venv/bin/python /data/nodelite/work_icml2027/scripts/check_nodelite_rev4.py "$REPO_DIR"
/data/nodelite/venv/bin/python /data/nodelite/work_icml2027/scripts/check_nodelite_rev3_inputs.py "$REPO_DIR"
/data/nodelite/venv/bin/python /data/nodelite/work_icml2027/scripts/check_nodelite_rev2.py "$REPO_DIR"
/data/nodelite/venv/bin/python /data/nodelite/work_icml2027/scripts/check_nodelite_compaction.py "$REPO_DIR"
/data/nodelite/venv/bin/python /data/nodelite/work_icml2027/scripts/check_nodelite_compaction.py "$REPO_DIR" --cost-parent

# 3) 当前挂载命名空间零残留检查（awk 在 0 匹配时退出码仍为 0，不会在 pipefail 下误失败）
LEFTOVER_MOUNTS=$(awk -v p="$JOB_ROLLOUT_PREFIX" '$3=="overlay" && index($2, p) > 0 {n++} END {print n+0}' /proc/mounts)
echo "LEFTOVER_MOUNTS=$LEFTOVER_MOUNTS"
test "$LEFTOVER_MOUNTS" -eq 0
```
- 同时在 `cluster-4090` 复核 `test_01_cow_write_isolation`（真 `bwrap`）、并在 `119.8.164.136` 跑通 Python 真 `venv`+C 扩展编译与 C/C++ 真 `ccache` 构建冒烟（分别记录特权 `overlay_priv`、`bwrap` 与 `mock` 各自执行的测试分支）→ 归档 `freeze_git_sha.txt` / 差异 / 原始日志并打 Tag **`v3-icml-code-frozen`**。
- **Step B（数据与驱动冻结 `v3-icml-data-frozen`）**：生成并冻结全部 6 类交接件（`manifest.json`/`catalog.json`、`runs.jsonl`/`streams/`、`preflight.json`、`run.json`/`tasks.jsonl`/`events.jsonl`、`rl_steps.jsonl`/`eval_pairs.jsonl`、`tables/`/`checks.json`），在 Dev 种子 `2027` 完成最小试交接闭环（就绪命中 + 真实构建 + 驱逐 + 预算拒绝 + 正负例 + 受控回退 + 2-step RL 联调产表），并先跑完 Exp. 6 新清单基础等价性后再解锁留出测试种子 **`2028, 2029, 2030`**。

---

## 2. Exp. 1（RQ1）：跨版本候选切换审计、常驻物理占盘与运行时开销

### 2.1 可直接放入论文的表格模板（全部展开）

#### Table 1A：三语言公开多 Commit 基准静态候选切换审计（36 仓，1,205 次候选切换，已复算 ✅）

| Ecosystem | Benchmark Sources | Repos | Sampled Commits | Candidate Transitions (`After First`) | Static Key | Repeated Keys / Eligible |
|---|---|---:|---:|---:|---|---:|
| **JS / TS**（主线） | Multi-SWE-bench + SWE-PolyBench | `13` ✅ | `571` ✅ | `558` ✅ | Dependency closure | **`109 / 558 (19.5%)`** ✅ |
| **Python**（泛化） | SWE-bench Verified (12) + SWE-PolyBench (4) | `16` ✅ | `443` ✅ | `427` ✅ | Dependency closure | **`128 / 427 (30.0%)`** ✅ |
| **C / C++**（泛化） | Multi-SWE-bench (C 3 + C++ 4) | `7` ✅ | `227` ✅ | `220` ✅ | Build configuration | **`45 / 220 (20.5%)`** ✅ |
| **Total (Scale)** | **Three SWE Benchmarks** | **`36`** ✅ | **`1,241`** ✅ | **`1,205`** ✅ | `—` | `—` |

> *表注*：`1,205 = 1,241 − 36` 为排除每仓首次提交后的静态可检查候选切换次数（统计静态键与本仓任一更早样本重复的机会，不代表全部自动等价复用）。因三种生态静态键语义不同，Total 行仅汇总规模。补充静态候选特征见附录 Table A1：JS/TS 449 次未精确命中的静态增量候选为 `337 (J≥0.35)` / `292 (J≥0.70)` / `178 (J≥0.90)`，Monorepo 子根命中 `vuejs 51.4%`、`vscode 48.9%`、`prettier 37.4%`；Python 4 个原生扩展仓（144 次）原生扩展输入键重复为 `56/144 (38.9%)`，但复用完整编译产物需同时匹配 `.venv` 依赖键——按旧版静态键的联合重复理论上限仅 `<= 23/144 (15.97%)`，最终联合命中率须按新版归一化依赖指纹重算；C/C++ 公共头文件键重复 `23/220 (10.5%)`，各仓未改源码比例中位数的算术平均为 `74.9%`。

#### Table 1B-Static：常驻物理存储占用对比（14 独立行，严格按唯一 inode `st_blocks × 512` 实测）

| Workload | Method | Profiles | Tasks | Source (`GB`) | Toolchain (`GB`) | Env Cache (`GB`) | Total Allocated (`GB`) ↓ | `MB / task` ↓ | Saving vs Docker (`%`) ↑ |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|
| **SWE-smith JS/TS (64 仓)** | `Docker` (`overlay2` 实测) | `64` | `11,105` | `—` | `—` | `□` | `□` | `□` | `0.0%` |
| **SWE-smith JS/TS (64 仓)** | `Tarball-JS` (`MiniSandbox-style`) | `64` | `11,105` | `□` | `□` | `□` | `□` | `□` | `□` |
| **SWE-smith JS/TS (64 仓)** | **`NodeLite (Prepared View)`** | `64` | `11,105` | `□` | `□` | `□` | **`□`** | **`□`** | **`□`** |
| **`Wmulti-JS+Build`** | `Docker` (per-commit images) | `29` | `87` | `—` | `—` | `□` | `□` | `□` | `0.0%` |
| **`Wmulti-JS+Build`** | `Tarball-JS` (`MiniSandbox-style`) | `29` | `87` | `□` | `□` | `□` | `□` | `□` | `□` |
| **`Wmulti-JS+Build`** | `B7` (整仓单层视图) | `29` | `87` | `□` | `□` | `□` | `□` | `□` | `□` |
| **`Wmulti-JS+Build`** | **`NodeLite V3 (RG DAG)`** | `29` | `87` | `□` | `□` | `□` | **`□`** | **`□`** | **`□`** |
| **`Wmulti-Python`** | `Docker` (per-commit images) | `8` | `24` | `—` | `—` | `□` | `□` | `□` | `0.0%` |
| **`Wmulti-Python`** | `Tarball-Py` (`MiniSandbox-style`) | `8` | `24` | `□` | `□` | `□` | `□` | `□` | `□` |
| **`Wmulti-Python`** | `B7` (整仓单层视图) | `8` | `24` | `□` | `□` | `□` | `□` | `□` | `□` |
| **`Wmulti-Python`** | **`NodeLite V3 (RG DAG)`** | `8` | `24` | `□` | `□` | `□` | **`□`** | **`□`** | **`□`** |
| **`Wmulti-C/C++`** | `Docker + ccache` (`2G`) | `8` | `24` | `—` | `—` | `□` | `□` | `□` | `0.0%` |
| **`Wmulti-C/C++`** | `B7 + ccache` (`2G`) | `8` | `24` | `□` | `□` | `□` | `□` | `□` | `□` |
| **`Wmulti-C/C++`** | **`NodeLite V3 + ccache`** (`2G`) | `8` | `24` | `□` | `□` | `□` | **`□`** | **`□`** | **`□`** |

> *表注*：`Saving vs Docker (%) = 100 × (1 − Method / Docker)`。严格以 `storage_meter.measure_dir_usage().allocated_bytes`（共享单一 `(st_dev, st_ino)` 去重集）计量；XFS reflink 若跨 inode 共享块则以独占文件系统/配额差值校准。历史 64 仓 `exp1_storage_64.json`（`104.09 / 15.62 / 48.50 GB`）系 `du -sb` 表观大小，仅作附录备注，本表全部重扫真实物理块。

#### Table 1B-Dynamic：有界缓存运行期动态峰值与宿主开销（`Wmulti-JS+Build`，`B_med`，`F=1`，留出种子 `2028/2029/2030` 均值 ± 样本标准差）

| Method | Budget `B` (`GB`) | Peak Ledger (`GB`) | Peak Store+Staging (`GB`) | Peak Scratch (`GB`) | CPU Time (`CPU-s`, 含 daemon 归属) | Peak RSS (`GiB`) | Process Read / Write (`GB`) | Lock / Sim (`s`, 分列) |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| `Docker`, LRU | `□` | `—` | `□` | `□` | `□` | `□` | `□ / □` | `—` |
| `Tarball-JS`, LRU | `□` | `—` | `□` | `□` | `□` | `□` | `□ / □` | `—` |
| `B7 + P2`, GDSF | `□` | `□` | `□` | `□` | `□` | `□` | `□ / □` | `□ / —` |
| `P2 + RG`, W-GDSF | `□` | `□` | `□` | `□` | `□` | `□` | `□ / □` | `□ / —` |
| **`NodeLite V3`, F11-E** | `□` | **`□`** | **`□`** | **`□`** | **`□`** | **`□`** | **`□ / □`** | **`□ / □`** |

### 2.2 零上下文执行手册（Exp. 1）
- Table 1A 直接复算自 `v3/results/v3_stage0a_multicommit_audit.json` 与 `v3_stage0a_polyglot_audit.json`；Table 1B-Static 编写 `/data/nodelite/scripts/icml_exp1_static_storage.py` 从 `docker info --format '{{.DockerRootDir}}'` 读取真实 Docker 根并重扫 64 仓与 3 套多版本冻结目录（排除 `rollouts/`、`pm_cache/` 与 `costdb.sqlite`）；Table 1B-Dynamic 由 Exp. 2 正式驱动的 `HostResourceMonitor`（对 Docker 结合 cgroup `cpu.stat`/`io.stat` 统计 daemon 开销）自动汇总输出至 `/data/nodelite/results/icml2027_final/exp1_storage_overhead.json`。

---

## 3. Exp. 2（RQ2，P0 核心主实验）：多版本有界缓存主对比、去单仓泛化、2×3 交叉控制与跨语言泛化

### 3.1 可直接放入论文的表格模板

#### Table 2A：JS/TS 多 Commit 有界物理缓存主表（`Wmulti-JS+Build`，`29 commits × 3 epochs = 87 tasks`，留出种子 `2028/2029/2030` 均值 ± 样本标准差）

**面板 A：中等物理缓存预算（`B_med`, `F = 1`，全 9 种方法正面对比）**

| Method | Valid Paired Seeds | Completed / `N` | Wall (`s`) ↓ | `Σ wait` (`s`) ↓ | TTFE (`s`) ↓ | Ready (`%`) ↑ | Ledger Peak / `B` *(worst)* | Store+Staging Peak / `B` *(worst)* | `×` vs `B7-G` ↑ | `Δ` vs `W-G` (`%`) ↓ |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| `Docker`, LRU | `□ / 3` | `□ / 87` | `□` | `□` | `□` | `□` | `—` | `□` | `□` | `—` |
| `Tarball-JS` (`MiniSandbox-style`), LRU | `□ / 3` | `□ / 87` | `□` | `□` | `□` | `□` | `—` | `□` | `□` | `—` |
| `B7` on-demand (`B7-OD`), LRU | `□ / 3` | `□ / 87` | `□` | `□` | `□` | `□` | `□` | `□` | `□` | `—` |
| `B7 + P2`, LRU | `□ / 3` | `□ / 87` | `□` | `□` | `□` | `□` | `□` | `□` | `□` | `—` |
| `B7 + P2`, GDSF (`B7-G`) | `□ / 3` | `□ / 87` | `□` | `□` | `□` | `□` | `□` | `□` | `1.00×` | `—` |
| `P2 + RG`, LRU | `□ / 3` | `□ / 87` | `□` | `□` | `□` | `□` | `□` | `□` | `□` | `—` |
| `P2 + RG`, GDSF (`RG-G`) | `□ / 3` | `□ / 87` | `□` | `□` | `□` | `□` | `□` | `□` | `□` | `—` |
| `P2 + RG`, W-GDSF (`W-G`) | `□ / 3` | `□ / 87` | `□` | `□` | `□` | `□` | `□` | `□` | `□` | `0.0%` |
| **`NodeLite V3`, F11-E** | **`□ / 3`** | **`□ / 87`** | **`□`** | **`□`** | **`□`** | **`□`** | **`□`** | **`□`** | **`□`** | **`□`** |

**面板 B：紧物理缓存压力分面（`B_tight`, `F = 1`，7 种方法）**

| Method | Valid Paired Seeds | Completed / `N` | Wall (`s`) ↓ | `Σ wait` (`s`) ↓ | TTFE (`s`) ↓ | Ready (`%`) ↑ | Ledger Peak / `B` *(worst)* | Store+Staging Peak / `B` *(worst)* | `×` vs `B7-G` ↑ | `Δ` vs `W-G` (`%`) ↓ |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| `Docker`, LRU | `□ / 3` | `□ / 87` | `□` | `□` | `□` | `□` | `—` | `□` | `□` | `—` |
| `Tarball-JS` (`MiniSandbox-style`), LRU | `□ / 3` | `□ / 87` | `□` | `□` | `□` | `□` | `—` | `□` | `□` | `—` |
| `B7 + P2`, GDSF (`B7-G`) | `□ / 3` | `□ / 87` | `□` | `□` | `□` | `□` | `□` | `□` | `1.00×` | `—` |
| `P2 + RG`, LRU | `□ / 3` | `□ / 87` | `□` | `□` | `□` | `□` | `□` | `□` | `□` | `—` |
| `P2 + RG`, GDSF (`RG-G`) | `□ / 3` | `□ / 87` | `□` | `□` | `□` | `□` | `□` | `□` | `□` | `—` |
| `P2 + RG`, W-GDSF (`W-G`) | `□ / 3` | `□ / 87` | `□` | `□` | `□` | `□` | `□` | `□` | `□` | `0.0%` |
| **`NodeLite V3`, F11-E** | **`□ / 3`** | **`□ / 87`** | **`□`** | **`□`** | **`□`** | **`□`** | **`□`** | **`□`** | **`□`** | **`□`** |

> *表注*：`Wall` 从首个窗口登记前至最后一次前台清理完成；`TTFE` 为从任务流开始至首个任务开始执行单测（含该任务首次等待与挂载，等待与挂载在附表分列；所有外部基线统一此事件边界）。`Ledger Peak / B` = `max_t(ready + reserved) / B`（硬约束 `<= 1.00`）；`Store+Staging Peak / B` = `max_t(layers + layers_extra + staging) / B`（观测峰值，不含 `rollouts/pm_cache/sqlite`）。仅对双方均 `87/87` 有效完成且未超对象账本硬上限的同种子配对计算 `×` 与 `Δ`，主结果要求 `3/3` 有效配对（任一单后端失败/超限如实标出且不影响其他有效配对）。

#### Table 2A-sub（Kill-Test #2 必报子表）：去掉 `audiobookshelf` 后的跨仓泛化汇总（留出种子 `2028/2029/2030`，`F=1`）

| Workload Slice | Budget `B` (`GB`) | Tasks | `B7-G` wait (`s`) | `RG-G` wait (`s`) | `W-G` wait (`s`) | **`V3` wait (`s`)** | Wait Saving vs `W-G` (`%`) ↑ | Wall Saving vs `W-G` (`%`) ↑ |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| **All 7 repos**（全量主表） | `B_med` (`□`) | `87` | `□` | `□` | `□` | **`□`** | `□` | `□` |
| **Other 6 repos（全量日志事后切片）** | `Same` | `75` | `□` | `□` | `□` | **`□`** | `□` | `—` |
| **Other 6 repos（独立冷启重跑 · 同字节预算）** *(主分析)* | `B_med` (`□`) | `75` | `□` | `□` | `□` | **`□`** | `□` | **`□`** |
| **Other 6 repos（独立冷启重跑 · `0.85×RG_no_abs` 预算）** *(敏感性)* | `B_med_no_abs` (`□`) | `75` | `□` | `□` | `□` | **`□`** | `□` | **`□`** |

> *表注*：独立 6 仓任务流严格由全量 29 仓流剔除 4 个 `audiobookshelf` 提交后**保持原有相对到达顺序**生成（共 `25 × 3 = 75` 任务），附录另报 6 仓逐仓等待差。

#### Table 2B（Kill-Test #1 必报矩阵）：容量 × 并发 2×3 交叉控制矩阵（`Wmulti-JS+Build`，72 原始位置）

| Budget `B_max` (`GB`) | Concurrency `F` | `B7-G` Wall (`s`) `[OK/3]` | `RG-G` Wall (`s`) `[OK/3]` | `W-G` Wall (`s`) `[OK/3]` | **`V3` Wall (`s`) `[OK/3]`** | `V3` vs `RG-G` (`%`) | `V3` vs `W-G` (`%`) | `V3` Lock / Sim (`s`, 分列) |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| `B_tight` (`□`) | `1` | `□` | `□` | `□` | **`□`** | `□` | `□` | `□ / □` |
| `B_tight` (`□`) | `4` | `□` *(全部实测)* | `□` | `□` | **`□`** | `□` | `□` | `□ / □` |
| `B_conc` (`□`) | `1` | `□` | `□` | `□` | **`□`** | `□` | `□` | `□ / □` |
| `B_conc` (`□`) | `4` | `□` | `□` | `□` | **`□`** | `□` | `□` | `□ / □` |
| `B_med` (`□`) | `1` | `□` | `□` | `□` | **`□`** | `□` | `□` | `□ / □` |
| `B_med` (`□`) | `4` | `□` | `□` | `□` | **`□`** | `□` | `□` | `□ / □` |

> *表注*：每格均须实际运行 3 种子，严禁预填 `N/A`；若某组混合成功与超时/拒绝，不得以普通均值掩盖，附表逐格输出每方法每钟状态（`OK / timeout / infeasible / over-budget / incorrect / error`）、完成数与实测峰值并发。与 Table 2A 配置逐字段一致的 24 个 `F=1` 位置直接共享 `run_id`。

#### Table 2C：跨语言泛化对比（Python & C/C++，留出种子 `2028/2029/2030`，`F = 1`，`B_med`）

| Ecosystem & Frozen Workload | Method | Completed / `N` | Env `B` / `ccache` (`GB`) | Ledger / Store Peak (`GB`) | Wall (`s`) ↓ | `Σ wait` (`s`) ↓ | Ready (`%`) ↑ | `×` vs `B7-G` ↑ |
|---|---|---:|---|---:|---:|---:|---:|---:|
| **Python** (`astropy` 4c + `django` 4c = `24 tasks`) | `Docker`, LRU | `□ / 24` | `□ / —` | `— / □` | `□` | `□` | `□` | `□` |
| **Python** | `Tarball-Py` (`MiniSandbox-style`), LRU | `□ / 24` | `□ / —` | `— / □` | `□` | `□` | `□` | `□` |
| **Python** | `B7 + P2`, GDSF | `□ / 24` | `□ / —` | `□ / □` | `□` | `□` | `□` | `1.00×` |
| **Python** | `P2 + RG`, W-GDSF | `□ / 24` | `□ / —` | `□ / □` | `□` | `□` | `□` | `□` |
| **Python** | **`NodeLite V3`, F11-E** | **`□ / 24`** | `□ / —` | **`□ / □`** | **`□`** | **`□`** | **`□`** | **`□`** |
| **C / C++** (`zstd` 4c + `fmt` 4c = `24 tasks`) | `Docker + ccache`, LRU | `□ / 24` | `□ / 2.0` | `— / □` | `□` | `□` | `□` | `□` |
| **C / C++** | `B7 + P2`, GDSF + `ccache` | `□ / 24` | `□ / 2.0` | `□ / □` | `□` | `□` | `□` | `1.00×` |
| **C / C++** | `P2 + RG`, W-GDSF + `ccache` | `□ / 24` | `□ / 2.0` | `□ / □` | `□` | `□` | `□` | `□` |
| **C / C++** | `P2 + RG (Max-Jaccard)`, F11-E + `ccache` | `□ / 24` | `□ / 2.0` | `□ / □` | `□` | `□` | `□` | `□` |
| **C / C++** | **`NodeLite V3`, F11-E + `ccache`** | **`□ / 24`** | `□ / 2.0` | **`□ / □`** | **`□`** | **`□`** | **`□`** | **`□`** |

> *表注*：C/C++ 新增 **`P2 + RG (Max-Jaccard), F11-E + ccache`**（仅将 `enable_costdb_parent_select=False`，其余与 `NodeLite V3` 完全一致），用于在同一驱逐策略与同等 `ccache` 配额下直接检验 CostDB 是否自主放弃慢增量构建。Python 表中 `Tarball-Py (MiniSandbox-style), LRU` 为本仓库自实现的有界 LRU 压包/解包基线（非官方上游 SWE-MiniSandbox 二进制，避免错误归因）；Python 冻结清单（`astropy` 4c + `django` 4c）因 RG 工作集 `194.2 MB` 仅为 B7 工作集 `1,008.4 MB` 的 1/5.2，满足预注册单档例外条件（`0.85 * rg_ws < max_single_b7`），因此固化单档中预算 `B_med = 1.85 * max_single_b7 = 324,904,755 B`（占 B7 工作集 32.2%）。

### 3.2 零上下文执行手册（Exp. 2：三档预算公式、上游构建路径与选样规则）
0. **Step 2.1：同预算对比三档缓存上限正式推导与冻结规则（按生态分别冻结）**：
   - 在全部指纹修复合入并冻结最终清单后，对每套工作集（`Wmulti-JS+Build`、`Wmulti-Python`、`Wmulti-C/C++`）**分别**从独立空缓存、充足容量、固定顺序跑满一遍 `B7` 与 `RG`，用 `measure_dir_usage().allocated_bytes`（全量以**字节**计）实测三个基准量：`max_single_b7`（单任务最大整仓占用）、`b7_ws`（B7 全工作集总占用）、`rg_ws`（RG 去重后总占用），按如下正式候选公式计算三档预算并写入 `manifest.json`：
     ```python
     B_tight = max(int(1.85 * max_single_b7), int(0.45 * rg_ws))
     B_conc  = max(int(1.35 * B_tight), int(0.64 * rg_ws))
     B_med   = min(int(0.85 * rg_ws), int(0.65 * b7_ws))
     ```
   - **冻结前四项强制校验**：① 严格递增 `B_tight < B_conc < B_med`；② 单任务可容纳性（确认 `B_tight >= max_single_rg_task`，并如实记录是否 `B_tight >= max_single_b7` 及任何不可行配置）；③ 同一 `(workload, tier)` 下全部后端使用**完全相同的字节数 `B_max`**；④ 若在小规模清单上出现公式冲突（如 `B_conc >= B_med`），必须在开发阶段（解锁留出种子前）预先书面确定替代规则并固化至 `manifest.json`。对象账本峰值 `max_t(ready + reserved)` 与实测占盘峰值 `layers + layers_extra + staging` 始终分列。
1. **JS/TS `Wmulti-JS+Build`（精确 29 Commit，先验正负例再从空库重放计量与推导预算）**：
   - **`advplyr/audiobookshelf`（4c，明确标注为自选真实历史提交，非官方 SWE-bench 题）**：保留 Pair-A/B 4 提交，将原 `test -f client/dist/index.html` 升级为实际读取并解析 `client/dist/index.html` 产物内容 + Mocha 单测，并验证删产物负对照失败。
   - **`vuejs/core`（6c）**：使用保留真实 `HEAD` 提交对象的独立检出（**严禁使用 `git archive` + 空 `git init`**，避免 `scripts/build.js` 的 `git rev-parse HEAD` 报错 128！同时确认构建暂存副本保留 `.git` 或注入目标 SHA）；在 `roots[].build_commands` 配置从仓库根运行的 **`["pnpm run build shared"]`**（6 个提交的 `packages/shared/package.json` 均无 `build` 脚本），单测直接 `require('./packages/shared/dist/shared.cjs.js')` 验证导出功能并做删产物负对照。
   - **`sveltejs/svelte`（4c + 自然历史反例 `b0374f88` = 5c）**：在 `roots[].build_commands` 配置真实编译器构建，实际产物路径以各提交 Rollup 配置 **`packages/svelte/compiler/index.js`** 为准（对照 `packages/svelte/package.json` 的 `exports` 映射，非 `packages/svelte/dist`！），单测实际调用编译器编译一段固定 `.svelte` 源码并断言编译结果，同时保留原 validator 单测与删产物负对照。*(对 `b0374f88` 按其实际运行分支如实记录，不强行预设必须触发校验失败回退！)*
   - **`prettier/prettier`（3c，未见 `yarn` 仓库）**：从 `SWE-PolyBench` 历史提交中按提交时间与完整 40 位 SHA 破平局选 3 个提交——其中 2 个必须在修复后解析器下产出**完全一致的 `DEP_ROOT` 节点 ID**（不仅 lockfile 相同），第 3 个明确指定目标父层、通过全部 4 项安全守卫且 `J >= 0.70`，并验证真实安装与 Jest 单测。
   - **`axios/axios`（3c）**、**`iamkun/dayjs`（4c，固定 `test/parse.test.js`，独立连跑 3 次验真）**、**`github-readme-stats`（4c）**。
2. **Python `Wmulti-Python`（精确 8 Commit，已冻结为 `astropy/astropy` 4c + `django/django` 4c）**：
   - 原生扩展仓（4c）：**`astropy/astropy`**（在全量历史提交中选取，实测真 `venv` + Cython/C 扩展编译与加载 + `pytest` 正/负例）。
   - 纯 Python 仓（4c）：**`django/django`**（47.5% 精确重复），已固化至 `wmulti_python_8.json`；因 `0.85 * rg_ws (165.1 MB) < max_single_b7 (175.6 MB)`，按预注册单档例外规则在 `icml_freeze_catalogs_and_budgets.py` 中确定性冻结 `B_med = 1.85 * max_single_b7 = 324,904,755 B`；Tarball 对照组明确标注为 **`Tarball-Py (MiniSandbox-style), LRU`**（`runner="tarball_py"`），不冒称官方上游实现。
3. **C/C++ `Wmulti-C/C++`（精确 8 Commit，严禁提前手动关闭 `fmt`/`zstd` 增量）**：`facebook/zstd`（4c）+ `fmtlib/fmt`（4c；若含第 3 仓 `simdjson` 则单独建 12c 清单并在 Table 2C 同步注明）；**严禁根据试跑速度手工关掉 `fmt` 或 `zstd` 的 `incremental_commands`**，保持与 `P2 + RG (Max-Jaccard), F11-E + ccache` 对照组完全相同的增量候选条件，让 `CostDB` 与 `Max-Jaccard` 公平竞技；每次父层决策必须落盘记录候选父层集合、预估 `fresh_ms` 与 `delta_ms`、实际执行动作（`fresh`/`incremental`）、是否压平与是否校验回退；**凡论文主张某次 CostDB 拒绝慢增量节省了实际墙钟，必须额外从完全相同的缓存状态配对重放 `incremental` 与 `fresh` 两个动作，以实测差值而非预估差值报告**；**严禁将冷编 `32.6s` vs 命中挂载 `11.3ms` (`2,885×`) 作为 NodeLite 相对 B7 的端到端论文加速比**，只比较同预算同任务流总墙钟。全部 5 行（含 Docker）启用 `ccache_max_size="2G"` 并断言 `ccache -s` 非零调用、校验 `measure_dir_usage(CCACHE_DIR)` 峰值。
4. **严格公平控制**：逐 Run 复制只读 `pm_cache_snapshot/` 私有副本；Docker 固定基础镜像 digest 与 BuildKit 配额并在驱逐前后核验回收字节；`Tarball-JS` 解压限流固定为 `max_unpack_concurrency = 8` 写入 `manifest.json`。

---

## 4. Exp. 3（RQ3，P0）：单版本边界、多版本单因子消融与超参敏感性

### 4.1 可直接放入论文的表格模板（全部展开）

#### Table 3A：单版本 `32 GiB` 无容量压力边界消融（W30：8 仓 / 30 任务，`F=1, W=30`，单次观测，已复核 ✅）

| Variant | Layout | `P2` | `Exact` | `Dispatch` | `CostDB` | Wall (`s`) | `Σ wait` (`s`) | Attach (`s`) | Ref. Match |
|---|---|---:|---:|---:|---|---:|---:|---:|---:|
| `B7-OD` | Whole | `0` | `0` | `0` | Cold | `380.774` ✅ | `246.665` ✅ | `0.539` ✅ | `28/30` ✅ |
| `B7 + P2` | Whole | `1` | `0` | `0` | Cold | `222.086` ✅ | `85.001` ✅ | `0.370` ✅ | `28/30` ✅ |
| `F00` | Split | `1` | `0` | `0` | Cold | `227.952` ✅ | `77.870` ✅ | `4.278` ✅ | `28/30` ✅ |
| `F10` | Split | `1` | `1` | `0` | Cold | `226.132` ✅ | `78.158` ✅ | `4.155` ✅ | `28/30` ✅ |
| `F01` | Split | `1` | `0` | `1` | Cold | `227.221` ✅ | `86.276` ✅ | `5.505` ✅ | `28/30` ✅ |
| `F11` | Split | `1` | `1` | `1` | Cold | `224.605` ✅ | `82.231` ✅ | `4.929` ✅ | `28/30` ✅ |
| `F11-warm` | Split | `1` | `1` | `1` | Warm | `225.634` ✅ | `79.493` ✅ | `4.136` ✅ | `28/30` ✅ |

#### Table 3B：多版本有界缓存单因子逐步消融链（`Wmulti-JS+Build`，`B_med`，`F=1`，留出种子 `2028/2029/2030`，全行 `enable_costdb_dispatch=False`）

| ID | Preset / Config | Layout | `P2` | `Exact` | `Incr.` | `Parent` | `Eviction` | Wall (`s`) ↓ | `Σ wait` (`s`) ↓ | Ready (`%`) ↑ | `Δ` Wall vs Prev (`%`) |
|---|---|---|---:|---:|---:|---|---|---:|---:|---:|---:|
| `M0` | `B7-OD` | Whole | `0` | `0` | `0` | `—` | `LRU` | `□` | `□` | `□` | `—` |
| `M1` | `B7+P2+LRU` | Whole | `1` | `0` | `0` | `—` | `LRU` | `□` | `□` | `□` | `□` |
| **`M1a`** | **`F00` (Split only)** | **Split** | `1` | `0` | `0` | `—` | `LRU` | `□` | `□` | `□` | `□` |
| `M2` | `F10` (`+RG-Exact`) | Split | `1` | `1` | `0` | `—` | `LRU` | `□` | `□` | `□` | `□` |
| `M3` | `P2+RG-MaxJ+LRU` *(新增预设)* | Split | `1` | `1` | `1` | `Max-J` | `LRU` | `□` | `□` | `□` | `□` |
| `M4` | `P2+RG+LRU` | Split | `1` | `1` | `1` | `Cost` | `LRU` | `□` | `□` | `□` | `□` |
| `M5` | `P2+RG+GDSF` | Split | `1` | `1` | `1` | `Cost` | `GDSF` | `□` | `□` | `□` | `□` |
| `M6` | `P2+RG+W-GDSF` | Split | `1` | `1` | `1` | `Cost` | `W-GDSF` | `□` | `□` | `□` | `□` |
| **`M7`** | **`NodeLite-V3` (`F11-E`)** | **Split** | **`1`** | **`1`** | **`1`** | **`Cost`** | **`F11-E`** | **`□`** | **`□`** | **`□`** | **`□`** |

> *表注*：`M6→M7` 反映的是同窗口下以整套 `F11-E` 驱逐准则（含反事实关键路径仿真、后台工作量权重 $\beta_{\text{work}}$ 与窗口外损失）替换 `W-GDSF` 的净变化。

#### Table 3B-LOO：以完整 `NodeLite-V3 (M7)` 为起点的单组件去项消融（`B_med`, `F=1`, 3 种子）

| ID | Disabled Component (vs `M7`) | Exact Field Diff vs `NodeLite-V3` | Wall (`s`) ↓ | `Σ wait` (`s`) ↓ | Ready (`%`) ↑ | `Δ` Wall vs `M7` (`%`) |
|---|---|---|---:|---:|---:|---:|
| `M7` *(ref.)* | None (Full `NodeLite-V3`) | `—` | `□` | `□` | `□` | `0.0%` |
| `LOO-P2` | w/o `P2` | `enable_p2=False, bg_workers=0` | `□` | `□` | `□` | `□` |
| `LOO-Incr` | w/o `RG-Incremental` | `enable_rg_incremental=False` | `□` | `□` | `□` | `□` |
| `LOO-Parent` | w/o `CostDB Parent Select` | `enable_costdb_parent_select=False` | `□` | `□` | `□` | `□` |

#### Table 3C：设计选择负面消融与四维超参敏感性（18 独立展示行，`F=1`，留出种子 `2028/2029/2030`）

| Dimension | Varied Field & Exact Value | Budget | Valid Seeds | Wall (`s`) ↓ | `Σ wait` (`s`) ↓ | Ready (`%`) ↑ | Evicted (`GB`) ↓ |
|---|---|---|---:|---:|---:|---:|---:|
| **Jump-Ahead Dispatch** | `enable_costdb_dispatch = False` *(default, 共享 2A)* | `B_tight` | `□ / 3` | `□` | `□` | `□` | `□` |
| **Jump-Ahead Dispatch** | `enable_costdb_dispatch = True` | `B_tight` | `□ / 3` | `□` | `□` | `□` | `□` |
| **Transactional Eviction** | `transactional_evict_precheck = True` *(default, 共享 2A)* | `B_tight` | `□ / 3` | `□` | `□` | `□` | `□` |
| **Transactional Eviction** | `transactional_evict_precheck = False` *(保留硬预算)* | `B_tight` | `□ / 3` | `□` | `□` | `□` | `□` |
| **Work Weight $\beta_{\text{work}}$** | `bg_work_penalty_beta = 0.00` | `B_med` | `□ / 3` | `□` | `□` | `□` | `□` |
| **Work Weight $\beta_{\text{work}}$** | `bg_work_penalty_beta = 0.10` | `B_med` | `□ / 3` | `□` | `□` | `□` | `□` |
| **Work Weight $\beta_{\text{work}}$** | `bg_work_penalty_beta = 0.20` *(default, 共享 2A)* | `B_med` | `□ / 3` | `□` | `□` | `□` | `□` |
| **Work Weight $\beta_{\text{work}}$** | `bg_work_penalty_beta = 0.40` | `B_med` | `□ / 3` | `□` | `□` | `□` | `□` |
| **Overlay Depth $d_{\max}$** | `max_overlay_depth = 1` | `B_med` | `□ / 3` | `□` | `□` | `□` | `□` |
| **Overlay Depth $d_{\max}$** | `max_overlay_depth = 2` *(default, 共享 2A)* | `B_med` | `□ / 3` | `□` | `□` | `□` | `□` |
| **Overlay Depth $d_{\max}$** | `max_overlay_depth = 3` | `B_med` | `□ / 3` | `□` | `□` | `□` | `□` |
| **Compaction Ratio $\gamma$** | `compaction_ratio = 0.40` | `B_med` | `□ / 3` | `□` | `□` | `□` | `□` |
| **Compaction Ratio $\gamma$** | `compaction_ratio = 0.60` *(default, 共享 2A)* | `B_med` | `□ / 3` | `□` | `□` | `□` | `□` |
| **Compaction Ratio $\gamma$** | `compaction_ratio = 0.80` | `B_med` | `□ / 3` | `□` | `□` | `□` | `□` |
| **Visible Window $W$** | `run_task_stream(..., window_size = 4)` | `B_med` | `□ / 3` | `□` | `□` | `□` | `□` |
| **Visible Window $W$** | `run_task_stream(..., window_size = 8)` | `B_med` | `□ / 3` | `□` | `□` | `□` | `□` |
| **Visible Window $W$** | `run_task_stream(..., window_size = 16)` *(default, 共享 2A)* | `B_med` | `□ / 3` | `□` | `□` | `□` | `□` |
| **Visible Window $W$** | `run_task_stream(..., window_size = 32)` | `B_med` | `□ / 3` | `□` | `□` | `□` | `□` |

### 4.2 零上下文执行手册（Exp. 3）与精确 CPU 运行数核算
- **Exp. 2 + Exp. 3 精确独立运行数 = `204` 次**（`2A: (9+7)×3 = 48`、`2A-sub: 2×4×3 = 24`、`2B: 72 − 24 共享 = 48`、`2C: (5+5)×3 = 30`、`3B+3B-LOO: (3+3)×3 = 18`、`3C: 12 非默认×3 = 36`；尚未计入 Exp. 1/4/6）。
- 编写 `/data/nodelite/scripts/icml_exp3_ablations.py` 补跑上述 54 个新增位置，输出 `/data/nodelite/results/icml2027_final/exp3_ablations_sensitivity.json`。

---

## 5. Exp. 4（RQ4，P0）：纯 CPU 高并发、OverlayFS 叠层微基准与 RL 内嵌并发压测

### 5.1 可直接放入论文的表格模板（全部展开）

#### Table 4A：纯 CPU 高并发沙箱批吞吐对比表（25 独立行，明确版本、限流与重复次数）

| Host / Workload | Version / Throttle / Reps | `N` | Method | `OK / N` | Wall (`s`) ↓ | Prep Mean / P95 (`s`) | Prep Max (`s`) | Clean Mean (`s`) | `Env / s` ↑ | `×` vs Ref. ↑ |
|---|---|---:|---|---:|---:|---:|---:|---:|---:|---:|
| `32c JS` (`119.8.164.136`, 4 profs) | `legacy / tar=16 / 1` | 16 | `Docker` *(ref.)* | `16/16` ✅ | `3.732` ✅ | `0.516 / —` ✅ | `0.760` ✅ | `0.200` ✅ | `4.29` ✅ | `1.00×` |
| `32c JS` | `legacy / tar=16 / 1` | 16 | `Tarball-JS` | `16/16` ✅ | `19.476` ✅ | `3.262 / —` ✅ | `4.435` ✅ | `10.804` ✅ | `0.82` ✅ | `0.19×` |
| `32c JS` | `legacy / — / 1` | 16 | `NodeLite` | `16/16` ✅ | `3.148` ✅ | `0.114 / —` ✅ | `0.155` ✅ | `0.032` ✅ | `5.08` ✅ | `1.19×` |
| `32c JS` | `legacy / tar=16 / 1` | 32 | `Docker` *(ref.)* | `32/32` ✅ | `5.618` ✅ | `0.992 / —` ✅ | `2.001` ✅ | `0.254` ✅ | `5.70` ✅ | `1.00×` |
| `32c JS` | `legacy / tar=16 / 1` | 32 | `Tarball-JS` | `32/32` ✅ | `43.875` ✅ | `7.369 / —` ✅ | `12.297` ✅ | `29.169` ✅ | `0.73` ✅ | `0.13×` |
| `32c JS` | `legacy / — / 1` | 32 | `NodeLite` | `32/32` ✅ | `4.648` ✅ | `0.530 / —` ✅ | `0.638` ✅ | `0.075` ✅ | `6.88` ✅ | `1.21×` |
| `32c JS` | `legacy / tar=16 / 1` | 64 | `Docker` *(ref.)* | `64/64` ✅ | `11.371` ✅ | `3.256 / —` ✅ | `8.281` ✅ | `0.397` ✅ | `5.63` ✅ | `1.00×` |
| `32c JS` | `legacy / tar=16 / 1` | 64 | `Tarball-JS` | `64/64` ✅ | `84.579` ✅ | `18.688 / —` ✅ | `34.347` ✅ | `53.026` ✅ | `0.76` ✅ | `0.13×` |
| `32c JS` | `legacy / — / 1` | 64 | `NodeLite` | `64/64` ✅ | `8.114` ✅ | `0.528 / —` ✅ | `1.289` ✅ | `0.110` ✅ | `7.89` ✅ | `1.40×` |
| `32c JS` | `legacy / tar=16 / 1` | 128 | `Docker` *(ref.)* | `128/128` ✅ | `20.276` ✅ | `8.607 / —` ✅ | `16.788` ✅ | `0.415` ✅ | `6.31` ✅ | `1.00×` |
| `32c JS` | `legacy / tar=16 / 1` | 128 | `Tarball-JS` | `128/128` ✅ | `174.714` ✅ | `54.892 / —` ✅ | `107.129` ✅ | `85.791` ✅ | `0.73` ✅ | `0.12×` |
| `32c JS` | `legacy / — / 1` | 128 | `NodeLite` | `128/128` ✅ | `16.464` ✅ | `1.679 / —` ✅ | `4.339` ✅ | `1.855` ✅ | `7.77` ✅ | `1.23×` |
| `64c JS, rootless` (`cluster-4090`, 2 profs) | `legacy / tar=16 / 1` | 16 | `Tarball-JS` *(ref.)* | `16/16` ✅ | `21.855` ✅ | `6.947 / —` ✅ | `7.172` ✅ | `6.313` ✅ | `0.73` ✅ | `1.00×` |
| `64c JS, rootless` | `legacy / — / 1` | 16 | `NodeLite-bwrap` | `16/16` ✅ | `5.086` ✅ | `1.017 / —` ✅ | `1.126` ✅ | `0.032` ✅ | `3.15` ✅ | `4.30×` |
| `64c JS, rootless` | `legacy / tar=16 / 1` | 32 | `Tarball-JS` *(ref.)* | `32/32` ✅ | `58.614` ✅ | `8.128 / —` ✅ | `13.731` ✅ | `29.997` ✅ | `0.55` ✅ | `1.00×` |
| `64c JS, rootless` | `legacy / — / 1` | 32 | `NodeLite-bwrap` | `32/32` ✅ | `11.432` ✅ | `6.214 / —` ✅ | `6.540` ✅ | `0.137` ✅ | `2.80` ✅ | `5.13×` |
| `64c JS, rootless` | `legacy / tar=16 / 1` | 64 | `Tarball-JS` *(ref.)* | `64/64` ✅ | `188.405` ✅ | `41.318 / —` ✅ | `121.600` ✅ | `113.358` ✅ | `0.34` ✅ | `1.00×` |
| `64c JS, rootless` | `legacy / — / 1` | 64 | `NodeLite-bwrap` | `64/64` ✅ | `15.205` ✅ | `8.419 / —` ✅ | `8.721` ✅ | `0.224` ✅ | `4.21` ✅ | `12.39×` |
| `64c JS, rootless` | `legacy / tar=16 / 1` | 128 | `Tarball-JS` *(ref.)* | `128/128` ✅ | `591.523` ✅ | `114.082 / —` ✅ | `298.913` ✅ | `373.199` ✅ | `0.22` ✅ | `1.00×` |
| `64c JS, rootless` | `legacy / — / 1` | 128 | `NodeLite-bwrap` | `128/128` ✅ | `28.144` ✅ | `17.026 / —` ✅ | `18.224` ✅ | `0.414` ✅ | `4.55` ✅ | `21.02×` |
| `64c JS, rootless` | `V3 / tar=16 / 3` | 256 | `Tarball-JS` *(ref.)* | `□ / 256` | `□` | `□ / □` | `□` | `□` | `□` | `□` |
| `64c JS, rootless` | `V3 / — / 3` | 256 | `NodeLite-bwrap` | `□ / 256` | `□` | `□ / □` | `□` | `□` | `□` | `□` |
| `32c Python` (`119.8.164.136`, 2 profs) | `V3 / — / 3` | 64 | `Docker` *(ref.)* | `□ / 64` | `□` | `□ / □` | `□` | `□` | `□` | `1.00×` |
| `32c Python` | `official / — / 3` | 64 | `MiniSandbox (官方)` | `□ / 64` | `□` | `□ / □` | `□` | `□` | `□` | `□` |
| `32c Python` | `V3 / — / 3` | 64 | `NodeLite V3` | `□ / 64` | `□` | `□ / □` | `□` | `□` | `□` | `□` |

> *表注*：历史 20 行与 V3 新测 5 行明确通过 `Version / Throttle / Reps` 列分面，不把历史 16–128 与 V3 256 混连成同版本曲线；`N=256` 沿用与历史 `64c` 一致的 `tar=16` 解压信号量与真实可执行就绪探针，并在 `N=128` 顺跑 1 批 V3 锚点交叉核验版本一致性。

#### Table 4B：OverlayFS 叠层深度与扁平化微基准（20 独立行：`2 仓 × 冷/热页缓存 × 5 形态`，每格 30 次重复报 P50 / P95）

| Repo | Page Cache | Target Form | Actual Depth | `lowerdirs` | Build (`ms`) | Compact (`ms`) | Attach (`ms`, P50/P95) | Walk `stat` (`ms`, P50/P95) | Test `exec` (`ms`, P50/P95) | Delta (`MB`) | Full / Build Ratio |
|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| `vuejs/core` | Cold | `Depth 0` (Flat) | `0` | `1` | `□` | `—` | `□ / □` | `□ / □` | `□ / □` | `□` *(base)* | `1.00×` |
| `vuejs/core` | Cold | `Depth 1` | `1` | `2` | `□` | `—` | `□ / □` | `□ / □` | `□ / □` | `□` | `□` |
| `vuejs/core` | Cold | `Depth 2` *(默认上限)* | `2` | `3` | `□` | `—` | `□ / □` | `□ / □` | `□ / □` | `□` | `□` |
| `vuejs/core` | Cold | `Depth 3` *(取消上限)* | `3` | `4` | `□` | `—` | `□ / □` | `□ / □` | `□ / □` | `□` | `□` |
| `vuejs/core` | Cold | `Auto-Compacted → 0` | `0` | `1` | `□` | `□` | `□ / □` | `□ / □` | `□ / □` | `□` | `□` |
| `vuejs/core` | Warm | `Depth 0` (Flat) | `0` | `1` | `□` | `—` | `□ / □` | `□ / □` | `□ / □` | `□` *(base)* | `1.00×` |
| `vuejs/core` | Warm | `Depth 1` | `1` | `2` | `□` | `—` | `□ / □` | `□ / □` | `□ / □` | `□` | `□` |
| `vuejs/core` | Warm | `Depth 2` *(默认上限)* | `2` | `3` | `□` | `—` | `□ / □` | `□ / □` | `□ / □` | `□` | `□` |
| `vuejs/core` | Warm | `Depth 3` *(取消上限)* | `3` | `4` | `□` | `—` | `□ / □` | `□ / □` | `□ / □` | `□` | `□` |
| `vuejs/core` | Warm | `Auto-Compacted → 0` | `0` | `1` | `□` | `□` | `□ / □` | `□ / □` | `□ / □` | `□` | `□` |
| `axios/axios` | Cold | `Depth 0` (Flat) | `0` | `1` | `□` | `—` | `□ / □` | `□ / □` | `□ / □` | `□` *(base)* | `1.00×` |
| `axios/axios` | Cold | `Depth 1` | `1` | `2` | `□` | `—` | `□ / □` | `□ / □` | `□ / □` | `□` | `□` |
| `axios/axios` | Cold | `Depth 2` *(默认上限)* | `2` | `3` | `□` | `—` | `□ / □` | `□ / □` | `□ / □` | `□` | `□` |
| `axios/axios` | Cold | `Depth 3` *(取消上限)* | `3` | `4` | `□` | `—` | `□ / □` | `□ / □` | `□ / □` | `□` | `□` |
| `axios/axios` | Cold | `Auto-Compacted → 0` | `0` | `1` | `□` | `□` | `□ / □` | `□ / □` | `□ / □` | `□` | `□` |
| `axios/axios` | Warm | `Depth 0` (Flat) | `0` | `1` | `□` | `—` | `□ / □` | `□ / □` | `□ / □` | `□` *(base)* | `1.00×` |
| `axios/axios` | Warm | `Depth 1` | `1` | `2` | `□` | `—` | `□ / □` | `□ / □` | `□ / □` | `□` | `□` |
| `axios/axios` | Warm | `Depth 2` *(默认上限)* | `2` | `3` | `□` | `—` | `□ / □` | `□ / □` | `□ / □` | `□` | `□` |
| `axios/axios` | Warm | `Depth 3` *(取消上限)* | `3` | `4` | `□` | `—` | `□ / □` | `□ / □` | `□ / □` | `□` | `□` |
| `axios/axios` | Warm | `Auto-Compacted → 0` | `0` | `1` | `□` | `□` | `□ / □` | `□ / □` | `□ / □` | `□` | `□` |

> *表注*：每仓冻结至少 4 个不同真实 `DEP_ROOT` 节点链且逐边验证 4 项安全守卫、实际 `depth` 与压平状态（因主清单 `Wmulti-JS+Build` 保持 29 Commit 且仅含 `axios` 3 个提交，故为 Table 4B 微基准单独增列第 4 个不同 `DEP_ROOT` 的 `axios` 真实历史提交写入 `microbench_depth_catalog.json`，构造 `3` 条合法父边以实测 `Depth=3`），尽量针对同一目标最终提交构造不同深度（排除代码体量差异）；冷缓存下 `Walk` 与 `Test` 分别独立执行 `sync && echo 3 > /proc/sys/vm/drop_caches`。

#### Table 4C（必做，对齐 SWE-MiniSandbox Table 4 单变量设计）：真实 RL 管线内嵌高并发压力测试（15 独立行，固定 `bcs = 16`，扫描 `n ∈ {2, 4, 8}` × 5 后端 × 3 种子 × 前 5 steps）

> **强制执行与去混杂设计**：固定模型 `Qwen/Qwen3-4B-Instruct-2507`（`veRL + vLLM + FSDP + LoRA BF16 r=32 α=64, use_kl_loss=True`）、固定每步题数 **`bcs = 16`**（严格对齐 SWE-MiniSandbox Table 4 单节点固定题数设计，彻底消除题数与每题轨迹数的混杂！）、仅变化每题 rollout 数 `n ∈ {2, 4, 8}` → `Env_n ∈ {32, 64, 128}`；固定冻结预算 **`B_max = B_med`**、前台并发上限 `fg_concurrency = Env_n`（按实际服务线程池封顶并记录在 `manifest.json`）、**冷空缓存初态**（每组作业独占全新空 `store_root`、`costdb.sqlite` 与私有 `pm_cache_snapshot` 副本）、统一计时边界（从 Step 1 首个生成请求发起至 Step 5 优化器/检查点步结束，不含一次性模型权重加载），跑 **前 5 steps × 3 种子（`2028/2029/2030`）**（共 45 组 = 225 steps，预估 **`90–120 GPU-h`**）。

| `Env_n` (`bcs × n`) | Backend | Valid Seeds | Peak Conc. | `Env Prepare` (`s`) ↓ | `Rollout Time` (`s`) ↓ | `Reward / Test` (`s`) ↓ | Step Wall (`s`) ↓ | `Env-Blocked` (`%`) ↓ | `NVML GPU Idle` (`%`) ↓ | `×` vs Docker Prep ↑ |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| `32` (`16 × 2`) | `Docker`, LRU | `□ / 3` | `□` | `□` | `□` | `□` | `□` | `□` | `□` | `1.00×` |
| `32` (`16 × 2`) | `Tarball-JS` (`MiniSandbox-style`) | `□ / 3` | `□` | `□` | `□` | `□` | `□` | `□` | `□` | `□` |
| `32` (`16 × 2`) | `B7 + P2`, GDSF | `□ / 3` | `□` | `□` | `□` | `□` | `□` | `□` | `□` | `□` |
| `32` (`16 × 2`) | `P2 + RG`, W-GDSF | `□ / 3` | `□` | `□` | `□` | `□` | `□` | `□` | `□` | `□` |
| `32` (`16 × 2`) | **`NodeLite V3`, F11-E** | **`□ / 3`** | **`□`** | **`□`** | **`□`** | **`□`** | **`□`** | **`□`** | **`□`** | **`□`** |
| `64` (`16 × 4`) | `Docker`, LRU | `□ / 3` | `□` | `□` | `□` | `□` | `□` | `□` | `□` | `1.00×` |
| `64` (`16 × 4`) | `Tarball-JS` (`MiniSandbox-style`) | `□ / 3` | `□` | `□` | `□` | `□` | `□` | `□` | `□` | `□` |
| `64` (`16 × 4`) | `B7 + P2`, GDSF | `□ / 3` | `□` | `□` | `□` | `□` | `□` | `□` | `□` | `□` |
| `64` (`16 × 4`) | `P2 + RG`, W-GDSF | `□ / 3` | `□` | `□` | `□` | `□` | `□` | `□` | `□` | `□` |
| `64` (`16 × 4`) | **`NodeLite V3`, F11-E** | **`□ / 3`** | **`□`** | **`□`** | **`□`** | **`□`** | **`□`** | **`□`** | **`□`** | **`□`** |
| `128` (`16 × 8`) | `Docker`, LRU | `□ / 3` | `□` | `□` | `□` | `□` | `□` | `□` | `□` | `1.00×` |
| `128` (`16 × 8`) | `Tarball-JS` (`MiniSandbox-style`) | `□ / 3` | `□` | `□` | `□` | `□` | `□` | `□` | `□` | `□` |
| `128` (`16 × 8`) | `B7 + P2`, GDSF | `□ / 3` | `□` | `□` | `□` | `□` | `□` | `□` | `□` | `□` |
| `128` (`16 × 8`) | `P2 + RG`, W-GDSF | `□ / 3` | `□` | `□` | `□` | `□` | `□` | `□` | `□` | `□` |
| `128` (`16 × 8`) | **`NodeLite V3`, F11-E** | **`□ / 3`** | **`□`** | **`□`** | **`□`** | **`□`** | **`□`** | **`□`** | **`□`** | **`□`** |

### 5.2 零上下文执行手册（Exp. 4）
- 4A 补测 `cluster-4090` `N=256`（加 `N=128` V3 锚点）与 `119.8.164.136` Python `N=64`（3 批独立重复 + 逐环境 P95）；4B 编写 `icml_exp4_overlay_depth_microbench.py` 跑全 20 格 × 30 次；4C 复用 Exp. 5 `veRL` 管线与 `server.py` 跑完 45 组 5-step 并发压力测试并同步采样每批唯一环境数与排队时长，输出 `/data/nodelite/results/icml2027_final/exp4_*.json`。

---

## 6. Exp. 5（RQ5，P0 核心门票）：3 模型 × 3 种子多 Commit 在线 GRPO RL 训练

### 6.1 可直接放入论文的表格模板

#### Table 5A（放入附录）：单版本预装场景历史边界（全部已复算 ✅）

**面板 5A-1：早期 A100 自写 GRPO + LoRA (`r=32, α=64`) 单版本记录（`results/exp2_grpo_{3b,7b}_{docker,nodelite}.json`）**

| Model | Backend | Steps × Rollouts | Prep/step (`s`) | Rollout/step (`s`) | Train Wall (`s`) | Timeouts | Final `P@1` | Final `P@4` |
|---|---|---|---:|---:|---:|---:|---:|---:|
| `Qwen2.5-Coder-3B` | `Docker` | `12 × 64` | `8.323` ✅ | `338.567` ✅ | `4,528.64` ✅ | `18` ✅ | `1/24` ✅ | `3/24` ✅ |
| `Qwen2.5-Coder-3B` | `NodeLite` | `12 × 64` | `3.817` (`2.18×`) ✅ | `297.067` ✅ | `4,132.37` (`-8.75%`) ✅ | `19` ✅ | `1/24` ✅ | `2/24` ✅ |
| `Qwen2.5-Coder-7B` | `Docker` | `6 × 32` | `5.607` ✅ | `158.473` ✅ | `1,091.67` ✅ | `0` ✅ | `0/24` ✅ | `3/24` ✅ |
| `Qwen2.5-Coder-7B` | `NodeLite` | `6 × 32` | `1.924` (`2.91×`) ✅ | `151.719` ✅ | `1,083.60` (`-0.74%`) ✅ | `0` ✅ | `0/24` ✅ | `5/24` ✅ |

**面板 5A-2：老白 8×L40S 单版本预装 `Qwen3-4B` 历史配对记录（来源：`20261224-白-NodeLite-Highlights-2026-12-23.md`）**

| Model / Cluster | Backend | Steps | Feedback Wait (`s`) | Job Wall (`s`) | Est. Allocated `GPU-h` *(按 8 卡整机独占折算)* | Actual Updates |
|---|---|---:|---:|---:|---:|---:|
| `Qwen3-4B` / 8×L40S | `Docker` | `10` | `477.32` ✅ | `4,317.84` ✅ | `9.5952` *(估算)* ✅ | `6` ✅ |
| `Qwen3-4B` / 8×L40S | `NodeLite (V2)` | `10` | `448.36` (`-6.07%`) ✅ | `4,291.60` (`-0.61%`) ✅ | `9.5369` (`-0.61%`, *估算*) ✅ | `6` ✅ |

> *表注*：5A-2 源自历史项目摘要（该作业独占 8 张 L40S 但生成与训练各占 1 卡，**其实际训练框架与微调方式未从配置文件确认，绝不可将下文新版 `veRL + LoRA` 配方回溯表述为该历史实验事实**）；5A-1 未记录实际分配卡数，故不换算 GPU-h。

#### Table 5B（Kill-Test #3 核心主表，全部必做）：**3 模型跨 2 家族 × 3 种子（`2028/2029/2030`）× 冻结 `80 steps`** 多 Commit 在线 GRPO RL 主对比

> **唯一锁定训练配方与运行边界（三模型、全部后端 100% 一致）**：
> - **训练框架与微调方式**：**`veRL + vLLM + FSDP + LoRA`**，精度 **`BF16`**，**`rank = 32`**，**`alpha = 64`**，**`dropout = 0`**，目标模块 `all-linear`（不做全参数微调）；显式开启 `actor_rollout_ref.actor.use_kl_loss=True`、`kl_loss_coef=0.01`，关闭重复 `algorithm.use_kl_in_reward=False`。
> - **缓存预算、并发、初态与计时边界**：固定使用冻结 JS 中等预算 **`B_max = B_med`**（5 后端同字节上限）、`fg_concurrency = 64`（`bcs=8 × G=8`）、**冷空缓存初态**（每作业独立空 `store_root` + 空 `costdb.sqlite` + 私有 `pm_cache_snapshot` 副本）；计时边界统一为 **Step 1 首个生成请求发起至 Step 80 优化器与检查点落盘完成**（不含一次性模型权重下载）。
> - **三模型 × 3 种子 × 80 steps（共 27 个完整训练作业 + 30 次 60 题独立留出评测）**：
>   1. `Qwen/Qwen3-4B-Instruct-2507`（Qwen 4B）：**5 后端**（`Docker` / `Tarball-JS` / `B7+P2+GDSF` / **`P2+RG+W-GDSF`** / `NodeLite V3`）× 3 种子 = **15 组**；
>   2. `Qwen/Qwen2.5-Coder-7B-Instruct`（Qwen 7B）：**2 后端**（`Docker` / `NodeLite V3`）× 3 种子 = **6 组**；
>   3. `deepseek-ai/DeepSeek-R1-Distill-Llama-8B`（Llama 8B 非 Qwen，MIT 免鉴权）：**2 后端**（`Docker` / `NodeLite V3`）× 3 种子 = **6 组**。

| Model (HF ID / Family) | Backend | Steps / Updates | Train Wall (`s`) ↓ | `Env-Blocked` (`%`) ↓ | `NVML GPU Idle` (`%`) ↓ | Allocated `GPU-h` ↓ | Saved `GPU-h` (`%`) ↑ | `Valid Traj / GPU-h` ↑ | Held-out `P@1` (`%`) | `Δ P@1` vs Docker (`pp`, 95% CI) | Final Reward *(Steps 71–80)* |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---|---:|
| **`Qwen/Qwen3-4B-Instruct-2507`** *(Qwen 4B)* | `Frozen Base` *(eval only)* | `—` | `—` | `—` | `—` | `—` | `—` | `—` | `□` | `—` | `□` |
| **`Qwen/Qwen3-4B-Instruct-2507`** | `Docker`, LRU | `80 / □` | `□` | `□` | `□` | `□` | `0.0%` | `□` | `□` | `ref.` | `□` |
| **`Qwen/Qwen3-4B-Instruct-2507`** | `Tarball-JS` (`MiniSandbox-style`) | `80 / □` | `□` | `□` | `□` | `□` | `□` | `□` | `□` | `□` | `□` |
| **`Qwen/Qwen3-4B-Instruct-2507`** | `B7 + P2`, GDSF | `80 / □` | `□` | `□` | `□` | `□` | `□` | `□` | `□` | `□` | `□` |
| **`Qwen/Qwen3-4B-Instruct-2507`** | `P2 + RG`, W-GDSF *(第 5 组归因)* | `80 / □` | `□` | `□` | `□` | `□` | `□` | `□` | `□` | `□` | `□` |
| **`Qwen/Qwen3-4B-Instruct-2507`** | **`NodeLite V3`, F11-E** | **`80 / □`** | **`□`** | **`□`** | **`□`** | **`□`** | **`□`** | **`□`** | **`□`** | **`□`** | **`□`** |
| **`Qwen/Qwen2.5-Coder-7B-Instruct`** *(Qwen 7B)* | `Frozen Base` *(eval only)* | `—` | `—` | `—` | `—` | `—` | `—` | `—` | `□` | `—` | `□` |
| **`Qwen/Qwen2.5-Coder-7B-Instruct`** | `Docker`, LRU | `80 / □` | `□` | `□` | `□` | `□` | `0.0%` | `□` | `□` | `ref.` | `□` |
| **`Qwen/Qwen2.5-Coder-7B-Instruct`** | **`NodeLite V3`, F11-E** | **`80 / □`** | **`□`** | **`□`** | **`□`** | **`□`** | **`□`** | **`□`** | **`□`** | **`□`** | **`□`** |
| **`deepseek-ai/DeepSeek-R1-Distill-Llama-8B`** *(Llama 8B)* | `Frozen Base` *(eval only)* | `—` | `—` | `—` | `—` | `—` | `—` | `—` | `□` | `—` | `□` |
| **`deepseek-ai/DeepSeek-R1-Distill-Llama-8B`** | `Docker`, LRU | `80 / □` | `□` | `□` | `□` | `□` | `0.0%` | `□` | `□` | `ref.` | `□` |
| **`deepseek-ai/DeepSeek-R1-Distill-Llama-8B`** | **`NodeLite V3`, F11-E** | **`80 / □`** | **`□`** | **`□`** | **`□`** | **`□`** | **`□`** | **`□`** | **`□`** | **`□`** | **`□`** |

#### 全篇必做 GPU 卡时预算明细（LoRA BF16 `r=32, α=64` 估算，须在 2-step 联调后按实测步时更新）

| 必做项 | 规模明细（均 3 种子 `2028/2029/2030`） | 运行组数 | 预估单台 8×L40S 墙钟 | 预估 GPU 卡时 (`GPU-h`) |
|---|---|---:|---:|---:|
| **Exp. 4C（必做 5-step 并发压测）** | `Qwen3-4B` × 固定 `bcs=16` × `n∈{2,4,8}` × 5 后端 × 3 种子 × 5 steps | `45` 组 | `11–15 h` | **`90–120 GPU-h`** |
| **Exp. 5B Model 1（主对照 4B）** | `Qwen/Qwen3-4B-Instruct-2507` × **5 后端** × 3 种子 × 80 steps | `15` 组 | `60–82 h` | **`480–655 GPU-h`** |
| **Exp. 5B Model 2（尺寸扩展 7B）** | `Qwen/Qwen2.5-Coder-7B-Instruct` × 2 后端 × 3 种子 × 80 steps | `6` 组 | `38–52 h` | **`305–415 GPU-h`** |
| **Exp. 5B Model 3（非 Qwen 8B）** | `deepseek-ai/DeepSeek-R1-Distill-Llama-8B` × 2 后端 × 3 种子 × 80 steps | `6` 组 | `41–55 h` | **`325–440 GPU-h`** |
| **独立留出集评测推理** | 3 Base + 27 RL Checkpoint = 30 次 × 60 题 `vLLM` 推理（1,800 生成机会） | `30` 次 | `5–6 h` | **`40–50 GPU-h`** |
| **全篇必做 GPU 合计** | **27 组完整 80-step RL + 45 组 5-step 压测 + 30 次评测推理** | — | **`155–210 h`** *(单台 8×L40S 约 6.46–8.75 天；其中 5B 占 5.99–8.13 天)* | **`1,240–1,680 GPU-h`** |

### 6.2 零上下文执行手册（Exp. 5：统一评分协议与零模糊超参）
1. **统一任务池与防读旧产物评分协议（必须与 Exp. 6 共用）**：
   - 冻结 `tasks.jsonl` + `split.json`：**训练集 120 题**（覆盖全部 29 Commit，真实 Issue 与合成 AST 故障分列标注 `origin`）+ **留出测试集 60 题**（优先额外未见 Commit，同 Commit 异模块题严禁标作未见提交泛化）。每题固定 `task_id`、`base_commit`、`bug_patch`（若原提交已含故障则为 `null`）、`test_patch`、受保护测试 ID、目标与回归测试及评分器版本。
   - **80 steps 抽样映射**：每种子对 120 题做种子化 Epoch 洗牌循环生成 `80 × 8 = 640` 个题位（`5.33` 个 Epoch），冻结在 `batch_schedule_seed_{2028,2029,2030}.json` 中。
   - **补丁后重编与作用域规则（核心防污染）**：所有 5 种后端在 rollout 私有 `upperdir` 中先还原同一 buggy 状态再应用模型 `pred_patch`，完整覆盖**仅注入 `bug_patch`、模型空补丁、模型改无关文件、依赖声明越界及构建源码修改**五类情形：① 若 `pred_patch` 触及依赖声明（`package.json` / lockfile / `.npmrc` / `pnpm-workspace.yaml`），统一判为 `INVALID_SCOPE_PATCH`（`reward=0.0`，单独分桶计数）；② 以 **`bug_patch` + `test_patch` + `pred_patch` 的合并最终有效改动**统一判断是否触及参与构建的输入文件（如 Vue `packages/shared/src/**`、Svelte `packages/svelte/src/**`、`audiobookshelf` `client/**`），命中时**全部 5 种后端均在私有 `upperdir` 内执行完全一致的隔离重编后再跑测试**（耗时计入 `test_exec_ms`）；③ 对受保护测试强制校验执行到的测试 ID 与非空执行数（`executed_tests > 0`），彻底杜绝读到打补丁前旧产物或空跑误判！
   - **GPU 训练前强制预检**：使用同一批固定补丁（`unfixed` 含仅 `bug_patch`、`gold_patch`、`specific_wrong_patch`、`empty_patch`、`irrelevant_file_patch`）在全部 5 个后端 **以及独立干净参考构建**上重放，断言全部 6 侧评分 100% 一致且同时满足 `unfixed` 失败、`gold_patch` 通过、`specific_wrong_patch` 失败（防止五个后端共同读到旧产物而一致误判）。
2. **唯一锁定 `veRL` 配方（写入 `rl_config_frozen.yaml`，每作业归档实际解析后的 `resolved_verl_config.yaml`）**：
   - 框架：`veRL`（固定 Git SHA，核验所锁版本与下述键名一致）+ `vLLM` + `FSDP` + `LoRA`（`BF16`, `r=32`, `alpha=64`, `dropout=0`, `target_modules=all-linear`）；
   - 交互与生成：单轮补丁生成（`max_turns=1`，按模型冻结聊天模板与解码参数，同模型各后端完全一致：`temperature=0.8`、`top_p=0.95`、`max_prompt_tokens=8192`、`max_response_tokens=4096`、`request_timeout_s=180`、`max_retries=0`）；
   - GRPO 更新与 KL 显式生效：`lr=1e-6`、`AdamW`、**`actor_rollout_ref.actor.use_kl_loss=True`**、**`actor_rollout_ref.actor.kl_loss_coef=0.01`**、`actor_rollout_ref.actor.kl_loss_type=low_var_kl`、**`algorithm.use_kl_in_reward=False`**（防止重复扣 KL）；`bcs=8`、`G=8`（`Env_n=64`）、`steps=80`、规则奖励 `r=1.0`（目标测试全过且回归 0 退化）否则 `0.0`；**对全 0 与全 1 两类 `std == 0` 组统一在混合 batch 内置零 advantage 并分别计数 `zero_var_all0_groups` / `zero_var_all1_groups`**，若整批 `0` 个有效组（全为 `std == 0`），**跳过该步 optimizer、LR scheduler 与 KL 更新**（记入 `skipped_zero_var_steps`，不计入 `actual_updates`）；`Final Reward` 固定统计最后 10 步均值（`steps 71–80`）；可见窗口固定推送 `当前步 + 下一步` 共 2 步批次。
3. **口径、效率归因与 60 题配对统计精度**：
   - **恢复精确指标公式**：`Allocated GPU-h` = $\sum_k (\text{allocated\_gpus}_k \times \Delta t_k) / 3600$；`Valid Traj` = 按唯一 `rollout_id` 去重且干净终结为二元 `PASS` 或 `FAIL` 的轨迹数（`INVALID_SCOPE_PATCH`、`PATCH_APPLY_ERR`、`BUILD_ERR`、`TEST_NOT_FOUND`、`TIMEOUT`、`INFRA_EXC` 均单列且不计入 `Valid Traj`）；严格分列 `Env-Blocked (%)`（trainer 主循环关键路径非重叠等待占比）与 `NVML GPU Idle (%)`（1s `pynvml` 采样 `<5%` 占比）。
   - **效率归因与固定补丁重放对照**：除端到端 80-step `GPU-h` 外，逐 step 记录 `valid_groups`、`generated_tokens`、`actual_optimizer_steps`、`timeouts` 与 `infra_exceptions`；并从 `Qwen3-4B` 一个正式种子录制的真实补丁流、任务流与请求到达时序做一组**完全相同补丁与到达时序的 5 后端重放对照**，将纯沙箱加速贡献与随机生成长度/更新步数差异彻底剥离！
   - **60 题留出集配对估计量与精度声明**：预注册主估计量为 60 题逐题配对 3 种子平均差 $\bar{d}_i = \frac{1}{3}\sum_{s=1}^{3}(y_{i,s}^{\text{NL}} - y_{i,s}^{\text{Docker}})$ 及按仓分层配对 bootstrap 95% CI（严禁对 3 种子平均后的分数值套用二元 McNemar；仅按单种子二元结果分列报告精确 McNemar 统计）；同时显式注明统计检验力边界——即便简化为 60 道独立二元题且 0 个不利分歧，单侧 95% 精确二项上界仍为 $1 - 0.05^{1/60} = 4.87\%$（系对单类不利事件率的示意，不同于配对 `Δ P@1` 区间）；因此保留 60 题作为质量无退化检查，事前登记非劣界 $\delta = 2.0\text{ pp}$，若预定估计量 95% CI 下界 $\le -2.0\text{ pp}$，则如实报告“尚不能在 2 pp 边界内证明非劣”。
4. **多 GPU 节点并行防冲突**：若两台 8 卡 GPU 机并行，必须为每个训练作业启动独立 `--job-id`、独立 `--store-root`、独立 `costdb.sqlite`、独立端口与绑定 CPU 核（或两台独立 CPU 执行服），严禁共用同一执行服清库干扰。

---

## 7. Exp. 6（RQ6，P0）：语义等价性、运行时自动回退与可观察安全审计

### 7.1 可直接放入论文的表格模板

#### Table 6A：跨语言与跨模型语义等价性矩阵（8 独立行：历史纠偏 2 + 三语言正负例 3 + Exp. 5 三模型分列 3）

| Audit Set & Scope | Reference | Planned / Gen Opps | Applied & Eval'd (`All N`) | Binary `N` | Ref. / NL Exc. | `FP` ↓ | `FN` ↓ | Agree / Binary `N` | Valid Agree / `All N` | Same Fail Set / `All N` |
|---|---|---:|---:|---:|---|---:|---:|---:|---:|---:|
| **Historical LLM Patches** (`3B + 7B`, legacy) | Official Docker | `65` ✅ | `65` ✅ | `57` ✅ | `8 / 8` ✅ | `0` ✅ | `0` ✅ | **`57/57 (100.0%)`** ✅ | `57/65 (87.69%)` ✅ | `—` |
| **Historical Buggy + Golden** (`SWE-smith`, legacy) | Official Docker | `240` ✅ | `240` ✅ | `208`¹ ✅ | `32 / 32` ✅ | `0` ✅ | `4`² ✅ | `204/208 (98.08%)`¹ ✅ | `204/240 (85.00%)` ✅ | `97.08%` ✅ |
| **`Wmulti-JS+Build` Pos + Neg** (`29 pos + 29 neg`) | Clean Install | `58` | `□` | `□` | `□ / □` | `□` | `□` | `□` | `□` | `□` |
| **`Wmulti-Python` Pos + Neg** (`8 pos + 8 neg`) | Clean `venv` / Docker | `16` | `□` | `□` | `□ / □` | `□` | `□` | `□` | `□` | `□` |
| **`Wmulti-C/C++` Pos + Neg** (`8 pos + 8 neg`) | Clean Compile / Docker | `16` | `□` | `□` | `□ / □` | `□` | `□` | `□` | `□` | `□` |
| **Exp. 5 Patches · `Qwen/Qwen3-4B-Instruct-2507`** *(1 Base + 15 RL)* | Independent Docker | `960` *(16×60)* | `□` | `□` | `□ / □` | `□` | `□` | `□` | `□` | `□` |
| **Exp. 5 Patches · `Qwen/Qwen2.5-Coder-7B-Instruct`** *(1 Base + 6 RL)* | Independent Docker | `420` *(7×60)* | `□` | `□` | `□ / □` | `□` | `□` | `□` | `□` | `□` |
| **Exp. 5 Patches · `DeepSeek-R1-Distill-Llama-8B`** *(1 Base + 6 RL)* | Independent Docker | `420` *(7×60)* | `□` | `□` | `□ / □` | `□` | `□` | `□` | `□` | `□` |

> *表注*：① `208` 系原归档混淆矩阵条目（`TP=111, TN=93, FP=0, FN=4`）；② 历史 4 例 `FN` 为 3 例 Node 小版本差异 + 1 例时间测试。③ Exp. 5 留出集共 `30 次评测 × 60 题 = 1,800` 个生成机会，按三个模型全量分别报告（不做随意截断；逐层报告 `Planned → Applied → Binary N → Exc`，若去重则另存原始 ID 映射表）；正负各半仅用于构造的 `58 / 16 / 16` 对照，模型补丁按自然分布报告。

#### Table 6A-Fallback：运行时增量校验与自动安全回退独立分面（4 独立行，区分回退原因）

| Workload / Scenario | Trigger Category | Incr. Attempts | Guard Pre-Reject | Validator Reject | Space-Tight Fallback | Fallback Succeeded | Final Ref. Agree | Extra Wall (`s`) |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| `Wmulti-JS+Build` (自然多 Commit，不含受控破坏) | Natural runtime | `□` | `□` | `□` | `□` | `□` | `□` | `□` |
| `svelte@b0374f88` (已知历史反例，如实记录实际分支) | Natural counterexample | `□` | `□` | `□` | `□` | `□` | `□` | `□` |
| **受控合成破坏样本**（强制篡改合并视图版本/断链） | Controlled fault injection | `□` | `0` | `□` | `0` | `□` | `□` | `□` |
| `Wmulti-Python` / `Wmulti-C/C++` (自然多 Commit) | Natural runtime | `□` | `□` | `□` | `□` | `□` | `□` | `□` |

> *表注*：单独区分 `Guard Pre-Reject`、`Validator Reject` 与 `Space-Tight Fallback` 三类回退分支，避免混计在同一个 `fresh_fallbacks` 计数器内；零分母比率标 `—`。

#### Table 6B：对抗式缓存失效注入、硬预算契约与 CoW 写隔离可观察断言表（13 行，历史与冻结重测分栏）

| Category | Test Item & Backend | Fixture / Real Repo | Trials | Triggered | Expected Met | Observable Assertion *(+ 无关文件阴性对照)* | Evidence Path |
|---|---|---|---:|---:|---:|---|---|
| **CoW 隔离 (Root)** | `node_modules` 原地篡改 (`overlay_priv`) | Real `dayjs` + `test_01` | `□` | `□` | `□` | A 写入在 A 可见，B 与只读层 SHA-256 100% 不变，0 哨兵泄漏 | `□` |
| **CoW 隔离 (Rootless)** | `bwrap --overlay` 篡改 (`cluster-4090`) | Real `dayjs` + `test_01` | `□` | `□` | `□` | B 未受污染，退出后 `chmod -R u+rwx` 0 残留目录 | `□` |
| **对抗注入 1** | `.npmrc` 篡改 + README 阴性对照 | Real `axios` | `□` | `□` | `□` | 仅改 `.npmrc`→受影响 `DEP_ROOT` 键变并重建一致；改 README 不重建 | `□` |
| **对抗注入 2a (JS 直接)** | `postinstall` 直接引用脚本篡改 + 阴性对照 | Real repo w/ script | `□` | `□` | `□` | 锁与 `package.json` 不变，仅改 `setup.cjs`→`lifecycle_scripts_hash` 变并重建 | `□` |
| **对抗注入 2b (JS 间接)** | `postinstall` 间接加载 `helper.cjs` 篡改 + 阴性对照 | `test_21` + `rev3_inputs(--case js)` | `□` | `□` | `□` | 仅改 `setup.cjs` 间接 `require('./helper.cjs')`→`DEP_ROOT` 键变并实跑输出新值（同输入仍命中，改 README 不重建） | `□` |
| **对抗注入 3** | `pnpm-workspace.yaml` 子包依赖篡改 + 阴性对照 | Real `vuejs/core` + `test_18` | `□` | `□` | `□` | 仅改 `packages/shared/package.json`→`local_deps_hash` 与 `DEP_ROOT` 均变并重建；改 README 不变 | `□` |
| **策略守卫 4** | `npm ci` 语义保护（策略守卫，非指纹变更） | Real `audiobookshelf` + `test_04` | `□` | `□` | `□` | 相似父层驻留且精确键未命中→`supports_incremental=False` 走全量安装 | `□` |
| **对抗注入 5a (Py 主清单)** | Python `pyproject.toml`/`setup.cfg` 篡改 + extras 对照 | Real `Wmulti-Python` 仓 + `test_22` | `□` | `□` | `□` | 仅改已安装依赖或已启用 `[docs]` extras→依赖键变并重建；改未安装 `[docs]` 或无关文档不重建 | `□` |
| **对抗注入 5b (Py 递归)** | Python `requirements.txt` 嵌套 `-r base.txt`/`-c` 篡改 | `test_22` + `rev3_inputs(--case py)` | `□` | `□` | `□` | 仅改 `-r base.txt` 或约束文件→`DEP_ROOT` 键变并实跑导入新包版本（同输入仍命中，环引用不死循环） | `□` |
| **对抗注入 6a (C++ 头文件)** | C/C++ 公共 `.h` 头文件篡改 + 阴性对照 | Real `facebook/zstd` | `□` | `□` | `□` | 仅改被引用 `.h`→构建键变且重编结果与干净一致；改无关文档不重建 | `□` |
| **对抗注入 6b (C++ 模板)** | C/C++ `config.h.in` 模板与 `build/cmake` 源码脚本目录 | `test_23` + `rev3_inputs(--case cpp)` | `□` | `□` | `□` | 仅改 `config.h.in` 或 `build/cmake/CMakeLists.txt`→构建键变并编译输出新值（同输入仍命中，改 README 不重建） | `□` |
| **硬预算与压平契约** | 硬上限防越界 + 压平归属 + CostDB 自主拒慢增量 | `test_06/07/16/17/19/20` + `rev2(7/7)` + `compaction(3/3×2)` | `□` | `□` | `□` | 任意超限必拒发且 `layers/ready/peak <= B_max`；压平与回退归 `delta_build` 不污染全量且 CostDB 自主避慢增量 | `□` |
| **物理存储与无泄漏** | 稀疏/硬链接 + `statvfs` + 三层监控/评估服 + 全量 25 项套件 | `test_01..25` + `rev3_inputs(3/3)` | `□` | `□` | `□` | `25/25 PASS`、`-W error::ResourceWarning` 0 警告、`pins=0`、`mounts=0` | `□` |

### 7.2 零上下文执行手册（Exp. 6）
- 编写 `/data/nodelite/scripts/icml_exp6_correctness_and_adversarial.py`，在冻结清单前先跑完三语言正/负例等价、Table 6A-Fallback 与 Table 6B 全部 **13 项**（每项对抗注入先证明目标仓确实读取被改文件再测阴性对照；并对正式三语言清单中凡含生命周期脚本、嵌套 requirements 或代码生成模板的真实提交额外补做热缓存复用 vs 独立干净构建配对验证），并在 Exp. 5 完成后把全部 1,800 个三模型留出集补丁送入双侧 `Verify-c` vs `Verify-n` 补齐 Table 6A 后三行，输出 `/data/nodelite/results/icml2027_final/exp6_correctness_adversarial.json`。

---

## 8. 通用防坑清单与实事求是的执行排期

### 8.1 高危工程防坑清单
1. **三层数据严禁混用**：`legacy`、`dev (2027)` 与 `frozen (2028/2029/2030)` 分目录落盘、分栏展示；3 个正式种子为任务排列重复而非 3 个独立数据集，附录保留逐种子原值。
2. **禁止使用 `du -sb`**：全部物理空间使用 `storage_meter.measure_dir_usage(path).allocated_bytes`（字段 `.n_files`）+ XFS `statvfs` / 配额校准；账本峰值与 `layers+layers_extra+staging` 实测峰值分列，绝不混入 `rollouts` / `pm_cache` / `costdb.sqlite`。
3. **锁序与硬预算不可违背**：严禁在 `SpaceLedger.lock` 内回调 `P2._lock`；严禁在 `ready + other_res + actual > B_max` 时发布任何节点。
4. **SSH / 进程 / `bwrap` / Git 安全**：长命令带 `ServerAliveInterval=30`；禁止同命令行 `pkill -f` 自杀；`bwrap` 清理前 `chmod -R u+rwx`；测试脚本用 `set -euo pipefail` 接 `test "$LEFTOVER_MOUNTS" -eq 0`；Vue 等依赖 `git rev-parse HEAD` 的构建仓须用保留 commit 对象的检出，禁用 `git archive` + 空 `git init`；浅克隆批量读 blob 前单包预拉；子进程注入 `TZ=UTC`、`LC_ALL=C.UTF-8`、`CI=1`、`NO_COLOR=1`。
5. **GPU 集群隔离与磁盘安全**：`cluster-a100` 严禁向 `/` 或 `/dev/shm` 写大文件；多 GPU 节点并行跑 Exp. 4C/5B 时，每作业必须独占隔离的 CPU 执行服实例（独立 `store_root`、`costdb.sqlite`、端口与 CPU 配额）。

### 8.2 实事求是的端到端执行排期
1. **阶段 1（Day 1–2：Phase 0 同步与两步冻结）**：同步本地已修复通过 `23/23 + 3/3×3 + 7/7×3 + 3/3×2` 的 `nodelite_v3/` 至 `119.8.164.136` 并推至 GitHub，补齐 `telemetry.py` 与 `server.py` 5 后端并发隔离服务 → 跑程序化冻结门禁并打 **`v3-icml-code-frozen`**；在修复后指纹器下构建并验证三套冻结 Catalog（JS 29c + Python 8c + C++ 8c + `axios` 第 4 提交微基准清单；若含 `wmulti_polyglot_catalog.json` 现有 48c 归档须明确去重与清单版本号并单独列明）、按 Step 2.1 重算冻结三档预算与 RL 180 题池，跑完 `seed=2027` 最小试交接闭环与 Exp. 6 基础等价/对抗测试 → 打 **`v3-icml-data-frozen`**。
2. **阶段 2（Day 3–6：纯 CPU 全部 204 + Exp. 1/4A/4B 跑满）**：按 `seed=2028 → 2029 → 2030` 跑完 Exp. 2 + Exp. 3 全部 **204 次**独立运行、Exp. 1 14 行物理存储重扫、Exp. 4A 补项（含 `cluster-4090` `N=256`）与 Exp. 4B 20 行叠层微基准。
3. **阶段 3（Day 7–15：必做 GPU 主战场 Exp. 4C + Exp. 5B，`1,240–1,680 GPU-h`，单台 8×L40S 合计约 `6.46–8.75 天`）**：
   - 先跑 5 后端 + 独立干净参考的固定补丁评分一致性预检 + `veRL + LoRA` **2-step 联调**，按真实步时校准最终工期；
   - 跑完 **Exp. 4 Table 4C**（45 组 × 5 steps，`90–120 GPU-h`，单台 8×L40S 约 `0.47–0.63 天`）；
   - 按 `seed=2028 → 2029 → 2030` 顺序推进 **Exp. 5 Table 5B**（27 组 × 80 steps + 30 次独立 Docker 评测，`1,150–1,560 GPU-h`；**单台 8×L40S 约 `5.99–8.13 天`**，若配两台独立 GPU+CPU 对则缩短至约 `3.0–4.1 天`），补跑 1 组固定补丁/到达时序 5 后端重放对照，并将全部 1,800 个留出集补丁回填 Exp. 6 Table 6A。
4. **阶段 4（收尾审计与归档）**：从全新空目录运行自动化重建脚本核验全部 **19 张具名表（21 表块）** 可由原始 JSON 100% 追溯生成，全局检查 0 明文密钥/密码后 push 至 `https://github.com/node-lite/nodelite-experiments` 并回填 `ICML 2027 Paper/nodelite_icml2027.tex`。
