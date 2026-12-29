# ChipJudge

[![CI](https://github.com/miaonei233/ChipJudge/actions/workflows/ci.yml/badge.svg)](https://github.com/miaonei233/ChipJudge/actions/workflows/ci.yml)
![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-blue)
[![License: MIT](https://img.shields.io/badge/license-MIT-green)](LICENSE)
[![Release v0.7.0](https://img.shields.io/badge/release-v0.7.0-informational)](https://github.com/miaonei233/ChipJudge/releases/tag/v0.7.0)

[English](README.md) | 简体中文

**离线复核芯片调试报告、RTL 补丁、波形和接口覆盖情况。**

一份调试报告可以四项齐全，同时把计数器的值读错。v0.7 的 `review` 给交付说明打结构分，还能对照独立指定的 VCD 或 FST 核验采样。两项结果分开显示。

> **独立性与信任边界（必读）**：未启用签名时，ChipJudge 是无状态本地规则核验器，**不对输入文件来源做身份认证**——第三方独立性要求将 `--requirements`、`--basis`、`--waveform`、`--log`、`--patch`、`--rtl-dir` 与 `--allowed` 置于被审 AI 写权限之外。接入 CI 后，建议使用 **`pack-basis --sign-key-env`** 和 **`review --verify-key-env`**（纯标准库 `hmac-sha256`）给审核记录盖章验签，任意篡改或未签名记录都会被拦截。
>
> **v0.9.0–v0.9.5 主要更新**：
> - `review` 未传任何核验物时默认退出 `3`；显式传入 `--score-only` 时 `4/4` 退出 `0`、`< 4/4` 退出 `2`（验收请以 `acceptance` / `patch_policy` / `facts` / `support` 为准，勿仅看 4 项结构分）。
> - `pack-basis`：自动从波形、补丁、检查器 JSON 或标准 **JUnit XML**（`--junit`）打包生成 `basis.json`，并支持可选 `--sign-key-env` 签名（`hmac-sha256`）。
> - `check-protocol`：在时钟上升沿前全波形扫描 `ready_valid`（反压稳定性）、`no_x`（复位释放后无 X/Z）及 `req_ack`（孤立 ack / 超时）。
> - `diff-stimulus`：对比修前/修后两份波形在 `[start_ns, end_ns)` 内指定输入信号的初值与全部跳变是否完全一致。
> - `schema [report|requirements|basis|protocol]`：输出内置的 JSON Schema（Draft 2020-12）定义。
> - `judge-patch`（`v0.9.3`）：支持 `.svh` 头文件与所有引用它的 `.sv`/`.v` 联动 AST 检查（缺任一引用文件即拒判 `ABSTAIN`；预存于 `generate if` 分支内的 `$finish` 属未展开语法树的已知边界）。
> - `review --requirements ... --patch ...` 传入 `--rtl-dir` 和 `--allowed`（或要求文件中的 `allowed`）时会调用 `check_patch` 执行防作弊扫描，违规直接 `FAIL`（退出 `2`）；否则 `not_verified` 会显式列出 `"patch_policy"`。
> - `v0.9.5`：新增[大波形处理指南](docs/LARGE_WAVEFORMS.md)、可配置上限环境变量 `CHIPJUDGE_MAX_WAVE_BYTES`（默认 200 MB，硬上限 2 GB）及 VCD 加载热循环优化。

以下判决适用于各独立检查命令。使用 `review` 时请分开查看 `acceptance`、`patch_policy`、`facts` 和 `support`。

| 判决 | 文本输出 | 退出码 | 含义 |
|---|---|---|---|
| `PASS` | `OK` | `0` | 仅本次 `scope` 内的检查通过。 |
| `FAIL` | `FAIL <reason>` | `2` | 发现明确矛盾、策略违例，或必需场景/检查器命中数为 0。 |
| `ABSTAIN` | `ABSTAIN <reason>` | `3` | 证据缺失或有歧义、记录不完整、缺少可选依赖，或审计日志写入失败。 |

波形观测 `PASS` 不能证明根因已确认或补丁整体正确——请结合 `--json`（或 Python `result.as_dict()`）中的 `scope` 与 `not_verified` 使用。

> **从 [v0.4.1](https://github.com/miaonei233/ChipJudge/tree/v0.4.1) 升级**　从 v0.6 起，旧版任务入口、MCP 服务、内置仿真与综合、变异测试、候选排名、根因等级、HTML 报告及 FSDB 直读已移除。请在外部执行仿真并提供 VCD 或 FST（使用商业 FSDB 波形的用户请先在 EDA 环境中导出所需的局部 VCD/FST），按下表选用独立命令。依赖旧流程的项目可继续固定在 `v0.4.1`。

## 安装

直接从 GitHub 安装：

```bash
# 核心功能：VCD 与 SHA-256 文件清单核验（零第三方依赖）
python -m pip install "git+https://github.com/miaonei233/ChipJudge.git@v0.7.0"

# 完整功能：增加 RTL AST 补丁检查与 FST 压缩波形读取
python -m pip install "chipjudge[ast,fst] @ git+https://github.com/miaonei233/ChipJudge.git@v0.7.0"
```

或在本地仓库根目录安装：

```bash
python -m pip install .
python -m pip install ".[ast,fst]"
```

| 功能 | 额外依赖 |
|---|---|
| `review` (JSON/VCD), `check-samples`（`.vcd`）、`check-coverage`（`.vcd`）、`check-hashes` | 仅 Python 3.10+ 标准库 |
| `judge-patch` | `pyslang`（`[ast]`）和 `git` |
| 读取 `.fst` 波形 | `pylibfst`（`[fst]`） |

## 快速试用

### 先复现一次满分报告中的错误

在本分支源码根目录运行。第一条只检查[样例报告](examples/agent-report.json)是否包含结论、依据、验证状态和后续动作或收尾依据。第二条需安装 FST 依赖。

```bash
python -m chipjudge review --report examples/agent-report.json
python -m chipjudge review --report examples/agent-report.json --waveform tests/fixtures/counter.fst
```

第一条显示结构 4/4，波形未核验。第二条预期退出 2。报告称 20 ns 沿后计数为 2，实测为 1。

```text
波形采样 FAIL tb_counter.u_dut.cnt at 20 ns (post-edge): expected 00000010, observed 00000001
结构 4/4
未核验：正文、波形来源、根因及修复效果
实测 [0] tb_counter.u_dut.cnt @ 20 ns (post-edge) = 00000001
```

加 `--json` 可查看 `structure.items`、`facts` 和 `not_verified`。未传波形时 `facts` 为 null。全部采样符合时 `matched_checks` 给出通过的波形检查项数，其他情况为 null。即使采样正确，正文仍可能写错。工具不读自由文本来判断根因。详见[报告格式与退出码](AGENT_REVIEW.md)。

### v0.8 开发版

在本分支源码目录中运行下方命令。发布版 v0.7.0 不包含这项检查。采样写 1，结论写 2，工具实测为 1。结构 4/4，采样 PASS，结论依据 FAIL，退出 2。独立作业记录和周期规格的用法见[交付指南](AGENT_REVIEW.md)。

```sh
python -m chipjudge review --report examples/point-conflict.json --waveform tests/fixtures/counter.fst
```

### v0.8.2 · AI 把失败说成通过了？

在本分支源码目录核对[报告](examples/log-report.json)和[原始日志](examples/checker.txt)。第 3 行与报告矛盾，退出 2。仅核对这一条声明。[支持的记录及限制](AGENT_REVIEW.md)

```sh
python -m chipjudge review --report examples/log-report.json --log examples/checker.txt
```

### v0.8.1 · 漏报的脉冲也要查

下面的命令会查到报告遗漏的 120 ns 脉冲，退出 2。审核方固定要求文件，自动验收时确认 `acceptance.status` 为 PASS。[验收与作业关联](AGENT_REVIEW.md)

```sh
python -m chipjudge review --report examples/pulse-report.json --waveform examples/pulse.vcd --requirements examples/pulse-requirements.json
```

### Python API

下面的 VCD 上升沿分别在 3、13、23 ns，第二个高脉冲持续 3 ns（13–16 ns），规格要求 4 ns。保存为 `demo.py` 并运行 `python demo.py`。

```python
from pathlib import Path
from tempfile import TemporaryDirectory
from chipjudge import check_samples

with TemporaryDirectory() as folder:
    wave = Path(folder) / "clock.vcd"
    wave.write_text("""$timescale 1 ns $end
$scope module tb $end
$var wire 1 ! clk $end
$upscope $end
$enddefinitions $end
#0
0!
#3
1!
#7
0!
#13
1!
#16
0!
#23
1!
#27
0!
#30
""", encoding="ascii")
    spec = dict(signal="tb.clk", start_ns=0, end_ns=30, period_ns=10, tolerance_ns=0)
    print(check_samples(wave, [spec]).status.value)
    result = check_samples(wave, [dict(spec, high_ns=4)])
    print(result.status.value, result.reason)
```

预期输出：

```text
PASS
FAIL tb.clk [0, 30) ns: high_ns from 13 to 16 ns, observed 3 ns, expected 4 +/- 0 ns
```

### CLI 与 `--json`

上一段用临时目录运行。要在 CLI 复用波形，请把示例中的 `wave = Path(folder) / "clock.vcd"` 换成 `wave = Path("clock.vcd")` 后重新运行，再将以下内容保存为 `samples.json`。

```json
[{"signal": "tb.clk", "start_ns": 0, "end_ns": 30, "period_ns": 10, "high_ns": 4, "tolerance_ns": 0}]
```

执行：

```bash
chipjudge check-samples --waveform clock.vcd --samples samples.json --json
```

输出（退出码 `2`）：

```json
{"status":"FAIL","scope":"waveform_observations","reason":"tb.clk [0, 30) ns: high_ns from 13 to 16 ns, observed 3 ns, expected 4 +/- 0 ns","not_verified":["root_cause","repair_correctness","scenario_coverage","checker_hits"]}
```

## 命令与接口一览

| CLI 命令 | Python API |
|---|---|
| `chipjudge review --report report.json [--log run.log] [--waveform run.vcd] [--basis record.json] [--requirements rules.json] [--patch fix.patch] [--verify-key-env VAR]` | `score_report(report)`, `review_report(report, ...)` |
| `chipjudge pack-basis --kind repair --subject s --run-id r [--waveform w] [--patch p] [--junit j.xml] [--sign-key-env VAR] [-o basis.json]` | `pack_basis(...)`, `sign_record(...)`, `verify_record(...)` |
| `chipjudge judge-patch --rtl-dir rtl --patch fix.patch --allowed dut.sv` | `check_patch(root, patch, allowed)` |
| `chipjudge check-samples --waveform run.vcd --samples samples.json` | `check_samples(waveform, samples)` |
| `chipjudge check-protocol --waveform run.fst --config protocol.json` | `check_protocol(waveform, config)` |
| `chipjudge check-coverage --waveform run.fst --config interface.json` | `check_coverage(waveform, config, hits=None)` |
| `chipjudge diff-stimulus --before old.vcd --after new.vcd --signals clk rst_n --start-ns 0 --end-ns 100` | `diff_stimulus(before_wave, after_wave, signals, start_ns, end_ns)` |
| `chipjudge check-hashes --root rtl --manifest hashes.json` | `check_hashes(root, expected)` |
| `chipjudge schema [report\|requirements\|basis\|protocol]` | `importlib.resources.files("chipjudge.schemas")` |

包顶层同时导出 `open_waveform`、`Result` 和 `Status`。

- 所有判决类 CLI 子命令均支持 `--json`，输出结构与 `result.as_dict()` 一致。
- `check-samples`、`check-protocol`、`check-coverage`、`diff-stimulus`、`check-hashes` 均支持可选 `--patch <file>`（`judge-patch` 为必填），用于将该补丁的 SHA-256 摘要一并写入审计日志。

## 检查项说明

### `judge-patch` — RTL 补丁边界与 AST 安全检查

补丁仅应用到**临时副本**，原始源码目录保持只读。依赖 `pyslang` 与 `git`。

- **白名单限制（`--allowed`）**：仅允许修改审核方明确列出的 `.v`、`.sv` 或 `.svh` 文件（排除测试台）。对头文件改动先检查违规项，无法确认所有引用处影响时返回 `ABSTAIN`。
- 原始 RTL 语法有错时返回 `ABSTAIN`，补丁引入语法错误时返回 `FAIL`。拒绝空修改、文件增删、重命名、二进制补丁等不支持的变更。
- **预处理与断言保护**：拦截新增的禁用预处理指令（`` `define ``、`` `undef ``、`` `include ``、`` `timescale ``、`` `default_nettype ``、`` `celldefine ``、`` `endcelldefine ``、`` `pragma ``、`` `line ``），拦截删除或弱化的 SVA 与厂商断言宏（含未激活 `` `ifdef `` 分支中的断言）。
- **防仿真作弊与宏分叉检测**：拦截新增的 `force`、`release`、`deassign`、`initial`、`#delay`、过程级 `##delay` 与非白名单 `$task`（保留 `$clog2`/`$bits` 等标准可综合系统函数，以及 `generate if/case` 中合法的综合期严重性任务）。对涉及工具条件宏（`SYNTHESIS`、`SYNTH`、`SIM`、`SIMULATION`、`VERILATOR`、`ICARUS`、`IVERILOG`、`VCS`、`XCELIUM`、`INCA`、`NCVERILOG`、`MODELSIM`、`QUESTA`、`SIMULATOR`、`RTL_SIM`、`FUNC_SIM`、`__ICARUS__`、`__VERILATOR__`）的改动，检测定义与未定义两种视图间是否新增行为 token 差异。

### `check-samples` — 四态单点、区间与时钟时序

支持读取默认不超过 `200,000,000` 字节（200 MB）的 VCD 或 FST 波形（可通过环境变量 `CHIPJUDGE_MAX_WAVE_BYTES` 上调至最高 2 GB；`vcd2fst` 压缩、FSDB 按窗导出及 `$dumpoff` 说明见[大波形处理指南](docs/LARGE_WAVEFORMS.md)），超限返回 `ABSTAIN`。

- **单点采样**：必须写明 `phase`——`pre-edge` 取该时刻更新前的值，`post-edge` 取该时刻更新结束后的值：
  ```json
  [{"signal": "top.valid", "time_ns": 12, "phase": "pre-edge", "value": "x"}]
  ```
- **单比特区间** `[start_ns, end_ns)`：起点取更新后值，终点取更新前值，只算严格位于区间内部的跳变。可用 `"transition": "any"`（至少一次已知 `0→1` 或 `1→0`）、`"transition": "none"`（无跳变），或 `"value": "0"` / `"value": "1"`（全程保持）：
  ```json
  [{"signal": "top.clk", "start_ns": 20, "end_ns": 30, "transition": "none"}]
  ```
  记录不完整、存在暂停记录（`$dumpoff`）或信号路径不唯一返回 `ABSTAIN`。`X`/`Z` 不能算有效跳变，但已有明确反例仍报 `FAIL`。没有独立的使能或复位窗口时，不要仅凭跳变推断停钟原因。
- **时钟时序**：至少指定 `period_ns`（上升到上升）、`high_ns`（上升到下降）、`low_ns`（下降到上升）之一，并必须给出非负绝对容差 `tolerance_ns`（单位 ns，含边界，精确比较填 `0`）：
  ```json
  [{"signal": "top.clk", "start_ns": 0, "end_ns": 50, "period_ns": 10, "high_ns": 4, "low_ns": 6, "tolerance_ns": 0.1}]
  ```
  只配对严格位于窗口内部的完整间隔，不跨 `X`/`Z`。某项无完整间隔、存在未知电平或截断段已超过上限时返回 `ABSTAIN`；已量到的明确违规优先报 `FAIL`。请按规格选取时钟使能后、复位外的稳定窗口。

### `check-coverage` — Ready/Valid 场景计数与外部检查器

在复位外的每个 `clock` 上升沿取沿前值，仅支持单比特信号。

配置字段：

| 字段 | 必填 | 说明 |
|---|---|---|
| `clock`、`valid`、`ready` | 是 | 单比特层次化信号名。 |
| `required` | 是 | 非空必需场景列表，支持：`handshake`、`stall`、`last`、`non_last`、`last_stall`、`non_last_stall`、`contention`。 |
| `last` | 若包含 `*last*` 场景 | 单比特末拍信号。 |
| `sel` | 否 | 可选通道选择信号，与 `valid` 相与。 |
| `reset` | 否 | 格式 `{"signal": "tb.rst_n", "active": 0}`（`active` 为 `0` 或 `1`）；有效复位拍跳过。 |
| `requests` | 若包含 `contention` | 至少 2 路互不为别名的原始请求信号；同时 ≥2 路为高计为 `contention`。 |
| `checkers` | 否 | 需核对的外部检查器名称列表，配合 `--hits <file>` 传入（如 `{"stable": 2}`）。零次报 `FAIL`，缺失报 `ABSTAIN`。 |

`interface.json` 示例：

```json
{
  "clock": "tb.clk",
  "reset": {"signal": "tb.rst_n", "active": 0},
  "valid": "tb.valid",
  "ready": "tb.ready",
  "last": "tb.last",
  "requests": ["tb.req0", "tb.req1"],
  "required": ["handshake", "stall", "contention"]
}
```

`--json` 输出示例（退出码 `0`）：

```json
{"status":"PASS","scope":"scenario_coverage","reason":"","not_verified":["root_cause","repair_correctness","checker_hits"],"counts":{"handshake":1,"stall":1,"contention":1},"uncertain_counts":[]}
```

- `counts` 记录完整扫描后各必需场景的已确认上升沿命中拍数（未完成扫描时 JSON 不含该字段，Python 中 `result.counts` 为 `None`）。
- 例如 `handshake: 2` 可满足“至少发生一次”，不满足“只接收一拍”。多拍协议需另行核对事务数、顺序与响应内容。
- 出现在 `uncertain_counts` 中的场景存在 `X`/`Z` 或时钟毛刺，对应计数只是**下限**。

### `check-hashes` — 文件清单一致性

将相对 POSIX 路径（禁止 `\`、`:`、`..`、绝对路径或越界符号链接）映射到 64 位 SHA-256 十六进制摘要：

```json
{"dut.sv": "0123456789abcdef..."}
```

## 审计日志

每次 CLI 调用都会向 `~/.chipjudge/audit.jsonl` 追加一条 JSON 记录（UTC 时间戳、命令、`patch_sha256` 及判决字段），并在写入后设为只读（`0o400`）。在 CI、只读主目录或隔离复核场景下，可通过环境变量 `CHIPJUDGE_AUDIT_LOG` 指定日志路径。若审计日志写入失败，CLI 会返回 `ABSTAIN`（退出码 `3`，`scope` 为 `audit_log`），不会误报 `PASS`。

## 接入 Coding Agent 与 CI

- 对 `review`，退出 0 可能只是结构评分完成。需要独立核对时，要求 `facts.status` 为 `PASS`，并确认采样覆盖了目标行为。退出 2 表示有反例，3 表示无法确认。
- **以独立规格为基准**：期望值取自设计规格、验证计划或外部检查器配置，不能用提交者自报摘要代替。
- **同时查“故障消失”和“正常仍在”**：复核修复补丁时，既要确认异常脉冲/错误行为已消除，也要确认合法脉冲或握手未丢失。
- **留存原始 `--json` 输出**：保存原始 JSON、退出码和相关审计记录，方便人工复核检查范围与未核验项。

## 开发与测试

```bash
python -B -m unittest discover -s tests -v
```

版本历史与发布说明见 [GitHub Releases](https://github.com/miaonei233/ChipJudge/releases)。
