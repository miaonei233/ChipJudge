# ChipJudge v0.8 开发版 · Agent 交付自查

适用于芯片查因与修复建议。工程师照常提问，Agent 在自然语言答复之外提供一份简短的 UTF-8 JSON。没有结构化内容时提示未评分。工具不猜自由文本的含义，不评价文笔，也不按模型身份加减分。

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
- 只评分时 facts 为 null，成功处理退出 0，分数不触发放行。没有整份报告的 PASS。无法评分时返回 ABSTAIN，退出 3，不生成结构分。
- 指定 `--waveform` 后，facts 对照该 VCD/FST 与 evidence.samples。source 仅作文字引用，工具不自动打开它。已请求的检查全部通过退出 0，任一 FAIL 退出 2，其余有 ABSTAIN 则退出 3。缺样本、缺文件或信号不明时无法核验。有明确反例时优先报错。数据来源、根因和修复正确性仍未验证。
- Python 入口为 `score_report(report)` 和 `review_report(report, waveform=path, basis=record)`，结果支持 `as_dict()`。Python 调用者直接传字典，未识别的报告抛 ValueError。Python API 不写 CLI 审计。


## English quick reference

Keep the normal answer for the engineer. Pass a small JSON object to `review --report file.json` or UTF-8 stdin via `--report -`. Only the four sections below and the optional `agent` label are accepted at the top level. Each section can earn one point. Free text alone is unscored.

| Section | Fields |
|---|---|
| conclusion | subject, claim, and kind (observation, hypothesis or proposal) |
| evidence | source plus observation or a nonempty samples list in check-samples format |
| verification | state (run or not_run) and detail |
| follow_up | action and criterion, or scope and basis |

The v0.8 checkout supports one explicit claim per report. For a point, add a zero-based integer sample_index and a bit string value to conclusion. Use the sample signal as subject. Compare observations, facts (waveform checks) and support (claim check) separately. A null status object means that check was not requested. See examples/point-conflict.json.

For no_transition, reference a transition=none window. For period_violation, supply a matching window and a separate reviewer specification via --basis. PASS confirms the violation. For root_cause, repair or regression_passed, use a separate reviewer record with the same kind, subject and run_id as the executed job. See examples/repair-basis.json. Records are trusted inputs, not authenticated by the tool.

Use nonempty strings for the basic text fields. The caller chooses the waveform via `--waveform`. The source label never opens a file. Score-only success exits 0 with `facts: null`. For requested checks, exit 0 means all of them matched, 2 indicates a contradiction and 3 indicates missing or unusable evidence. Unscorable inputs exit 3. Only a waveform PASS reports a numeric `matched_checks`. Review does not verify the prose, source identity, root cause or overall fix.
