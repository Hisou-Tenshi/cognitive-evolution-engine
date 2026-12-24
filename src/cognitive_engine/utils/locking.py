"""POSIX exclusive file lock using fcntl.flock (non-blocking with bounded wait)."""

from __future__ import annotations

import fcntl
import os
import time
from types import TracebackType

from cognitive_engine.core.errors import LockAcquisitionError


class FileLock:
    def __init__(self, path: str | os.PathLike[str], timeout_seconds: float = 0.0) -> None:
        self.path = os.fspath(path)
        self.timeout_seconds = max(0.0, float(timeout_seconds))
        self._fd: int | None = None

    def __enter__(self) -> FileLock:
        os.makedirs(os.path.dirname(os.path.abspath(self.path)), exist_ok=True)
        fd = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600)
        deadline = time.monotonic() + self.timeout_seconds
        try:
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    self._fd = fd
                    return self
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise LockAcquisitionError(
                            f"Could not acquire exclusive lock within {self.timeout_seconds}s"
                        ) from None
                    time.sleep(0.05)
        except BaseException:
            os.close(fd)
            raise

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        if self._fd is not None:
            fcntl.flock(self._fd, fcntl.LOCK_UN)
            os.close(self._fd)
            self._fd = None
