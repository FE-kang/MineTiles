"""Inter-process lock for catalog, release, and run state mutations."""

from __future__ import annotations

import fcntl
import os
import time
from pathlib import Path

from .errors import LockTimeoutError


class FileLock:
    def __init__(self, path: Path, timeout_seconds: float = 0):
        self.path = Path(path)
        self.timeout_seconds = timeout_seconds
        self._fd: int | None = None

    def __enter__(self) -> "FileLock":
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o644)
        deadline = time.monotonic() + self.timeout_seconds
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError as exc:
                if self.timeout_seconds == 0 or time.monotonic() >= deadline:
                    os.close(fd)
                    raise LockTimeoutError(
                        f"Another MineTiles process holds {self.path}; retry later"
                    ) from exc
                time.sleep(0.1)
        os.ftruncate(fd, 0)
        os.write(fd, f"pid={os.getpid()}\n".encode("ascii"))
        os.fsync(fd)
        self._fd = fd
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        if self._fd is not None:
            try:
                fcntl.flock(self._fd, fcntl.LOCK_UN)
            finally:
                os.close(self._fd)
                self._fd = None
