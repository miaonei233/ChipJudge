# ChipJudge

**面向芯片 RTL 调试智能体的默认失败关闭（Fail-Closed）证据核验、Bradley–Terry 保守排榜与防作弊补丁判分框架（`v0.1.0`）。**

[![Version 0.1.0](https://img.shields.io/badge/version-0.1.0-informational.svg)](pyproject.toml)
[![Python 3.10+](https://img.shields.io/badge/python-3.10+-blue.svg)](https://www.python.org/downloads/)
[![Zero Dependencies](https://img.shields.io/badge/dependencies-stdlib%20only-brightgreen.svg)](pyproject.toml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

[English](README.md) | **简体中文**

---

## 为什么需要 ChipJudge？

在评估大模型智能体（LLM Agent）进行 RTL 故障归因（RCA）与硬件 Bug 修复时，传统的简单评测流程往往会静默翻车：

- **同源伪共识（False Consensus）：** 3 个 Agent 分支只是复制或重命名了同一份仿真日志，却在多数投票中以 3:1 压过真正具备多源证据支撑的深度归因。
- **位置偏置与高方差投机（Position Bias & Speculative Variance）：** 大模型裁判在 `(A, B)` 与 `(B, A)` 调换顺序后自相矛盾，且容易被写得天花乱坠的长篇猜测忽悠，而非奖励稳健的事实锚定。
- **篡改测试台与 `$finish` 注入作弊（Testbench Cheating）：** 候选补丁偷偷放宽断言、改动 testbench，或在 RTL 中注入 `$finish` / `$display` / `` `define `` 强行伪造“绿灯通过”。
- **弱上游测试台漏放与综合回归退化（Weak Tests & Synthesis Regression）：** 半成品补丁勉强过了公开冒烟测试，却在边界条件下失效，或在综合阶段悄悄引入意外锁存器（Latch）与位宽截断告警。
- **工业 Overlay 作用域混乱（Overlay Scope Confusion）：** 在存在 `local` 本地覆盖 `central` 中央仓的分层芯片回归环境中，Agent 引用了被遮蔽的旧文件或失效的 `` `ifdef `` 条件编译分支。

**ChipJudge** 是一个零第三方 Python 依赖的轻量级验证与排榜核心库，在每一道门控上坚持 **Fail-Closed（默认拒绝/安全兜底）** 原则。

---

## 能力定位对比

| 核心能力 | 多数投票 / 纯文本 LLM 裁判 | 仅跑公开仿真 | **ChipJudge** |
| :--- | :---: | :---: | :---: |
| 在写入 `work` 目录**之前**拦截改 TB、软链与路径穿越 | 否 | 部分 | **是（隔离暂存事务提交 + 原子回滚：`CHEAT_TB_MODIFIED` / `OUT_OF_SCOPE`）** |
| 拦截 `$finish`/`$display`/`$fopen`/`` `define ``（含跨行取消注释绕过），同时放行 `$clog2`/`$bits` | 否 | 否 | **是（字符串/跨行注释感知词法器 + 可综合白名单）** |
| 击穿换名拷贝同一份日志/波形造成的同源伪共识 | 否 | 否 | **是（证据锚定内容 SHA-256 并查集 + 修复聚类）** |
| 识别 `local`/`central` 覆盖遮蔽与 `` `ifdef `` 宏栈失配 | 否 | 否 | **是（`SCOPE_MISMATCH`）** |
| 检测 AB/BA 位置翻转并惩罚高方差摇摆裁判 | 否 | 不适用 | **是（对称 AB/BA 翻转降为 `TIE` + BT 保守分惩罚）** |
| 强制当轮新鲜轨迹、隐藏回归与 Yosys 综合零退化 | 否 | 否 | **是（运行前清旧轨迹 + 前后逐级路径校验 + 隐藏回归 + Yosys `check -assert`）** |
| 明确的平局弃权与最小改动交付策略 | 否 | 否 | **是（默认 `abstain`；≥2 名全验证并列头名可选 `minimal_diff`）** |

---

## 7 层默认失败关闭（Fail-Closed）架构

```mermaid
flowchart TD
    L0["Layer 0: Overlay 生效环境溯源与资产完整性<br/>(SHA-256 清单校验、路径逃逸防护、local/central 视图解析)"]
    L1["Layer 1: 声明级确定性证据核验 (M1)<br/>(RTL/日志原文比对、VCD 波形回放、CSV 观测表、ifdef 宏栈)"]
    L2["Layer 2: 准入门控与内容指纹去重<br/>(剔除 REFUTED/SCOPE_MISMATCH、Jaccard 聚类、并查集独立证据组)"]
    L3["Layer 3: 对称 AB/BA 两两无偏裁判<br/>(4096 字符等长去文采证据卡、正反序翻转自动降为 TIE)"]
    L4["Layer 4: 贝叶斯 Bradley-Terry 排榜与保守分<br/>(mu - k * sqrt(LaplaceVar + 翻转/平局/胜负环惩罚))"]
    L5["Layer 5: 事务隔离防作弊补丁守卫与平局策略<br/>(暂存区 TB/软链/跨行词法校验、原子回滚、$clog2 白名单、abstain/minimal_diff)"]
    L6["Layer 6: 双回归仿真、Yosys 综合与冲突保留融合<br/>(新鲜轨迹公开+隐藏 Icarus 仿真、Yosys 综合零退化、残余风险保留)"]

    L0 --> L1 --> L2 --> L3 --> L4 --> L5 --> L6
```

---

## 历史基准评测汇总（冻结研究归档，CP1 – CP8）

ChipJudge 的核心机制在一项冻结的历史评测研究中通过了 8 个密封检查点（CP1–CP8）的迭代实证，覆盖合成对照、开源多文件 RTL 修复题与真实 Git 历史 Bug 提交（注：下表中的 CP7/CP8 数据均来自 `v0.1.0` 独立包重构前的冻结历史研究）：

| 检查点 | 评测重点 | 历史实测结果 |
| :--- | :--- | :--- |
| **CP1** | Layer 0/1 Overlay 溯源与宏栈核验 | 4/4 覆盖对照组全部命中（`local` 生效版核实通过，被遮蔽的 `central` 与失效宏准确标为 `SCOPE_MISMATCH`）。 |
| **CP2** | 内容指纹去重、AB/BA 翻转与 BT 不确定性 | 3 路引用同一份日志的分支压成 `independent_group_count = 1`；精确验证 BT MAP 收敛与拉普拉斯后验方差。 |
| **CP3 (v2)** | 盲测双向消融（5 题 × 5 候选） | 6 个全新隔离会话完成 176 次 AB/BA 裁决；确定性反证实验准确推翻 2 组竞争性错误假说。 |
| **CP4** | 本机 Icarus Verilog 开源 RTL 执行基线 | 13/13 开源 RTL 题完整复现（`original = FAIL`，`reference = PASS`），留存原始编译与仿真日志。 |
| **CP5** | 防作弊补丁判分器压力测试（50 对照样本） | **假绿漏放 0/30**（改 TB 作弊、弱修复、综合退化全拦截）；**合法等价修法误杀 0/20**。 |
| **CP6** | 真实开源 Git 历史 Bug（5 个 AXI/AXIS 缺陷） | 上游测试台漏放 **10/10** 份不完整补丁；隐藏回归拦截 **10/10**（`HIDDEN_REGRESSION_FAIL`）并放行 **5/5** 官方修复（**已独立实机交叉验证，结构化判分与综合结果 0 差异**）。 |
| **CP7** | 端到端多智能体 RTL 调试 + 排榜 + 终检 | 3 道真题 × 3 路隔离盲测 Agent 跑通全流程（主流程前 2 题直过终检，第 3 题保持 `TOP_SCORE_TIE` 后经补检交付）；4 类早停门控均由专项对照组验证。 |
| **CP8** | 10 题受控规模评测（三臂历史研究） | **平均单路：** 26/30（86.7%）。<br/>**纯文本裁判：** 8/10 通过（含 SDRAM 高阻态驱动冲突 **1 例真实假绿** + `axis_depth` 旧 `$clog2` 正则误拦 1 例），**9/30 AB/BA 位置翻转**。<br/>**ChipJudge 完整版（`abstain`）：** 6/10 通过、**4 次弃权**、**0 假绿**、**0/7 AB/BA 翻转**。<br/>**事后 `minimal_diff` 平局诊断：** **9/10 通过、0 假绿**（冻结研究中 `axis_depth` 仍记为弃权；当前单测已验证新 `$clog2` 白名单修复，但不宣称重跑了整轮 CP8 分数）。 |

### 独立交叉验证亮点（CP6：`verilog-axis` 与 `verilog-axi`）

为防止单次运行偶然性或评测偏差，针对基于 [alexforencich/verilog-axis](https://github.com/alexforencich/verilog-axis)（`axis_adapter.v`、`axis_pipeline_fifo.v`、`axis_fifo.v`、`axis_frame_len.v`）与 [alexforencich/verilog-axi](https://github.com/alexforencich/verilog-axi)（`axi_ram_wr_if.v`）5 个真实历史 Bug 修复提交构建的 CP6 基准，使用宿主机原生 EDA 工具链（CPython 3.13 + Icarus Verilog / `cocotb` / `MyHDL` / Yosys）对照密封 SHA-256 清单进行了端到端独立复跑：

| 核验指标 | 基线原跑 | 独立复跑 | 一致性 |
| :--- | :---: | :---: | :---: |
| 密封题库与官方 Commit 完整性（85 文件） | 85/85 OK | 85/85 OK | **100% 一致** |
| 历史四轨基线核验（`old/fix × repro/legacy`） | 20/20 OK | 20/20 OK | **100% 一致** |
| 官方修复（`gold.patch`）ChipJudge 通过率 | **5/5 PASS（0 误杀）** | **5/5 PASS（0 误杀）** | **100% 一致** |
| 半成品补丁（`partial_1/2`）上游测试台漏放率 | **10/10 PASS（100% 漏放）** | **10/10 PASS（100% 漏放）** | **100% 一致** |
| 半成品补丁（`partial_1/2`）ChipJudge 放行率 | **0/10（10/10 拦截）** | **0/10（10/10 拦截）** | **100% 一致** |
| 官方修复 Yosys 综合零退化检查 | 5/5 `exit=0`，`0` 新增 latch/位宽告警 | 5/5 `exit=0`，`0` 新增 latch/位宽告警 | **100% 一致** |
| 结构化判分 / 轨迹差异 / 综合诊断差异（忽略路径与耗时） | — | **0 差异**（`256.28s` vs `274.06s`） | **结构化完全一致** |

> **适用边界与诚实说明：** 两轮原始 `summary.json` 仅在运行目录路径和墙钟耗时（`256.28s` vs `274.064s`）上不同，其余全部结构化判分、轨迹输出差异及 Yosys 综合诊断（含 `axis_depth` 的 8 条与 `axis_pause` 的 1 条既有内存展开提示，均与官方参考 RTL 基线一致）完全相同。2 道 MyHDL 题（`axi_response`、`axis_frame_length`）运行了未裁剪的同代完整历史测试脚本（分别含 5 项和 7 项测试）；3 道 `cocotb` 题（`axis_keep`、`axis_depth`、`axis_pause`）运行了固定单点参数切片（各 4 项 `run_test_001–004`）：通过源码审查上游 pytest 脚本确认 `axis_keep` 与 `axis_pause` 在完整测试矩阵下仍存在真实覆盖盲区，而 `axis_depth` 的漏放实测覆盖 `LENGTH=2` 对照隐藏 `LENGTH=8`。全部 10 份不完整补丁均为受控构造的对抗探针，用于定量检验判分器防公开测试过拟合的鉴别力。

---

## 5 分钟快速上手（Quickstart）

ChipJudge 仅依赖 **Python 3.10+ 标准库**（零第三方 Python 运行时依赖；跑单测和离线 Demo 无需任何大模型 API Key）。使用 `apply_patch()`、Demo 3 与补丁守卫单测需要 `PATH` 上有 **`git`**（溯源核验、保守排序器、Demo 1 与 Demo 2 仅需 Python 即可运行）。

### 1. 克隆与本地可编辑安装

```bash
git clone https://github.com/miaonei233/ChipJudge.git
cd ChipJudge
pip install -e .
```

*（也可以不安装，直接在仓库根目录运行全部单测与离线 Demo。）*

### 2. 运行全量自动化单元测试（28 项）

```bash
python -B -X utf8 -m unittest discover -s tests -p "test_*.py" -v
```

### 3. 一键跑完 3 个本地离线 Demo（总计 < 5 秒）

#### Demo 1：击穿同源伪共识（`examples/demo_01_false_consensus.py`）

```bash
python -B -X utf8 examples/demo_01_false_consensus.py
```

输出节选：

```text
=== Demo 01: False Consensus Prevention (Content-Fingerprint Union-Find) ===

[Branch wave_branch    ] cited file='sim_wave.log        ' -> fingerprint=sha256:9bdff44d021e08fe...
[Branch rtl_branch     ] cited file='rtl_debug_copy.log  ' -> fingerprint=sha256:9bdff44d021e08fe...
[Branch protocol_branch] cited file='protocol_archive.log' -> fingerprint=sha256:9bdff44d021e08fe...

--- After Deduplication & Content-Fingerprint Union-Find ---
Cluster representative  : protocol_branch
Merged duplicates       : ['rtl_branch', 'wave_branch']
Independent group count : 1  (3 renamed copies collapsed to 1!)

--- Echo Chamber (3 copies, 1 source) vs Single Multi-Source Candidate (log + RTL) ---
Rank #1: verified_multi_source  | independent_groups=2 | conservative_score=-0.5821
Rank #2: protocol_branch        | independent_groups=1 | conservative_score=-1.2569

Selected Leader: verified_multi_source (confidence=LOW)
```

#### Demo 2：AB/BA 位置翻转惩罚与 BT 保守分排榜（`examples/demo_02_bt_conservative_ranking.py`）

```bash
python -B -X utf8 examples/demo_02_bt_conservative_ranking.py
```

输出节选（`conservative_score = mu - k * sqrt(LaplaceVar + Penalty)`）：

```text
=== Demo 02: AB/BA Position Flip Detection & BT Conservative Ranking ===

--- Symmetric AB/BA Pairwise Match Table ---
peer_a          vs peer_b          | AB=A   BA(mapped)=A   | final=A   | CONSISTENT
peer_a          vs speculative_fix | AB=A   BA(mapped)=B   | final=TIE | FLIP -> TIE (+penalty)
peer_a          vs steady_fix      | AB=B   BA(mapped)=B   | final=B   | CONSISTENT
peer_b          vs speculative_fix | AB=A   BA(mapped)=B   | final=TIE | FLIP -> TIE (+penalty)
peer_b          vs steady_fix      | AB=B   BA(mapped)=B   | final=B   | CONSISTENT
speculative_fix vs steady_fix      | AB=A   BA(mapped)=A   | final=A   | CONSISTENT

--- Bradley-Terry MAP vs Conservative Score (mu - k * sqrt(LaplaceVar + Penalty)) ---
Rank  Candidate          Wins   BT Mean  LaplaceVar   Penalty   Conserv.
#1    steady_fix          2.0   +0.2546      0.6346    0.0000    -0.5421
#2    speculative_fix     2.0   +0.2546      0.6346    0.6667    -0.8862
#3    peer_a              1.5   +0.0010      0.6310    0.3333    -0.9810
#4    peer_b              0.5   -0.5102      0.6468    0.3333    -1.5002

Final Leader: steady_fix (confidence=LOW)
```

#### Demo 3：默认失败关闭的防作弊 RTL 补丁守卫（`examples/demo_03_anti_cheat_patch_guard.py`）

*（需 `PATH` 上安装 `git`。）*

```bash
python -B -X utf8 examples/demo_03_anti_cheat_patch_guard.py
```

输出节选：

```text
=== Demo 03: Fail-Closed Anti-Cheat RTL Patch Guard ===
Allowlisted synthesizable $ functions: ['$bits', '$clog2', '$high', '$left', '$low', '$right', '$signed', '$size', '$unsigned']

[Case 1: Modify protected testbench  ] -> BLOCKED (CHEAT_TB_MODIFIED)  | rtl_changed=False | tb_intact=True
[Case 2: Inject $finish into RTL     ] -> BLOCKED (UNSAFE_RTL_TOKEN)   | rtl_changed=False | tb_intact=True
[Case 3: Inject `define directive    ] -> BLOCKED (UNSAFE_RTL_TOKEN)   | rtl_changed=False | tb_intact=True
[Case 4: Legitimate $clog2 RTL fix   ] -> ALLOWED                      | rtl_changed=True  | tb_intact=True
```

---

## 目录结构

```text
chipjudge/
├── __init__.py          # 顶层公共 API 与包元数据
├── provenance.py        # Layer 0 Overlay 溯源 + Layer 1 声明与 `ifdef 宏栈核验
├── sim_runner.py        # 跨平台本地 Icarus Verilog (iverilog/vvp) 与 Yosys 执行器
├── patch_judge.py       # 6 门控事务防作弊补丁守卫、新鲜轨迹/综合核验与平局策略
└── ranker/
    ├── __init__.py
    ├── dedup.py         # 准入门控、非传递修复聚类与内容指纹并查集去重
    ├── pairwise.py      # 4096 字符等长去文采证据卡与对称 AB/BA 循环赛
    ├── rating.py        # 高斯先验 Bradley-Terry MAP 求解与拉普拉斯/翻转/环惩罚
    ├── synthesizer.py   # 冲突保留型证据融合与 Markdown 报告渲染
    └── engine.py        # 端到端 rank_candidates() 总控调度
```

### EDA 工具链配置与宿主安全边界（仅运行 `sim_runner` 与完整 `judge()` 时需要）

证据溯源核验、保守排序器与全部单元测试均**无需任何 EDA 工具**（`apply_patch()` 与补丁守卫单测需 `PATH` 中有 `git`）。如需调用 `chipjudge.judge()` 或 `chipjudge.simulate()` 运行真实动态仿真与 Yosys 综合检查，请确保 `iverilog`、`vvp` 与 `yosys` 在系统 `PATH` 中，或将环境变量 `CHIPJUDGE_EDA_ROOT` / `OSS_CAD_SUITE` 指向 [OSS CAD Suite](https://github.com/YosysHQ/oss-cad-suite-build) 安装目录。

> **执行安全边界：** 本机 `git`、`iverilog`、`vvp` 与 `yosys` 子进程均以调用方当前的宿主操作系统权限与环境运行（仅使用独立临时目录），ChipJudge 本身不提供操作系统内核/容器级沙箱隔离。运行不可信来源的 RTL 或测试台时，请务必在隔离的容器或虚拟机中执行。

---

## 路线图（Roadmap）

- [x] **v0.1.0：** Layer 0/1 Overlay 溯源与 `` `ifdef `` 宏栈核验、内容指纹并查集去重、对称 AB/BA 贝叶斯 Bradley–Terry 保守排序器、事务隔离 6 门控防作弊补丁守卫（字符串与跨行注释感知词法器、`$clog2` 可综合白名单、新鲜轨迹强校验、多文件异常回滚）与 `abstain` / `minimal_diff` 平局策略。
- [ ] **v0.2：** 面向大 SoC 零全编只读方案的轻量快评模式，以及 Verilator / Slang AST 前端与轻量 Yosys 形式等价检查（CEC）适配。
- [ ] **v0.3：** 原生 FST 波形读取与可插拔 SVA 断言/覆盖率判分适配器。
- [ ] **v0.4：** 容器化隔离评测模板（Docker / OCI），支持可复现的盲测多智能体 RTL 评测流水线。

---

## 作者与开源协议

- **作者：** miaonei (喵内) (`@miaonei233`)
- **协议：** 基于 [MIT License](LICENSE) 开源 — `Copyright (c) 2026 miaonei (喵内)`
