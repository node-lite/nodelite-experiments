# NodeLite V3 评测数据集清单（方案 B：JS/TS + Python + C/C++）

> **范围说明**：本文件仅列出 NodeLite V3 评测所采用的数据集、仓库、规模与用途边界，覆盖 **JS/TS、Python、C/C++** 三类生态。

---

## 一、评测数据集总表

| 语言生态 | 数据集名称 | 来源 | 评测范围与规模 | 对应评测维度 |
|---|---|---|---|---|
| **JS / TS** | **SWE-smith (JS/TS)** | 公开基准 | 64 个全量 JS/TS 仓库镜像；W30 子集（8 仓、30 / 90 任务） | 存储开销、高并发与无 root `bwrap`、评估保真度（65 真实 LLM Patch + 240 审计任务）、单版本控制消融 |
| **JS / TS** | **Multi-SWE-bench (JS / TS)** | `ByteDance-Seed/Multi-SWE-bench` | 7 个多 Commit 仓库全量审计；21 个已验通真实 Commit 纳入 `Wmulti` | 多 Commit 跨版本复用统计审计、有界物理缓存多版本对比 |
| **JS / TS** | **SWE-PolyBench (JS / TS)** | `AmazonScience/SWE-PolyBench` | 全部多 Commit JS/TS 仓库（合并 Multi-SWE-bench 共 13 仓、558 次 Commit 切换）；另可选补 `prettier` 纳入 `Wmulti` | 大规模真实跨 Commit 依赖与安全守卫统计审计 |
| **JS / TS** | **`advplyr/audiobookshelf` 历史提交对** | GitHub 真实历史（非 SWE-smith 原生多提交） | Pair-A 与 Pair-B 共 4 个真实父子 Commit | 多依赖根（`.` 与 `client`）部分精确复用 + 小体积重构建产物（Nuxt `client/dist`） |
| **Python** | **SWE-bench Verified** | 公开基准（与 MiniSandbox 直接对齐） | 12 仓（500 题）跨 Commit 统计审计；精选 2–3 个真实多 Commit 仓库（各 3–5 个 Commit）纳入 `Wmulti-Polyglot` 与 MiniSandbox 同台对比 | 与 MiniSandbox 在 Python 主场直接对齐；验证 `venv` 依赖根 + C/Cython 编译产物跨版本复用与有界缓存 |
| **Python** | **SWE-PolyBench (Python)** | `AmazonScience/SWE-PolyBench` | 6 仓（199 题：含 `transformers`、`keras`、`langchain`、`yt-dlp` 等） | Python 跨 Commit 依赖闭包复用率统计审计 |
| **C / C++** | **Multi-SWE-bench (C / C++)** | `ByteDance-Seed/Multi-SWE-bench` | 全量 8 仓（3 个 C 仓 + 5 个 C++ 仓）跨 Commit 审计；精选 2–3 个真实多 Commit 仓库（各 3–5 个 Commit）纳入 `Wmulti-Polyglot` | 编译型语言跨 Commit 复用、有界物理缓存对比、与同等磁盘预算 `ccache` 的公平对照 |

---

## 二、各语言具体仓库与提交清单

### 1. JS / TS

#### 1.1 单版本大盘与高并发/保真度（SWE-smith JS/TS）
- **全量 64 仓镜像**：SWE-smith JS/TS 全部 64 个官方镜像（存储占用与 `node_modules` 文件数分布评测）。
- **W30 子集（8 仓、30 / 90 任务）**：
  - `iamkun/dayjs`（npm / Jest）
  - `axios/axios`（npm / Mocha）
  - `websockets/ws`（npm / Mocha）
  - `caolan/async`（npm / Mocha）
  - `redux-saga/redux-saga`（Yarn Classic / Jest）
  - `foliojs/pdfkit`（Yarn Berry 4 / Jest）
  - `emotion-js/emotion`（Yarn Berry 3 / Jest）
  - `advplyr/audiobookshelf`（双依赖根 npm + Nuxt 构建 / Mocha）

#### 1.2 跨 Commit 静态审计集合（13 仓，来源：Multi-SWE-bench + SWE-PolyBench）
- `mui/material-ui`、`sveltejs/svelte`、`serverless/serverless`、`microsoft/vscode`、`prettier/prettier`、`iamkun/dayjs`、`vuejs/core`、`anuraghazra/github-readme-stats`、`tailwindlabs/tailwindcss`、`mrdoob/three.js`、`coder/code-server`、`axios/axios`、`expressjs/express`

#### 1.3 真实多 Commit 实测负载 `Wmulti`（JS/TS 部分，已验通 25 个真实 Commit）
| 仓库 | 来源 | 依赖管理 / 测试 | 纳入 Commit 数 | 覆盖特征 |
|---|---|---|---:|---|
| `advplyr/audiobookshelf` | GitHub 真实历史（Pair-A/B） | `npm ci` + `npm run generate` / Mocha | 4 | 双依赖根部分精确复用 + 13 MB / ~80s 构建产物 |
| `vuejs/core` | Multi-SWE-bench (TS) | `pnpm` + `pnpm run build` / Vitest | 6 | 同仓精确复用 + 高重合 `pnpm` 增量叠层 + TypeScript 打包构建产物 |
| `sveltejs/svelte` | Multi-SWE-bench (JS) | `pnpm` + `pnpm run build` / Vitest | 4 | 精确复用 + 异构锁文件版本切换 + 编译器构建产物 |
| `axios/axios` | Multi-SWE-bench (JS) | `npm` / Mocha | 3 | 超高重合（`J = 0.9994`）受控增量叠层 |
| `iamkun/dayjs` | Multi-SWE-bench (JS) | `npm` / Jest | 4 | 高精确命中率轻中型仓库 |
| `anuraghazra/github-readme-stats` | Multi-SWE-bench (JS) | `npm` / Jest | 4 | 高精确命中率小型仓库 |
| *(可选扩充)* `prettier/prettier` | SWE-PolyBench (JS) | `yarn` / Jest | 3–4 | 补齐多 Commit 下的 `yarn.lock` 实测覆盖 |

---

### 2. Python

#### 2.1 跨 Commit 静态审计集合
- **SWE-bench Verified（12 仓、500 题）**：`django/django`、`scikit-learn/scikit-learn`、`pytest-dev/pytest`、`astropy/astropy`、`matplotlib/matplotlib`、`sympy/sympy`、`sphinx-doc/sphinx`、`pydata/xarray`、`pylint-dev/pylint`、`psf/requests`、`mwaskom/seaborn`、`pallets/flask`。
- **SWE-PolyBench Python（6 仓、199 题）**：`huggingface/transformers`、`keras-team/keras`、`langchain-ai/langchain`、`yt-dlp/yt-dlp`、`tensorflow/models`、`Significant-Gravitas/AutoGPT`。

#### 2.2 真实多 Commit 实测负载（纳入 `Wmulti-Polyglot` 与 MiniSandbox 对齐）
| 仓库 | 来源 | 依赖与构建形态 | 计划 Commit 数 | 选入理由 |
|---|---|---|---:|---|
| `scikit-learn/scikit-learn` 或 `astropy/astropy` | SWE-bench Verified | `venv/conda` + C/Cython 编译扩展（`.so`） | 4 | 兼有重依赖环境与昂贵编译产物，典型 Python `DEP_ROOT + BUILD_ARTIFACT` |
| `pytest-dev/pytest` 或 `django/django` | SWE-bench Verified | 纯 Python `venv` + 单元测试 | 4 | 常规纯 Python 仓库代表，与 MiniSandbox 公开基准直接对齐 |

*(注：若在同机环境验证中 `scikit-learn`/`astropy` 历史 Cython 工具链存在老版本兼容问题，优先筛选 `SWE-bench Verified` 中 2022–2024 年可稳定编译单测的真实 Commit。)*

---

### 3. C / C++

#### 3.1 跨 Commit 静态审计集合（Multi-SWE-bench 全量 8 仓）
- **C（3 仓）**：`facebook/zstd`、`jqlang/jq`、`ponylang/ponyc`
- **C++（5 仓）**：`fmtlib/fmt`、`simdjson/simdjson`、`nlohmann/json`、`catchorg/Catch2`、`yhirose/cpp-httplib`

#### 3.2 真实多 Commit 实测负载（纳入 `Wmulti-Polyglot` 并含同等预算 `ccache` 对照）
| 仓库 | 来源 | 构建系统 | 计划 Commit 数 | 选入理由 |
|---|---|---|---:|---|
| `facebook/zstd` | Multi-SWE-bench (C) | Make / CMake | 4 | 工业级 C 压缩库，编译体量真实、测试稳定，取代玩具级 `zlib` |
| `fmtlib/fmt` 或 `simdjson/simdjson` | Multi-SWE-bench (C++) | CMake + CTest / GTest | 4 | 模板编译耗时显著、`build/` 产物紧凑，贴合多版本编译缓存与有界驱逐 |

---

## 三、明确排除 / 替换的数据集

| 已排除项 | 处理方式 | 原因 |
|---|---|---|
| **`zlib`（早期 3 Commit / 16 文件）** | 弃用，由 `facebook/zstd` + `fmtlib/fmt`（或 `simdjson`）替代 | 整编仅 `3.37s` 体量过小，且原生 `Make + ccache` 可完全覆盖其全部 29 次编译节省 |
| **Rust / Java / Go 实测套件** | 方案 B 暂不纳入实测 | 控制多语言适配器工程复杂度，优先将 JS/TS + Python + C/C++ 三类核心生态做深做扎实 |
| **早期单版本 Qwen3-4B（10 步中断组）** | 不作为主实验数据集 | 11,105 题虽跨 64 仓但每仓仅 1 个固定 Commit 镜像，仅保留作为单版本预装场景背景边界说明 |

---

## 4. 全语言 Stage 0A 审计与真实 Commit 实测验证结果（2026-12-27 已锁定）

所有原始结果与统一目录已归档至 `v3_stage0_stage1_artifacts/results/`（主机 `/data/nodelite/wmulti_polyglot/wmulti_polyglot_catalog.json`）：

### 4.1 三语言 Stage 0A 静态跨提交复用机会审计汇总

| 生态 | 审计来源 | 仓库数 | 审计提交切换数 | 精确主层命中率 | 次级/增量复用机会 |
|---|---|---:|---:|---:|---|
| **JS / TS** | Multi-SWE-bench + SWE-PolyBench | 13 | 558 | **19.53%** (`DEP_ROOT`) | 未命中中 `75.06%` 通过 4 项安全守卫且 `J >= 0.35`（`39.64%` 达 `J >= 0.90`） |
| **Python** | SWE-bench Verified (12 仓) + SWE-PolyBench (4 仓) | 16 | 427 | **29.98%** (`.venv`) | 4 个 C/Cython 原生扩展仓（144 次切换）精确 `.so` `BUILD_ARTIFACT` 命中率 **38.89%** |
| **C / C++** | Multi-SWE-bench (3 C + 4 C++) | 7 | 220 | **20.45%** (构建配置) | 各仓中位未变更源文件比例均值 **74.89%**（`ponyc 87.8%`, `jq 85.0%`, `simdjson 74.2%`, `zstd 65.6%`） |

### 4.2 已端到端实测通过的 12 仓 48 个真实历史 Commit 目录（100% 单测 `eq=True`）

| 生态 | 仓库 | 验证 Commit 数 | 核心实测发现（B7 vs NodeLite V3 RG） | 独立 `BUILD_ARTIFACT` / 重建密度 |
|---|---|---:|---|---|
| **JS/TS** | `advplyr/audiobookshelf` | 4 | Pair-A `96.3s -> 4.3s` (`22.4×`) | Nuxt `13 MB / ~80s` (`6.1 s/MB`) |
| **JS/TS** | `sveltejs/svelte` | 4 (+`b0374f88` 已修) | `b0374f88` 增量修复通过 (`rc=0`, `4.6–7.4s`)；3 仓共享 `359 MB` `DEP_ROOT` | **`1.02–1.12 MB / ~33.5s` (`~32 s/MB`)** |
| **JS/TS** | `vuejs/core` | 6 | 3 仓共享 `276 MB` `DEP_ROOT`；增量 `3.1×` | `0.33 MB / ~2.4s` (`7.3 s/MB`) |
| **JS/TS** | `axios/axios` / `dayjs` / `readme-stats` | 3 + 4 + 4 | `dayjs` 换用 `test/parse.test.js` 后 4/4 `rc=0`、后 3 提交 `0.00s` 命中 | 纯 `DEP_ROOT` 对照 |
| **Python** | `astropy/astropy` (Verified) | 4 | `B7=55.73s -> RG=39.92s` (`1.40×` vs 预热 `ccache`+`uv`)；存储 `669 MB -> 168 MB` (`25.0%`)；`a3f4ae6c -> c0a24c1d` 双层 `0.00s` 命中 | **141 文件 C/Cython `.so`: `27.19 MB / 83s 冷 (13s 预热)`** |
| **Python** | `django/django` (Verified) | 4 | `B7=12.82s -> RG=2.15s` (`5.97×`)；存储 `292 MB -> 17.55 MB` (`6.0%`) | 纯 `.venv` 高命中对照 |
| **Python** | `pytest-dev/pytest` (Verified) | 3 | `B7=7.38s -> RG=4.41s` (`1.67×`)；存储 `48.2 MB -> 9.95 MB` (`20.6%`) | 轻量 `src/` 布局对照 |
| **C** | `facebook/zstd` (Multi-SWE) | 4 | 4/4 `eq=True`；存储 `56.0 MB -> 25.9 MB` (`46.3%`)；缓存命中 `26 ms` | `6.5 MB / 10.5s` (`1.6 s/MB`) |
| **C++** | `fmtlib/fmt` (Multi-SWE) | 4 | 4/4 `eq=True`；**预热 `ccache` 收益 ~0%（仍需 `32.6s/次`）**，RG 命中挂载 **`11.3 ms` (`2,885×`)** | **`40.8 MB / 32.6s` (`0.80 s/MB`)** |
| **C++** | `simdjson/simdjson` (Multi-SWE) | 4 | 4/4 `eq=True`；`5809e51a` 增量叠加 **`9.94s < B7+ccache 10.87s`**；存储 `274 MB -> 219 MB` (`79.8%`) | `35.7–61.0 MB / 10–13s` |

