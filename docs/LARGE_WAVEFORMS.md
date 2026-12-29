# Handling Large Waveforms / 大波形处理指南

By default, ChipJudge enforces a **200 MB** (`200_000_000` bytes) limit per waveform file (`VCD` or `FST`) to keep reviews fast, deterministic, and bounded in memory.

默认情况下，ChipJudge 对单个波形文件（`VCD` / `FST`）限制为 **200 MB**（`200_000_000` 字节），以保证离线复核速度稳定、内存可控。

When a simulation dump exceeds 200 MB, prefer **compressing to FST** or **slicing to the target time window and signals** before passing it to ChipJudge.

---

## 1. Convert VCD to Compressed FST (`vcd2fst`)

FST is typically **5×–20× smaller** than raw text VCD and is read natively via `chipjudge[fst]` (`pylibfst`).

```bash
vcd2fst full.vcd full.fst
chipjudge check-protocol --waveform full.fst --config protocol.json
```

`vcd2fst` ships with GTKWave (Ubuntu: `sudo apt-get install gtkwave`; Windows: OSS CAD Suite / GTKWave).

---

## 2. Slice Commercial FSDB by Time Window & Signals

ChipJudge does not read proprietary FSDB directly. Export a scoped VCD or FST inside your EDA environment:

```bash
# Example: export only the failing window [100ns, 500ns] for specific scopes/signals
fsdb2vcd full.fsdb -o slice.vcd -bt 100ns -et 500ns -s top.u_dut.u_fifo
vcd2fst slice.vcd slice.fst
```

Or use `fsdbreport` when you only need tabular edge snapshots for manual verification.

---

## 3. Dump Scoped Waveforms Directly in the Simulator

- **Verilator**: compile with `--trace-fst` and limit depth (`$dumpvars(2, tb.u_dut)`).
- **Icarus Verilog**: run `vvp sim.out -fst` to write compressed FST directly.
- **Synopsys VCS**: dump only the needed hierarchy/time window rather than full-chip zero-to-end traces.

> **Important (`$dumpoff` caveat)**: If a waveform contains `$dumpoff` / `$dumpon` pauses inside a checked window `[start_ns, end_ns)`, ChipJudge intentionally returns **`ABSTAIN`** (exit code `3`) instead of guessing missing signal values. Always export a continuous, unpaused recording covering the entire window under review.

---

## 4. Temporarily Raising the Size Limit (`CHIPJUDGE_MAX_WAVE_BYTES`)

If you already sliced/compressed the waveform and still need to inspect a file larger than 200 MB, set `CHIPJUDGE_MAX_WAVE_BYTES` (integer bytes, hard cap `2_000_000_000` / 2 GB):

```bash
# Linux / macOS
CHIPJUDGE_MAX_WAVE_BYTES=500000000 chipjudge check-protocol --waveform big.fst --config protocol.json
```

```powershell
# Windows PowerShell
$env:CHIPJUDGE_MAX_WAVE_BYTES = "500000000"
chipjudge check-protocol --waveform big.fst --config protocol.json
```

Invalid values (`<= 0`, non-numeric, or `> 2_000_000_000`) fail closed with `ABSTAIN`.

---

## 5. Status of Optional Rust `pywellen` Backend

In `v0.9.5`, ChipJudge keeps its pure-Python core **zero-dependency** and optimizes the built-in VCD loader loop while keeping strict corruption and `$dumpoff` validation.

An optional Rust-backed `pywellen` reader is intentionally **deferred**: as of `pywellen 0.25.7`, PyPI distributes source tarballs (`tar.gz`) without prebuilt Windows wheels, requiring a local Rust/Cargo toolchain. Once upstream ships prebuilt cross-platform wheels (Windows + Linux), it can be added cleanly as an optional extra (`chipjudge[fast]`) verified against the existing VCD/FST parity test suite.
