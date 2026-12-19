"""Cross-platform exclusive file locking.

POSIX uses ``fcntl.flock``; Windows uses ``msvcrt.locking`` with a
non-blocking retry loop so both platforms expose the same context manager.
Imports are conditional so importing this module never fails on either OS.
"""

from __future__ import annotations

import errno
import os
import time
from contextlib import contextmanager
from typing import BinaryIO, Iterator

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None

try:
    import msvcrt
except ImportError:  # pragma: no cover - POSIX
    msvcrt = None

_RETRY_ERRNOS = (errno.EACCES, errno.EDEADLK, errno.EAGAIN, errno.EWOULDBLOCK)
_RETRY_WINERRORS = (33, 36)


@contextmanager
def exclusive_file_lock(handle: BinaryIO, *, timeout: float = 60.0) -> Iterator[None]:
    """Hold an exclusive lock on an open binary file handle.

    Raises :class:`TimeoutError` when another process holds the lock for longer
    than ``timeout`` seconds (Windows backend only; ``fcntl.flock`` blocks).
    """
    if fcntl is not None:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        return

    if msvcrt is None:
        raise RuntimeError("No supported file locking backend available")

    # msvcrt.locking() requires at least one byte to exist in the locked range.
    handle.seek(0, os.SEEK_END)
    if handle.tell() == 0:
        handle.write(b"\0")
        handle.flush()

    deadline = time.monotonic() + timeout
    while True:
        handle.seek(0)
        try:
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            break
        except OSError as exc:
            if (
                exc.errno in _RETRY_ERRNOS
                or getattr(exc, "winerror", None) in _RETRY_WINERRORS
            ):
                if time.monotonic() >= deadline:
                    raise TimeoutError("Timed out waiting for file lock") from exc
                time.sleep(0.02)
                continue
            raise

    try:
        yield
    finally:
        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
