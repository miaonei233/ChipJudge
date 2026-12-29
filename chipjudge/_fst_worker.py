"""Contain fstapi's native exit() calls outside the checker and CLI audit process."""
from decimal import Decimal
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

from .waveform import _checked_path, has_pylibfst


_NS_FIELDS = ("time_ns", "start_ns", "end_ns", "period_ns", "high_ns", "low_ns", "tolerance_ns")


def _request_fst(path, request):
    path = _checked_path(path)
    if not has_pylibfst():
        raise RuntimeError("pylibfst is not installed in the current Python environment")
    data = json.dumps(dict(request, path=str(path.resolve())), allow_nan=False).encode()
    with TemporaryDirectory(prefix="chipjudge_read_") as scratch:
        env = dict(os.environ, TMP=scratch, TEMP=scratch, TMPDIR=scratch)
        # Use the same source tree when the caller runs from a checkout.
        root = str(Path(__file__).resolve().parent.parent)
        env["PYTHONPATH"] = os.pathsep.join(filter(None, (root, env.get("PYTHONPATH"))))
        proc = subprocess.run(
            [sys.executable, "-B", "-m", "chipjudge._fst_worker"], cwd=scratch,
            env=env, input=data, capture_output=True,
        )
    if proc.returncode:
        detail = proc.stderr.decode(errors="replace").strip().splitlines()
        reason = detail[-1][:200] if detail else "no result"
        raise RuntimeError(f"FST reader exited {proc.returncode}: {reason}")
    return json.loads(proc.stdout)


def read_stimulus_fst(path, signals, start_ns, end_ns):
    reply = _request_fst(path, {"stimulus_extract": signals,
                                "start_ns": str(start_ns), "end_ns": str(end_ns)})
    if not isinstance(reply, dict) or set(reply) != set(signals):
        raise ValueError("Invalid FST stimulus result")
    return {sig: (initial, [(Decimal(t), value) for t, value in changes])
            for sig, (initial, changes) in reply.items()}


def run_fst(path, *, observations=None, **request):
    from .checks import Result, Status

    # The parent has validated the sample schema. Preserve sub-tick precision.
    if "samples" in request:
        request["samples"] = [{k: str(v) if k in _NS_FIELDS else v for k, v in item.items()}
                              for item in request["samples"]]
    if observations is not None:
        request["collect"] = True
    reply = _request_fst(path, request)
    if observations is not None:
        if not isinstance(reply, list) or len(reply) != 5:
            raise ValueError("Missing FST observations")
        records = reply.pop()
        if not isinstance(records, list) or any(
                not isinstance(r, dict) or type(r.get("index")) is not int
                or not 0 <= r["index"] < len(request["samples"]) for r in records):
            raise ValueError("Invalid FST observations")
    if (not isinstance(reply, list) or len(reply) != 4 or not isinstance(reply[1], str)
            or (reply[0] == "PASS") != (reply[1] == "")):
        raise ValueError("Invalid FST reader result")
    status, reason, counts, uncertain = reply
    if "protocol_config" in request:
        from .protocol import COUNT_KEYS
        expected = set(COUNT_KEYS)
    else:
        expected = set(request.get("config", {}).get("required", []))
    if (not isinstance(uncertain, list) or any(not isinstance(k, str) for k in uncertain)
            or (counts is None and uncertain)
            or (counts is not None and (
                not isinstance(counts, dict) or set(counts) != expected
                or any(type(n) is not int or n < 0 for n in counts.values())
                or not set(uncertain).issubset(counts)))):
        raise ValueError("Invalid FST coverage counts")
    result = Result(Status(status), reason, counts=counts, uncertain_counts=tuple(uncertain))
    if observations is not None:
        observations.extend(records)
    return result


if __name__ == "__main__":
    from .checks import _check_samples
    from .coverage import _check_coverage

    job = json.load(sys.stdin.buffer)
    if "stimulus_extract" in job:
        from .stimulus import _extract
        traces = _extract(job["path"], job["stimulus_extract"],
                          Decimal(job["start_ns"]), Decimal(job["end_ns"]))
        print(json.dumps(traces, default=str))
        sys.exit(0)

    records = [] if job.get("collect") else None
    if "samples" in job:
        for item in job["samples"]:
            for key in _NS_FIELDS:
                if key in item:
                    item[key] = Decimal(item[key])
        result = _check_samples(job["path"], job["samples"], isolate=False,
                                observations=records, period_probe=job.get("period_probe"),
                                exact=job.get("exact", False))
    elif "protocol_config" in job:
        from .protocol import _check_protocol
        result = _check_protocol(job["path"], job["protocol_config"], isolate=False)
    else:
        result = _check_coverage(job["path"], job["config"], job["hits"], isolate=False)
    reply = [result.status.value, result.reason, result.counts, result.uncertain_counts]
    if records is not None:
        reply.append(records)
    print(json.dumps(reply))
