# ChipJudge

**Offline checks for RTL patches and simulation evidence · v0.6.0 · Python 3.10+ · [MIT](LICENSE)**

ChipJudge checks an RTL diff, a waveform claim, required ready/valid scenarios, or a file manifest. Run it from a terminal, CI job or coding agent. Each verdict covers one check. Your simulator produces the waveform and your verification plan supplies the expected behavior.

验证工程师可以用 ChipJudge 复核 AI 或同事交来的补丁和仿真结果。例如，时钟周期符合要求，某一拍的高电平却短了 1 ns。只看周期会放过它，加入脉宽要求就能定位这一拍。

> **从 [v0.4.1](https://github.com/miaonei233/ChipJudge/tree/v0.4.1) 升级**　这是一次不兼容更新。旧版任务入口、MCP、内置仿真与综合、变异测试、候选排名、根因等级、HTML 报告及 FSDB 直读已移除。请在外部执行仿真，准备 VCD 或 FST，按下表选用独立命令。依赖旧流程的项目可继续固定在 v0.4.1。

## 快速试用 · Quick start

在仓库根目录运行 `python -m pip install .` 即可核对 VCD 和文件摘要。需要 RTL 与 FST 支持时使用 `python -m pip install ".[ast,fst]"`，补丁检查还需要 Git。

下面的例子只用 VCD。上升沿分别在 3、13、23 ns，第二个高脉冲持续 3 ns，规格要求 4 ns。把代码保存为 `demo.py`，执行 `python demo.py`。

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

第一行应为 `PASS`，第二行应为 `FAIL`，指出 13–16 ns 的高脉宽偏短。

## 命令与接口 · CLI and Python API

| CLI | Python API |
|---|---|
| `chipjudge judge-patch --rtl-dir rtl --patch fix.patch --allowed dut.sv` | `check_patch(root, patch, allowed)` |
| `chipjudge check-samples --waveform run.vcd --samples samples.json` | `check_samples(waveform, samples)` |
| `chipjudge check-coverage --waveform run.fst --config interface.json --patch fix.patch` | `check_coverage(waveform, config, hits=None)` |
| `chipjudge check-hashes --root rtl --manifest hashes.json` | `check_hashes(root, expected)` |

`--allowed` 由审核方列出允许改动的 .v 或 .sv 文件，测试台排除在外。可同时列入供解析用的 .svh 头文件，对无法确认所有引用处影响的头文件改动返回 ABSTAIN。补丁仅应用到临时副本。
VCD 或 FST 采样清单示例为 `[{"signal":"top.valid","time_ns":12,"phase":"pre-edge","value":"x"}]`。文件清单将相对路径映射到 SHA-256 十六进制值。

波形超过 200,000,000 字节时拒读。单点采样必须写明 `phase`，`pre-edge` 取该时刻之前的值，`post-edge` 取该时刻更新结束后的值。
同一清单也可核对单比特区间，例如 `[{"signal":"top.clk","start_ns":20,"end_ns":30,"transition":"none"}]`。起点取更新后值，终点取更新前值，只算区间内部的跳变。用 `"transition":"any"` 要求至少一次已知的 0→1 或 1→0，或将 transition 换为 `"value":"0"` 或 `"value":"1"` 要求全程保持。每个时间戳只看最终值。记录越界、暂停记录或信号不唯一返回 ABSTAIN。X/Z 不能算有效跳变，已有明确反例仍报 FAIL。没有独立的使能条件或复位窗口时，不从跳变推断停钟原因。

时钟示例为 `[{"signal":"top.clk","start_ns":0,"end_ns":50,"period_ns":10,"high_ns":4,"low_ns":6,"tolerance_ns":0.1}]`。周期按相邻上升沿量，高、低脉宽分别按上升到下降、下降到上升量。三项至少指定一项，必须给出绝对容差（单位 ns，含边界，精确比较填 0）。每个完整间隔单独比较。只配对严格位于窗口内部的沿，不跨 X/Z。某项无完整间隔、存在未知电平或截断段已超过上限时返回 ABSTAIN，已量到的明确违规优先报 FAIL。请按规格选取时钟使能后、复位外的稳定窗口。

覆盖检查按 `{"clock":"tb.clk","valid":"tb.v","ready":"tb.r","required":["handshake","stall"]}` 映射单比特信号，每个有效时钟上升沿取沿前值。可选的 `sel` 限定当前通道。多路竞争要求至少两路原始请求同时为高。
如需核对外部检查器，在配置添加 `"checkers":["stable"]`，用 `--hits assertion_hits.json` 提供 `{"stable":2}`。零次为失败，缺少数据则无法确认。
每次 CLI 调用追加一条记录到 `~/.chipjudge/audit.jsonl`，写后设为只读。审核方可用 `CHIPJUDGE_AUDIT_LOG` 指定路径。未传 `--patch` 时补丁哈希为空。

每条命令只判断本项。PASS 输出 `OK` 并退出 0，FAIL 和 ABSTAIN 附原因，分别退出 2 和 3。

在子命令后加 `--json` 可查看 `status`、`scope`、`reason` 和 `not_verified`。Python API 返回结果的 `as_dict()` 提供同样的内容。

覆盖扫描完成后，`counts` 给出所要求场景的已确认命中拍数。例如 `"counts":{"handshake":2}` 表示在两个有效沿发生握手。它可以满足“至少发生一次”，但不满足“只收一拍”。若场景出现在 `uncertain_counts` 中，计数只是下限。未完成扫描时 JSON 不提供计数，Python 的 `result.counts` 为 `None`。多拍协议需要单独核对事务数、顺序与响应内容。
