"""Cross-platform exclusive file locks for index and archive writers.

POSIX keeps the original ``fcntl.flock`` behaviour. Windows has no ``fcntl``,
so byte 0 of the lock file is locked with ``msvcrt.locking`` instead; the lock
stays held until it is released or the file handle is closed.
"""

from __future__ import annotations

import errno
import os
import time
from collections.abc import Iterator
from contextlib import contextmanager
from typing import BinaryIO

if os.name == "nt":
    import msvcrt
else:
    import fcntl

_WINDOWS_RETRY_SECONDS = 0.05


@contextmanager
def locked(handle: BinaryIO) -> Iterator[None]:
    """Hold an exclusive advisory lock on ``handle`` for the block."""
    if os.name == "nt":
        _acquire_windows(handle)
        try:
            yield
        finally:
            _release_windows(handle)
    else:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def _acquire_windows(handle: BinaryIO) -> None:
    # ``msvcrt.locking`` locks a byte range starting at the current position.
    # Byte 0 works even for an empty file because LockFile allows locking past
    # EOF. Retry non-blocking attempts instead of ``LK_LOCK``, which gives up
    # after ten seconds and raises.
    handle.seek(0)
    while True:
        try:
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            return
        except OSError as exc:
            if exc.errno not in {errno.EACCES, errno.EDEADLK}:
                raise
            time.sleep(_WINDOWS_RETRY_SECONDS)


def _release_windows(handle: BinaryIO) -> None:
    handle.seek(0)
    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
