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
