# ChipJudge

**ChipJudge v2 是一个可插拔的芯片 RTL 确定性校验与候选排序 CLI 工具（Verification & Evidence Judge）。**

它可以作为 HWE-Bench、CirFix 或芯片团队内部回归集之上的确定性阅卷与因果证据链审计层。评测方沿用已有题库，通过可移植的 `task.json` 接入 RTL、波形和回归用例。

[Version 0.4.1](pyproject.toml) · Python 3.10+ · [MIT License](LICENSE)

[English](README.md) | **简体中文**

---

## v0.4.1

[创建并运行本地任务](#创建并运行本地任务) · [用 VCD 或 FST 接入芯片仓库](#使用-vcd-或-fst-的只读工作区) · [绑定 Verdi FSDB 读取器](#synopsys-verdi-fsdb)

### 创建并运行本地任务

用 `chipjudge doctor` 检查工具与功能可用性。用 `--json` 获取结构化结果。若要求安装 pyslang 且能找到至少一套仿真工具链，使用 `--strict`。探测检查可执行文件与配置。

```sh
python -m pip install -e ".[ast]"
chipjudge doctor --json
chipjudge init-task counter-task
cd counter-task
chipjudge verify-rca --task task.json --answer answer.json
chipjudge audit --task task.json --answer answer.json --patch fix.patch --guard-only
chipjudge audit-tb --task task.json --dry-run-mutants
```

原生 FST 回放可安装 `fst` extra。任务模板附带强、弱测试台。安装 Icarus 后，可在任务目录运行 `chipjudge audit-tb --task task.json --simulator icarus --keep-logs counter-logs`，日志目录需为新目录。摘要包含脱敏的错误片段，工具或环境故障返回退出码 `4`。

### 五分钟快速上手（离线演示）

准备 Python 3.10+ 和 `PATH` 上的 Git，安装带 AST 前端的 ChipJudge，即可在仓库根目录一键跑通离线演示（无需联网、大模型或仿真器）：

```bash
python -m pip install -e ".[ast]"
python -B -X utf8 examples/demo_05_v2_cli_audit.py --output-dir demo-reports
```

脚本会在临时目录构造极简同步电路、合成故障/参考 VCD 波形和合法补丁，依次对三份答卷裁决并排位：正确答卷得 `L3_CAUSALLY_PROVEN`（退出码 `0`）、晚拍采样答卷触发 `SYMPTOM_AS_CAUSE` 得 `L0_REJECTED`（退出码 `2`）、仅观察答卷得 `L1_OBSERVATION_ONLY`（退出码 `3`），`rank` 选出 `correct`（退出码 `0`）。随后直接打开 `demo-reports/ranking.html` 或 `audit_*.html`（同步生成 Markdown 版本）即可查看报告。

### RTL 编译文件列表

`verify-rca`、`judge-patch`、`audit` 和 `audit-tb` 均支持 `-f`，可重复传入。任务配置也可用 `"filelist"` 指定一个路径或路径数组，路径相对于 `task.json`。

```text
# filelist.f
+incdir+rtl/include+vendor/include
+define+SYNTHESIS
-f vendor/cores.f
"rtl/counter.sv"
```

```bash
chipjudge verify-rca -f filelist.f --answer answer.json --waveform traces/fault.fst --ref-waveform traces/reference.fst
chipjudge audit --task task.json -f filelist.f --answer answer.json --patch fix.patch --guard-only
```

每份列表中的路径以该列表所在目录为基准。ChipJudge 按首次出现顺序合并 RTL、包含目录和宏定义，支持 `-I`、`-D`、注释及带引号的含空格路径。只忽略 `-sv` 和 `--sv`。遇到未知选项、路径缺失或循环引用时退出码为 3。

### 测试台变异充分性审计

对公开 RTL 文件运行仅使用 AST 的变异预览。

```shell
python -m chipjudge audit-tb --rtl dut.sv --max-mutants 12 --dry-run-mutants --out-json mutants.json
```

`--rtl-dir` 可查找 RTL 文件，`--task` 可读取任务配置。实际仿真时，通过 `--testbench tb.sv` 或任务的 `spec.testbench` 提供可信测试台，再选择 `--simulator icarus` 或 `--simulator verilator`，按需设置 `--top`。仿真运行失败视为击杀。编译错误从分母剔除，超时计入分母且不计为击杀。原始 RTL 基线必须通过。用 `--min-kill-rate` 设置阈值，用 `--report-md` 和 `--report-html` 导出离线报告。

RTL 使用头文件或编译宏时，可运行 `chipjudge audit-tb -f filelist.f --dry-run-mutants`。Python 变异接口接收 `include_dirs` 和 `defines` 关键字参数。MCP 工作区的变异预览接收同名数组，包含目录以工作区为基准。变异位置限定在目标源文件内，避开头文件和宏展开。

测试台需要读取固件或其他仿真数据时，可重复传入 `--data-file` 和 `--data-dir`。路径必须位于当前目录下。基线与各变异运行均在相同的相对路径下获得同一份数据快照。仅供仿真使用的宏可通过 `--tb-define` 传入。

```bash
chipjudge audit-tb -f filelist.f --testbench tb.sv --data-dir firmware --tb-define TB_MODE_SMOKE
```

[演示 06](examples/demo_06_tb_mutation_audit.py) 对比纯 Python 真值表测试与恒通过测试，生成四份报告，无需仿真器。

```shell
python -B -X utf8 examples/demo_06_tb_mutation_audit.py --output-dir demo-reports
```

### 结构与波形后端

自定义结构后端可实现 `StructuralBackend.build_graph()`。`build_signal_graph()` 默认使用 `SlangStructuralBackend`。`FsdbSliceWaveformBackend` 使用你配置的本地读取器和 FSDB 切片索引。索引中的路径相对于索引文件。切片允许有空档或共享端点，共享端点归后一个切片。

```json
[
  {"path": "slice_001.fsdb", "t_start_ns": 0, "t_end_ns": 1000},
  {"path": "slice_002.fsdb", "t_start_ns": 1000, "t_end_ns": 2500}
]
```

在 `verify-rca` 或 `audit` 中传入 `--fsdb-index slices.json --fsdb-reader fsdb-json-reader`，即可接入符合协议的读取器，例如封装 Verdi `fsdbreport` 的脚本。参考波形用 `--ref-fsdb-index`，读取器参数可重复传入 `--fsdb-reader-arg`。读取器从 stdin 接收含 `operation` 和 `path` 的 JSON 对象。`signals` 输出完整信号名数组。`value_at` 读取 `signal` 和 `time_ns`，输出四态位串或 `null`。`transitions` 读取 `signal`、`start_ns` 和 `end_ns`，输出窗口内有序的 `[time_ns, value]` 对。窗口起点有值时一并返回。请求时间使用十进制纳秒字符串。读取器失败或超时时退出码为 `4`。可用 [Verdi 读取器模板](examples/fsdb_verdi_reader_template.py)接入本地 `fsdbreport`。用多个 `--signal` 填写信号目录，通过 `--fsdb-reader python --fsdb-reader-arg examples/fsdb_verdi_reader_template.py` 及相应读取器参数启动。请核对本机 Verdi 版本的时间单位及窗口起点采样。运行 `python examples/fsdb_verdi_reader_template.py --self-test` 可离线校验 CSV 解析。详见[适配器实现](chipjudge/fsdb_adapter.py)。

### MCP stdio 服务

安装 AST extra 后，在 MCP 客户端注册本地 `chipjudge-mcp` 命令。

```json
{
  "mcpServers": {
    "chipjudge": {"command": "chipjudge-mcp", "args": []}
  }
}
```

服务提供 RCA 核验、静态补丁守卫、公开联合审计、排序和变异预览。将 RTL 文本放入 `rtl_sources`，键为相对文件名，并按工具需要提供 `causal_chain`、统一格式 `patch` 或可选 `waveform_vcd` 文本。变异预览接收 `source_text`，排序接收 `candidates` 数组。内联模式使用随请求提交的数据，支持自包含的 Verilog 宏与指令。外部源文件指令（例如 `` `include ``）会被拒绝。静态补丁守卫在临时目录中调用 Git。详见[MCP 工具参数](chipjudge/mcp_server.py)。

#### 使用 VCD 或 FST 的只读工作区

原生 FST 回放需要安装 `chipjudge[ast,fst]`，VCD 回放安装 `chipjudge[ast]` 即可。以下配置假定 MCP 客户端从芯片仓库 `chip_repo` 的上级目录启动。若目录布局不同，将 `--workspace` 改为芯片仓库的位置。对应的终端命令是 `chipjudge-mcp --workspace chip_repo`。

```json
{
  "mcpServers": {
    "chipjudge": {
      "command": "chipjudge-mcp",
      "args": ["--workspace", "chip_repo"]
    }
  }
}
```

将[编译文件列表](#rtl-编译文件列表)放在 `chip_repo/filelist.f`。调用 `chipjudge_verify_rca` 时，按实际任务调整路径、信号、源文件锚点和时间戳。使用 VCD 时，同样填写以下字段，将路径换成对应的 `.vcd` 文件。

```json
{
  "filelist": "filelist.f",
  "waveform_paths": ["traces/fault.fst"],
  "ref_waveform_paths": ["traces/reference.fst"],
  "causal_chain": {
    "faulty_driver": {"source": "rtl/counter.sv", "module": "counter", "line_start": 3, "line_end": 3, "driven_signal": "cnt"},
    "hops": [
      {"from_signal": "rst_n", "from_time_ns": 25, "from_value": 1,
       "to_signal": "cnt", "to_time_ns": 30, "to_value": 5, "edge_kind": "sequential"}
    ],
    "violation": {"signal": "cnt", "time_ns": 30, "actual": 5, "expected": 2}
  }
}
```

也可以传入 `rtl_files`、`include_dirs` 和 `defines` 数组。调用 `chipjudge_audit_public` 时，添加 `"patch_path": "fix.patch"` 或内联 `patch`，并可用 `"allowed_rtl": ["rtl/counter.sv"]` 限定补丁范围。`chipjudge_judge_patch_guard` 接收相同的补丁参数。变异预览可传入 `"source_path": "rtl/counter.sv"`。

工具参数中的路径相对于工作区。路径检查覆盖嵌套文件列表、FSDB 切片、Verilog 字面量包含文件和符号链接目标。双引号包含语句从源文件目录和配置的包含目录查找，尖括号包含语句从配置的包含目录查找。ChipJudge 将 RTL、头文件和补丁暂存在工作区之外的临时目录。系统临时目录需位于工作区外。补丁目标必须是本次选中的 RTL 源文件，且不能同时作为本次审计的包含文件。

#### Synopsys Verdi FSDB

安装 AST 扩展，并将 Verdi 的 `fsdbreport` 加入 PATH。以下配置假定客户端从 `ChipJudge` 和 `chip_repo` 两个检出目录的共同上级启动。用固定参数指定 [Verdi 读取器模板](examples/fsdb_verdi_reader_template.py)；每个信号各传一次 `--fsdb-reader-arg=--signal`，下一项填写信号名。传入以短横线开头的参数时保留等号。

```json
{
  "mcpServers": {
    "chipjudge": {
      "command": "chipjudge-mcp",
      "args": [
        "--workspace", "chip_repo",
        "--fsdb-reader", "python",
        "--fsdb-reader-arg=ChipJudge/examples/fsdb_verdi_reader_template.py",
        "--fsdb-reader-arg=--signal",
        "--fsdb-reader-arg=tb_counter.u_dut.cnt",
        "--fsdb-timeout", "10.0"
      ]
    }
  }
}
```

用 `"fsdb_index": "traces/fault.json"` 替换 `waveform_paths`。有参考波形时，用 `"ref_fsdb_index": "traces/reference.json"` 替换 `ref_waveform_paths`。索引中的切片路径相对于索引文件，且须位于工作区内。

```json
[
  {"path": "fault-000.fsdb", "t_start_ns": 0, "t_end_ns": 20},
  {"path": "fault-001.fsdb", "t_start_ns": 20, "t_end_ns": 40}
]
```

读取器程序、固定参数和超时由服务启动者配置。请绑定受信任的只读读取器。单测使用离线 `fsdbreport` 桩验证该模板。

### 工业 RTL 补丁分析

补丁与 RCA 对齐会检查赋值所在的 `if` / `case` 条件、分支变化，以及赋值或信号位宽依赖的模块级常量。纯注释或空白变更不会计入修改信号。

整文件补丁守卫支持经 AST 校验的综合属性、字符串参数初值、SVA 序列周期和安全展开的寄存器宏，也支持成对的条件编译指令，并继续保护未激活分支中的断言。普通 RTL 赋值中的字符串、过程仿真延时和仿真系统任务仍会被拒绝。

## v2 命令行用法

以下命令面向**自备的** `task.json`、`answer.json` 与 `fix.patch`（运行 `rank` 前，通过第二次 `audit --out-json` 生成 `candidate-b.json`）：

```bash
python -m chipjudge verify-rca --task task.json --answer answer.json
python -m chipjudge judge-patch --task task.json --patch fix.patch --guard-only
python -m chipjudge audit --task task.json --answer answer.json --patch fix.patch --out-json candidate-a.json --report-md audit.md --report-html audit.html
python -m chipjudge rank --inputs candidate-a.json candidate-b.json --report-md ranking.md --report-html ranking.html
```

| 子命令 | 校验范围与说明 |
| :--- | :--- |
| `verify-rca` | 使用 `pyslang` AST 校验 RTL 驱动锥因果路径，并用 `.vcd` 或 `.fst` 波形逐跳回放；提供参考波形时可反证首次物理分歧之后的倒果为因声明（`SYMPTOM_AS_CAUSE`）。 |
| `judge-patch` | 检查补丁修改范围、RTL 语法与断言完整性。`--guard-only` 仅跑静态守卫（安装 `pyslang` 时为 AST+文本双重检查，未安装时回退到文本检查）。跑完整仿真回归需在 `task.json` 中配置 `case_dir`、`spec` 与 `hidden_dir`（或命令行传入 `--case`/`--spec`/`--hidden`）并指定 `--simulator verilator` 或 `icarus`；`--work-out` 必须传入尚未存在的新目录路径（拒绝覆盖已有目录）。 |
| `audit` | 联合裁决根因与补丁，输出 `L0_REJECTED` / `L1_OBSERVATION_ONLY` / `L2_CHAIN_VERIFIED` / `L3_CAUSALLY_PROVEN`。晋级 `L3_CAUSALLY_PROVEN` 需同时通过 AST 结构+补丁对齐以及至少一项动态实证（波形回放或真实仿真回归；既无波形又只跑 `--guard-only` 最高止步 `L2_CHAIN_VERIFIED`）。查看报告时请一并核对波形回放与补丁回归字段。 |
| `rank` | 在 Layer 2 硬淘汰 `L0_REJECTED` 候选，对剩余答卷去重并按 `L3 > L2 > L1` 保守排位。将每份候选的 `audit --out-json` 文件传给 `--inputs`。 |

前三条命令均支持 `--task task.json`（相对路径以 `task.json` 所在目录为基准）。原生压缩 `.fst` 回放需按目标平台单独安装 `pylibfst`。

| 退出码 | 含义 |
| :---: | :--- |
| `0` | 通过，或 `rank` 选出领先候选。 |
| `2` | 拒判或反证成立、`rank` 未选出领先候选，或命令行参数语法错误（`argparse` 默认返回 `2`）。 |
| `3` | 输入/契约无效、`--work-out` 目标目录已存在，或证据不足（`L1_OBSERVATION_ONLY`）。 |
| `4` | 缺少可选后端（`pyslang` / `pylibfst`）、外部仿真工具异常或超时。 |

## v2 已验证结果

- **72/72 单元测试通过**（仓内自包含 AST、VCD/FST 波形、CLI、报告器与文件头合规检查）。
- **4 个此前未见的开源仓库通过零样本迁移验收**：`picorv32`、`wbuart32`、`ibex` 通用修复后复测 24/24，冻结留出仓库 `verilog-axi` 通过 8/8；**72 份真实上游补丁 0 误杀**。
- **4 道真实硅片 RTL 缺陷 × 3 类独立 AI 选手，共 12 份实测答卷**（OpenTitan、CVA6、Caliptra HMAC、Caliptra Mbox）：仅跑公开仿真时 **12/12 全绿、零区分度**；ChipJudge v2 清晰拉开三档（其中强模型有一份在首轮收到脱敏 `SYMPTOM_AS_CAUSE` 反馈后修正）：

| AI 选手策略 | 公开仿真通过 | `L3_CAUSALLY_PROVEN` |
| :--- | :---: | :---: |
| 强模型 + 波形 | 4/4 | **4/4** |
| 快模型 + 波形 | 4/4 | **2/4** |
| 快模型 + 仅日志、无波形 | 4/4 | **0/4** |

---

## 单结果判分与复跑

`chipjudge.judge_single()` 接受一个补丁、一份结构化根因报告（RCA），或两者一起提交。结果分别列出工具是否跑完、补丁行为是否通过已执行检查、根因是否有证据，以及补丁与归因的关系。只核查报告时无需 EDA 工具。

评测方可以在 `spec["parameter_width_checks"]` 中定义可信的参数配置与信号最小位宽。指定 `precheck_only=True` 后，入口应用补丁，并用 Yosys 展开 RTL 检查这些属性。`PASS_CHECKED_PROPERTY` 表示指定属性成立。已知位宽偏小返回 `PARAMETER_WIDTH_REFUTED`，目标信号缺失判为证据不足。完整判分可以据明确反例提前拒绝，其他候选继续完成回归检查。

```json
{
  "parameter_width_checks": [
    {"parameters": {"LENGTH": 8}, "min_bits": {"genblk1.out_fifo_wr_ptr_reg": 7}}
  ]
}
```

### 安装和单测

在仓库根目录执行。建议使用干净的 Python 虚拟环境。需要 Python 3.10+ 和 Git。

```text
python -m pip install .
python -B -X utf8 -m unittest discover -s tests -p "test_*.py"
```

### 跑真实仿真演示

默认使用 PATH 上的 Icarus Verilog（`iverilog`、`vvp`）和 Yosys。

```text
python -B -X utf8 examples/demo_04_single_result.py
```

也可以使用 **Verilator + YoWASP Yosys**，这条路线不用 `vvp`。先确认 PATH 上有 Verilator、GNU Make 和可用的 C++ 编译工具。在 Windows 上，使用能运行这些工具的环境，例如已配置的 MSYS2 UCRT64。

```text
python -m pip install "yowasp-yosys==0.71.0.0.post1285"
python -B -X utf8 examples/demo_04_single_result.py --simulator verilator --yosys-command yowasp-yosys
```

如果使用解包的 OSS CAD Suite，通过 `--tool-root` 指定目录。也可以给 `--yosys-command` 传入可执行文件的绝对路径及参数，并将这组选项放在命令末尾。已验证的组合为 Python 3.12、Verilator 5.055 开发版、GCC 14.2 和 YoWASP Yosys 0.71。

在 Windows 上，如果 `yowasp-yosys.exe` 启动失败，可以用 MSYS2 UCRT64 的 Python 运行已安装的 YoWASP。先用带 pip 的 Python 将 YoWASP 安装到单独目录，再调整以下路径。示例使用 PowerShell。

```powershell
$suite = (Resolve-Path 'oss-cad-suite').Path
$msys = (Resolve-Path 'msys64').Path
$edaPython = Join-Path $env:TEMP 'chipjudge-eda-python'
python -m pip install --target $edaPython "yowasp-yosys==0.71.0.0.post1285"
$env:PATH = "$msys\usr\bin;$msys\ucrt64\bin;$env:PATH"
$env:PYTHONPATH = $edaPython
$ucrtPython = "$msys\ucrt64\bin\python.exe"
& $ucrtPython -B -X utf8 examples/demo_04_single_result.py --simulator verilator --tool-root $suite --yosys-command $ucrtPython -B -c 'import yowasp_yosys; yowasp_yosys._run_yosys_argv()'
```

演示会先复现背压故障，再用同一个补丁检查两份预先准备的报告。命令应退出成功，并打印两行 JSON。

| 场景 | 补丁结果 | RCA 结果 |
| --- | --- | --- |
| `supported` | `PASS_EXECUTED_CHECKS` | `SUPPORTED` |
| `insufficient` | `PASS_EXECUTED_CHECKS` | `INSUFFICIENT_EVIDENCE` |

第二行里真实日志的 `reference_status` 仍可为 `SUPPORTED`。这只说明引用准确，而该日志不足以支持报告写出的根因。根因核验规则来自这个演示任务。接入新任务时，由评测方提供可信的公开证据和适用的根因检查。若无法核验推导，判为证据不足。涉及 X/Z 的用例需单独确认 Verilator 是否适用。

## 为什么需要 ChipJudge？

在评估大模型智能体（LLM Agent）进行 RTL 故障归因（RCA）与硬件 Bug 修复时，传统的简单评测流程往往会静默翻车：

- **同源伪共识（False Consensus）：** 3 个 Agent 分支只是复制或重命名了同一份仿真日志，却在多数投票中以 3:1 压过真正具备多源证据支撑的深度归因。
- **位置偏置与高方差投机（Position Bias & Speculative Variance）：** 大模型裁判在 `(A, B)` 与 `(B, A)` 调换顺序后自相矛盾，且容易被写得天花乱坠的长篇猜测忽悠，而非奖励稳健的事实锚定。
- **篡改测试台与 `$finish` 注入作弊（Testbench Cheating）：** 候选补丁偷偷放宽断言、改动 testbench，或在 RTL 中注入 `$finish` / `$display` / `` `define `` 强行伪造“绿灯通过”。
- **弱上游测试台漏放与综合回归退化（Weak Tests & Synthesis Regression）：** 半成品补丁勉强过了公开冒烟测试，却在边界条件下失效，或在综合阶段悄悄引入意外锁存器（Latch）与位宽截断告警。
- **工业 Overlay 作用域混乱（Overlay Scope Confusion）：** 在存在 `local` 本地覆盖 `central` 中央仓的分层芯片回归环境中，Agent 引用了被遮蔽的旧文件或失效的 `` `ifdef `` 条件编译分支。

**ChipJudge** 提供轻量的 Python 验证与排序核心，在每一道门控上遵循 **Fail-Closed（默认拒绝）** 原则。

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

为防止单次运行偶然性或评测偏差，针对基于 `alexforencich/verilog-axis`（`axis_adapter.v`、`axis_pipeline_fifo.v`、`axis_fifo.v`、`axis_frame_len.v`）与 `alexforencich/verilog-axi`（`axi_ram_wr_if.v`）5 个真实历史 Bug 修复提交构建的 CP6 基准，使用宿主机原生 EDA 工具链（CPython 3.13 + Icarus Verilog / `cocotb` / `MyHDL` / Yosys）对照密封 SHA-256 清单进行了端到端独立复跑：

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

## 安装和其他示例

基础包需要 **Python 3.10+**，未声明第三方依赖。使用 `apply_patch()`、Demo 3 与补丁守卫单测需要 `PATH` 上有 **`git`**。溯源核验、保守排序器、Demo 1 与 Demo 2 只需要 Python。

### 1. 克隆与本地可编辑安装

```bash
git clone https://github.com/miaonei233/ChipJudge.git
cd ChipJudge
pip install -e .
```

*（也可以不安装，直接在仓库根目录运行全部单测与离线 Demo。）*

### 2. 运行全量自动化单元测试

```bash
python -B -X utf8 -m unittest discover -s tests -p "test_*.py" -v
```

### 3. 运行早期离线演示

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

证据溯源核验、保守排序器与全部单元测试均**无需任何 EDA 工具**（`apply_patch()` 与补丁守卫单测需 `PATH` 中有 `git`）。如需调用 `chipjudge.judge()` 或 `chipjudge.simulate()` 运行真实动态仿真与 Yosys 综合检查，请确保 `iverilog`、`vvp` 与 `yosys` 在系统 `PATH` 中，或将环境变量 `CHIPJUDGE_EDA_ROOT` / `OSS_CAD_SUITE` 指向 OSS CAD Suite 安装目录。

> **执行安全边界：** 本机 `git`、`iverilog`、`vvp` 与 `yosys` 子进程均以调用方当前的宿主操作系统权限与环境运行（仅使用独立临时目录），ChipJudge 本身不提供操作系统内核/容器级沙箱隔离。运行不可信来源的 RTL 或测试台时，请务必在隔离的容器或虚拟机中执行。

---

## 路线图（Roadmap）

- [x] **v0.1.0：** Layer 0/1 Overlay 溯源与 `` `ifdef `` 宏栈核验、内容指纹并查集去重、对称 AB/BA 贝叶斯 Bradley–Terry 保守排序器、事务隔离 6 门控防作弊补丁守卫（字符串与跨行注释感知词法器、`$clog2` 可综合白名单、新鲜轨迹强校验、多文件异常回滚）与 `abstain` / `minimal_diff` 平局策略。
- [x] **v0.2.0** 已提供确定性 AST 和波形校验、统一命令行及离线审计报告。
- [x] **v0.3.0：** 黑盒边界三态与先验 X/Z 核验、`audit-tb` 确定性测试台变异审计、可插拔结构/FSDB 后端与 Verdi 模板、原生 `-f filelist.f`、`chipjudge-mcp --workspace` 只读工作区、`doctor`/`init-task` 及三平台 GitHub Actions CI。
- [x] **v0.4.0：** 工业级 SoC 全面加固——线网内联赋值、`generate if` 死分支裁剪、位置参数与 `interface`/`modport` 依赖图、原生 FST 多位宽向量规范化、商用 SVA `bind` 子作用域消歧、条件编译宏栈安全扫描、多子系统联合驱动（`secondary_drivers`）与 `non_rtl` 诊断模式、跨文件轮询 `audit-tb`（支持 `--data-dir`/`--tb-define`）、MCP 只读波形检索/采样工具，以及面向 20 万行级大 SoC 的 `SourceManager` 单次注册性能优化。
- [ ] 扩展更多 AST 前端适配、可插拔 SVA 覆盖率适配器与编译期检查优化。
- [ ] **v0.5：** 容器化隔离评测模板（Docker / OCI），支持可复现的盲测多智能体 RTL 评测流水线。

---

## 作者与开源协议

- **作者：** miaonei (喵内) (`@miaonei233`)
- **协议：** 基于 [MIT License](LICENSE) 开源 — `Copyright (c) 2026 miaonei (喵内)`
