# ChipJudge v0.9.5 开发版 · Agent 交付自查

> **信任前提**：未启用签名时，工具不对输入文件作者或来源做认证；请将 `--requirements`、`--basis`、`--waveform`、`--log`、`--patch`、`--rtl-dir`、`--allowed` 置于被审 AI 写权限之外。CI 场景推荐用 `pack-basis --sign-key-env` 签名并用 `review --verify-key-env` 验签（`hmac-sha256`）。

适用于芯片查因与修复建议。工程师照常提问，Agent 在自然语言答复之外提供一份简短的 UTF-8 JSON（格式见 `chipjudge schema report`）。验收请重点看 `acceptance`、`patch_policy`、`facts` 和 `support`，不要仅凭 4 项结构分判断结论可信度。工具不猜自由文本的含义，不评价文笔，也不按模型身份加减分。

**v0.9.0–v0.9.5 关键变更**：
- `review` 未传任何核验物（`--waveform` / `--log` / `--basis` / `--requirements` / `--clock-check`）时默认返回退出码 `3`；显式加 `--score-only` 时 `4/4` 退出 `0`，`< 4/4` 退出 `2`。
- 新增 `pack-basis`（含 `--junit` 解析与 `--sign-key-env` 签名）、`check-protocol`（`ready_valid` / `no_x` / `req_ack`）、`diff-stimulus`（修前修后激励一致性对比）、`schema`（导出 4 份 JSON Schema）。
- `review --requirements ... --patch ...` 传入 `--rtl-dir` 与 `--allowed`（或在要求文件中提供 `allowed` 列表）时，自动调用 `check_patch` 执行 RTL 防作弊扫描（含 `.svh` 联动检查），违规返回 `FAIL`（退出 `2`）；否则 `not_verified` 会显式列出 `"patch_policy"`。
- `--requirements` 支持 `log_status` / `log_summary` / `log_applied` 与 `protocol`。
- `--clock-check` 支持 SystemVerilog `generate` 索引路径（如 `tb.gen[0].clk`），且允许报告在包含目标时钟窗口的前提下附带辅助采样（如 `rst_n=1`）。
- 支持 `chipjudge --version`（`0.9.5.dev0`）；大波形处理指南见 [docs/LARGE_WAVEFORMS.md](docs/LARGE_WAVEFORMS.md)（支持 `CHIPJUDGE_MAX_WAVE_BYTES` 最高 2 GB）。

## v0.8.3 · 指定检查某路时钟有没有跳变

只在明确要核对某路时钟是否跳变时启用。流程维护者指定检查器名、本次日志和对应波形。Agent 从同一条记录读取信号与窗口，照常交报告。工程师无需另填验收表。示例可从源码根目录直接运行。

```sh
python -m chipjudge review --clock-check CORE --log examples/clock.txt --waveform examples/pulse.vcd --report examples/clock-report.json
```

日志的检查状态是 FAIL，不能据此认定没有跳变。示例报告声称没有跳变时，工具给出实际反例，退出 2。把报告中的 kind 改为 transition、样本的 transition 改为 any，并同步修正文案后，核对通过，退出 0。只交报错记录、换对象、缩短窗口、缺波形、无法唯一确认路径或日志记录时，返回 ABSTAIN，退出 3。

- 支持 [示例格式](examples/clock.txt) 的单作业 clock_check 摘要。首行明确单位 ns，目标行按示例顺序提供完整层级、整数窗口、状态。中间的 period、tolerance、high、low 四项可以整组省略，不据此判断频率或占空比。
- Agent 提交一条窗口记录和对应结论，见 [示例报告](examples/clock-report.json)。工具独立读取日志，按完整路径精确匹配。取起点更新后的电平为初值，只统计起止之间已知的 0→1 或 1→0。X/Z 两侧不连成一次跳变。存在未知区间且没看到确定跳变时拒判。
- Python 用 `review_report(report, clock_check="CORE", log=log, waveform=wave)`。核对结果看 `decision`，JSON 看 `acceptance`。日志行号、摘要、对象和原始窗口在 `log_evidence`。这项检查单独执行，不与 `--requirements`、`--basis`、`--patch` 混用。
- 结果只适用于指定窗口的跳变声明。波形与日志是否同一次运行由调用方确认。工具不判断自由文本、停钟根因、频率达标或修复效果。未指定 `--clock-check` 时保留原有单项核对方式。

## v0.8.2 · 核对一条日志声明

工程师正常提问。Agent 在报告中写出要核对的对象和读数，调用方单独传入这次仿真的日志。无需填写第二份表、指定行号或提供设计规格。从本地源码目录运行以下示例。

```sh
python -m chipjudge review --report examples/log-report.json --log examples/checker.txt
```

报告称 response_check 通过，日志第 3 行明确失败，退出 2。把 [示例报告](examples/log-report.json) 的 value 改为 FAIL，并同步修正 claim，退出 0 表示转述属实，检查器本身仍然失败。缺少日志、目标缺失或记录不明确时退出 3。

每次只查一条。conclusion 包含 kind、subject、claim 和下表中的字段。claim 保留自然语言，判决仅使用结构化字段。

| kind | subject | 其他字段 | 能核验的原始记录 |
|---|---|---|---|
| log_status | 检查器名 | value 为 PASS 或 FAIL | `FAIL response_check`、`PASS response_check` 或 `CORE path=tb.clk status=FAIL` 等独立记录。对象名区分大小写，按完整名称匹配 |
| log_summary | TOTAL | total 为正整数，errors 为 0 到 total 的整数 | `TOTAL 76 ERRORS 3`。如另有 `DIFF test=` 明细，数量须一致 |
| log_applied | 配置名 | value 为字符串 | 显式回执 `CONFIG_APPLIED div=4`。逐字比较，不从参数、请求或默认值推断硬件已生效 |

Python 用 `review_report(report, log=path)`。日志单独核验时看 support.status、support.scope 和 log_evidence。找到明确记录时，log_evidence 含行号、对象、实际值或计数和整份日志的 SHA-256。CLI 审计也保留这些字段，不复制整份原文。调用方应确认日志来源和作业，工具不会打开 evidence.source 所写的路径。日志输入限单作业、普通 UTF-8 文本，最多 256 MiB，每行最多 1 MiB。重复目标、重复 job= 或 RUN 标识等情况会拒判。拼接后缺少作业标识的日志仍可能无法识别。

日志声明可附带独立波形采样。检查结论与波形事实分开显示。请单独执行修复验收，日志核对不能代替 --basis、--requirements 或 --patch。工具不检查整场仿真是否成功，不扫描任意错误关键字，也不能认证日志来源、内容完整性或根因。

## v0.8.1 · 审核方指定验收要求

在源码根目录运行，无需外部依赖。

```sh
python -m chipjudge review --report examples/pulse-report.json --waveform examples/pulse.vcd --requirements examples/pulse-requirements.json
```

报告提供 100、110、130 ns 三个正确读数。审核方要求 120 到 130 ns 的脉冲为高，工具直接在波形查到 120 ns 为低。因此采样和结论都 PASS，指定验收 FAIL，退出 2。去掉 --requirements 再跑会退出 0，只核对提交的内容。

审核方或外层 CI 要固定调用参数并保管要求文件和作业记录。使用 --json 时必须检查 acceptance.status 为 PASS。未提供 --requirements 时没有 acceptance，旧的评分和检查方式不变。缺依据或目标不符时 ABSTAIN，退出 3。明确反例退出 2。工具不认证外部记录来源，不执行仿真，不解析自然语言。

| 要求文件字段 | 含义 |
|---|---|
| kind、subject | 必填，要求报告提出同类、同对象的明确结论。只交假设或建议不能验收修复。 |
| samples | 沿用 check-samples。observation 和 no_transition 的结论须引用列表中的一个采样点或窗口。所有指定项都要成立，报告漏列的项照样检查。时间窗含左端、不含右端。 |
| coverage | 可选，内嵌 check-coverage 信号映射及必测场景，检查整份波形。若配置 coverage.checkers，需从作业记录的 hits 读取命中次数。 |
| run_id | repair、regression_passed、root_cause 必填，与报告 verification.run_id 及独立 --basis 作业记录一致。 |
| checkers | 可选，作业必查项名称列表。逐项核对 --basis 的 checker_results。FAIL 退回，缺项、跳过或仅提供命中数时无法确认。 |

period_violation 沿用独立 --basis 周期规格和窗口，确认超差对应结论依据 PASS。配置 samples 时填你要求成立的行为，避免同时要求同一周期达标又超差。

例如审核一份修复时，可用以下要求。

```json
{"kind":"repair","subject":"pulse-enable","run_id":"demo-42","checkers":["pulse_width"]}
```

传入 --report、--requirements、--patch 和 --basis。修复和回归验收均要求补丁原始字节的 SHA-256 与作业记录 patch_sha256 一致。根因对照不强制有补丁。作业若附波形或声明 waveform_sha256，须同时提供相符的波形和摘要。作业关联失败直接返回 ABSTAIN，不拿其他作业的结果判断本次修改。此例还要在作业记录提供 checker_results 对象，如 `{"pulse_width":"PASS"}`，以及下表的修后检查字段。摘要只绑定该份补丁，不能替代验证基线 RTL、编译参数和整个工程版本。

Python 调用使用 `review_report(report, requirements=rules, basis=record, patch=patch_bytes, waveform=path)`。审核方传字典，补丁传 bytes。按需省略可选参数。返回值的 acceptance 仅覆盖指定目标和本次检查范围。CLI 同步记录验收判决和补丁摘要。

## 直接试用

在仓库根目录运行。第一条仅评分，无需安装波形后端。第二条需要 pylibfst，可通过 `python -m pip install ".[fst]"` 安装。

```sh
python -m chipjudge review --report examples/agent-report.json
python -m chipjudge review --report examples/agent-report.json --waveform tests/fixtures/counter.fst
```

[示例报告](examples/agent-report.json)故意把 20 ns 沿后计数写成 2。第一条显示波形未核验、结构 4/4。第二条先显示 FAIL 和实测值 1，再显示结构 4/4。把示例中样本的 value 改成 `00000001` 可以复核正确采样。工具只对比提交的采样字段，无法判断正文是否与采样一致。

## 给 Agent 的收尾约定

> 最终答复照常写给工程师。另用下表的四个字段描述这次交付。未运行就如实说明，不要编造现场。只有获准读取的波形才作为命令行输入。缺证据时直接说明缺什么。遇到采样矛盾，先给出原始时刻和实测值。

| 每项 1 分 | 必填内容 |
|---|---|
| conclusion | kind 为 observation、hypothesis、proposal 或下表的扩展类型，另给 subject 和 claim |
| evidence | source 写明出处，另给 observation 文字或非空 samples 列表。提供 samples 时按 v0.6 check-samples 的格式检查每一项，包括采样相位和区间边界 |
| verification | state 为 run 或 not_run，detail 写执行结果或未执行的范围 |
| follow_up | action 和 criterion 说明下一步和判据，或用 scope 和 basis 记录收尾范围与依据 |

基础字段使用非空字符串，samples 为列表，扩展的 sample_index 为整数。顶层可带 agent，评分忽略它。不接受额外顶层字段或重复 JSON 键。缺整项或字段为空扣该项 1 分，重复证据没有额外分。至少出现一个评分项才能给分。默认仅提示第一项缺口。全部波形检查通过时，matched_checks 为检查项数，包含单点和时间窗。其他情况下为 null。结构分只检查上述字段与格式，不能识破内容编造、措辞空泛或凭空给出的期望值。

## v0.8 开发版 · 如何核验一条关键结论

每次提交一条需要核验的结构化结论。只写在 claim 里的自然语言不会被解析。旧报告仍可评分和查波形。

```sh
python -m chipjudge review --report examples/point-conflict.json --waveform tests/fixtures/counter.fst
python -m chipjudge review --report examples/repair.json
python -m chipjudge review --report examples/repair.json --basis examples/repair-basis.json
```

第一条的采样正确，结论却写成 2，退出 2。第二条缺修后记录，退出 3。第三条使用虚构的审核方记录，发现正常脉冲也没了，退出 2。后两条无需波形依赖。

| conclusion.kind | 怎样核验 |
|---|---|
| observation | 在 conclusion 里同时给 sample_index 和 value。编号从 0 开始指向 evidence.samples，subject 要与信号名相同，value 为与位宽一致的四态字符串。结论与采样各自和实测值比较。 |
| no_transition | 同样给 sample_index 和信号名，引用 transition 为 none 的时间窗。不从两个相同的单点推断中间没有跳变。 |
| period_violation | 引用同一个信号的时间窗，如 transition 为 any。审核方另给 start_ns、end_ns、period_ns、tolerance_ns。窗口须相同。此处 support 为 PASS 表示确实有周期超差。 |
| root_cause | 审核方给不同的 control_run_id，reproduced、isolated、fault_removed 都须为 true。仅表示有支持假设的单因素对照。 |
| repair | 审核方记录的 phase 为 post_fix，fault_removed 和 normal_preserved 都须为 true。 |
| regression_passed | 审核方给 total、passed、failed、skipped 四个非负整数。要求总数大于零且计数一致。有失败项判 FAIL，只有跳过而无失败时判 ABSTAIN。 |

前 3 种需传 --waveform。后 4 种需通过 --basis 单独指定审核方 JSON，kind、subject 与结论完全相同。最后 3 种还要求 verification.state 为 run，verification.run_id 与审核方的 run_id 相同。若同时查波形，作业记录还须带匹配的 waveform_sha256。审核方负责从可信作业提取并保管记录，工具不认证记录的作者，也不会打开报告声称的日志路径。避免让提交者自行填写 --basis。

命令行默认最多展示前三项实测。--json 的 observations 保留已核对的采样和窗口结果，遇到错误可能提前结束。facts 代表采样核对，support 代表结论依据。null 表示该项未核验。只交旧版 observation、hypothesis 或 proposal 且未请求结论核验时，support 为 null。需要核验时，调用方应确认对应 scope 和状态，不能只看退出码。

## 自动调用

- `chipjudge review --report - --json` 从标准输入读取一份 UTF-8 JSON。正常结果含 structure、facts、observations、support、not_verified，CLI 在原审计位置追加同样的结果，不保存报告正文。审计记录可能包含信号名、实测值和路径。
- 没有核验物且未加 `--score-only` 时返回 `ABSTAIN`（退出 `3`）；显式传入 `--score-only` 时 `facts` 为 `null`，`4/4` 退出 `0`、`< 4/4` 退出 `2`。需要验收结论时请始终检查 `acceptance` / `patch_policy` / `facts` / `support`。
- 指定 `--waveform` 后，facts 对照该 VCD/FST 与 evidence.samples。source 仅作文字引用，工具不自动打开它。已请求的检查全部通过退出 0，任一 FAIL 退出 2，其余有 ABSTAIN 则退出 3。缺样本、缺文件或信号不明时无法核验。有明确反例时优先报错。数据来源、根因和修复正确性仍未验证。
- Python 入口为 `score_report(report)` 和 `review_report(report, waveform=path, basis=record)`，结果支持 `as_dict()`。Python 调用者直接传字典，未识别的报告抛 ValueError。Python API 不写 CLI 审计。


## English quick reference

Use --log with one caller-selected, single-run UTF-8 file (256 MiB max, 1 MiB per line). Use log_status for a named PASS or FAIL, log_summary for TOTAL with integer total and errors, or log_applied for an explicit CONFIG_APPLIED receipt. The table above shows the exact formats. Check support.status and log_evidence. A truthful report of a failed checker passes the statement check. The tool cannot authenticate the log or confirm the whole simulation. Run job acceptance separately.

In the v0.8.1 checkout the reviewer can supply --requirements. Pin this file and the command outside the submitting agent. Require acceptance.status to equal PASS. Without this option there is no acceptance decision. The pulse example above exits 2 because the waveform violates a required window omitted from the report.

Require kind and subject. The optional samples and coverage use the existing formats. Point and no-transition claims must reference a required sample. For job claims, match run_id across the requirements, report and independent --basis. For repair or regression, supply --patch matching patch_sha256. If the job includes a waveform, match waveform_sha256 too. An optional checkers list requires PASS entries in checker_results. Counts only demonstrate hits. The reviewer is responsible for record authenticity.

Keep the normal answer for the engineer. Pass a small JSON object to `review --report file.json` or UTF-8 stdin via `--report -`. Only the four sections below and the optional `agent` label are accepted at the top level. Each section can earn one point. Free text alone is unscored.

| Section | Fields |
|---|---|
| conclusion | subject, claim, and kind (observation, hypothesis or proposal) |
| evidence | source plus observation or a nonempty samples list in check-samples format |
| verification | state (run or not_run) and detail |
| follow_up | action and criterion, or scope and basis |

The v0.8 checkout supports one explicit claim per report. For a point, add a zero-based integer sample_index and a bit string value to conclusion. Use the sample signal as subject. Compare observations, facts (waveform checks) and support (claim check) separately. A null status object means that check was not requested. See examples/point-conflict.json.

For no_transition, reference a transition=none window. For period_violation, supply a matching window and a separate reviewer specification via --basis. PASS confirms the violation. For root_cause, repair or regression_passed, use a separate reviewer record with the same kind, subject and run_id as the executed job. See examples/repair-basis.json. Records are trusted inputs, not authenticated by the tool.

Use nonempty strings for the basic text fields. The caller chooses the waveform via `--waveform`. The source label never opens a file. Without verification inputs, `review` exits 3 by default; pass `--score-only` explicitly to exit 0 on 4/4 or 2 on <4/4. For requested checks, exit 0 means all of them matched, 2 indicates a contradiction and 3 indicates missing or unusable evidence. Unscorable inputs exit 3. Only a waveform PASS reports a numeric `matched_checks`. Review does not verify prose or root cause; use `pack-basis --sign-key-env` and `review --verify-key-env` to authenticate reviewer records with HMAC-SHA256.
