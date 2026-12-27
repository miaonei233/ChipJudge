"""Append one original CLI decision. The log is read-only between invocations."""
from contextlib import contextmanager
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import stat
import time


@contextmanager
def _locked(path):
    # Serialize the read-only transition across cooperating CLI processes.
    lock = path.with_name(path.name + ".lock")
    deadline = time.monotonic() + 5
    while True:
        try:
            lock.mkdir(mode=0o700)
            break
        except FileExistsError:
            if time.monotonic() >= deadline:
                raise OSError("Audit log is busy")
            time.sleep(0.02)
    try:
        yield
    finally:
        lock.rmdir()


def record(command, digest, result):
    default = Path.home() / ".chipjudge" / "audit.jsonl"
    path = Path(os.environ.get("CHIPJUDGE_AUDIT_LOG", default))
    row = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "command": command,
        "patch_sha256": digest,
        **result.as_dict(),
    }
    data = (json.dumps(row, ensure_ascii=True, separators=(",", ":")) + "\n").encode()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with _locked(path):
        flags = os.O_APPEND | os.O_WRONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
        try:
            info = path.lstat()
        except FileNotFoundError:
            flags |= os.O_CREAT | os.O_EXCL
        else:
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise OSError("Unsafe audit path")
            if info.st_size:
                with path.open("rb") as old:
                    if not old.read(32).startswith(b'{"timestamp":"'):
                        raise OSError("Not a ChipJudge audit log")
                    old.seek(-1, os.SEEK_END)
                    if old.read(1) != b"\n":
                        raise OSError("Incomplete audit record")
            path.chmod(0o600)
        try:
            with os.fdopen(os.open(path, flags, 0o600), "ab", buffering=0) as handle:
                if handle.write(data) != len(data):
                    raise OSError("Incomplete audit append")
                os.fsync(handle.fileno())
        finally:
            if path.is_file() and not path.is_symlink():
                path.chmod(0o400)
