"""Append one original CLI decision. The log is read-only between invocations."""
from contextlib import contextmanager
from datetime import datetime, timezone
import errno
import json
import os
from pathlib import Path
import stat
import time

if os.name == "nt":
    import msvcrt
else:
    import fcntl


@contextmanager
def _locked(path):
    # Serialize the read-only transition using an OS-level lock file so a killed
    # process cannot leave a permanently stuck directory lock behind.
    lock_path = path.with_name(path.name + ".lock")
    try:
        info = lock_path.lstat()
    except FileNotFoundError:
        info = None
    if info and getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise OSError("Unsafe audit lock path")
    if info and stat.S_ISDIR(info.st_mode):
        try:
            lock_path.rmdir()
        except OSError as exc:
            # Another writer may have replaced the stale directory with the lock file.
            if lock_path.is_dir():
                raise OSError(f"Cannot remove audit lock directory: {exc}") from exc
    elif info and (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1):
        raise OSError("Unsafe audit lock path")
    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(lock_path, flags, 0o600)
    deadline = time.monotonic() + 5
    acquired = False
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise OSError("Unsafe audit lock file")
        while True:
            try:
                if os.name == "nt":
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                else:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
                break
            except OSError as exc:
                if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                    raise
                if time.monotonic() >= deadline:
                    raise OSError("Audit log is busy")
                time.sleep(0.02)
        yield
    finally:
        if acquired:
            try:
                if os.name == "nt":
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
        os.close(fd)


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
