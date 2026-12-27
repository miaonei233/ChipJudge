# ChipJudge v0.7.0 · Agent 交付自查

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
| conclusion | kind 为 observation、hypothesis 或 proposal，另给 subject 和 claim |
| evidence | source 写明出处，另给 observation 文字或非空 samples 列表。提供 samples 时按 v0.6 check-samples 的格式检查每一项，包括采样相位和区间边界 |
| verification | state 为 run 或 not_run，detail 写执行结果或未执行的范围 |
| follow_up | action 和 criterion 说明下一步和判据，或用 scope 和 basis 记录收尾范围与依据 |

字段值为非空字符串，samples 例外。顶层可带 agent，评分忽略它。不接受额外顶层字段或重复 JSON 键。缺整项或字段为空扣该项 1 分，重复证据没有额外分。至少出现一个评分项才能给分。默认仅提示第一项缺口。全部波形检查通过时，matched_checks 为检查项数，包含单点和时间窗。其他情况下为 null。结构分只检查上述字段与格式，不能识破内容编造、措辞空泛或凭空给出的期望值。

## 自动调用

- `chipjudge review --report - --json` 从标准输入读取一份 UTF-8 JSON。正常结果含 structure、facts、not_verified，CLI 在原审计位置追加同样的结果，不保存报告正文。审计记录可能包含失败原因里的信号名和路径。
- 只评分时 facts 为 null，成功处理退出 0，分数不触发放行。没有整份报告的 PASS。无法评分时返回 ABSTAIN，退出 3，不生成结构分。
- 指定 `--waveform` 后，只对照该 VCD/FST 与 evidence.samples。source 仅作文字引用，工具不自动打开它。波形检查 PASS、FAIL、ABSTAIN 分别退出 0、2、3。缺样本、缺文件或信号不明时无法核验。有明确反例时优先报错。数据来源、根因和修复正确性仍未验证。
- Python 入口为 `score_report(report)` 和 `review_report(report, waveform=path)`，结果支持 `as_dict()`。Python 调用者直接传字典，未识别的报告抛 ValueError。Python API 不写 CLI 审计。


## English quick reference

Keep the normal answer for the engineer. Pass a small JSON object to `review --report file.json` or UTF-8 stdin via `--report -`. Only the four sections below and the optional `agent` label are accepted at the top level. Each section can earn one point. Free text alone is unscored.

| Section | Fields |
|---|---|
| conclusion | subject, claim, and kind (observation, hypothesis or proposal) |
| evidence | source plus observation or a nonempty samples list in check-samples format |
| verification | state (run or not_run) and detail |
| follow_up | action and criterion, or scope and basis |

Use nonempty strings except for samples. The caller chooses the waveform via `--waveform`. The source label never opens a file. Score-only success exits 0 with `facts: null`. With a waveform, exit 0 means the specified samples matched, 2 indicates a contradiction and 3 indicates missing or unusable evidence. Unscorable inputs exit 3. Only a waveform PASS reports a numeric `matched_checks`. Review does not verify the prose, source identity, root cause or overall fix.
