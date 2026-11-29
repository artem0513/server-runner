"""The lock every job holds while it drives the shared browser.

The systemd units take the same file with flock(1), so a job started by hand
waits for a scheduled one and the other way round.
"""

import contextlib
import os
import sys
import tempfile
import time
from pathlib import Path

# The file the units already pass to flock(1); /run/lock exists only on Linux.
BROWSER_LOCK = (Path("/run/lock/linkedin-browser.lock") if sys.platform != "win32"
                else Path(tempfile.gettempdir()) / "linkedin-browser.lock")
# How long the units wait for the browser (flock -w 1800); the code waits the same.
LOCK_WAIT_SECONDS = 1800.0
LOCK_POLL_SECONDS = 1.0


class BrowserBusy(RuntimeError):
    pass


if sys.platform == "win32":
    import msvcrt

    def _try_lock(descriptor: int) -> bool:
        try:
            msvcrt.locking(descriptor, msvcrt.LK_NBLCK, 1)
            return True
        except OSError:
            return False

    def _unlock(descriptor: int) -> None:
        os.lseek(descriptor, 0, os.SEEK_SET)
        msvcrt.locking(descriptor, msvcrt.LK_UNLCK, 1)

    _OPEN_FLAGS = os.O_RDWR | os.O_CREAT
else:
    import fcntl

    def _try_lock(descriptor: int) -> bool:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            return False

    def _unlock(descriptor: int) -> None:
        fcntl.flock(descriptor, fcntl.LOCK_UN)

    # flock(1) creates the file world-writable; reading is enough to lock it.
    _OPEN_FLAGS = os.O_RDONLY | os.O_CREAT


@contextlib.contextmanager
def browser_lock(path: Path | str = BROWSER_LOCK, timeout: float = LOCK_WAIT_SECONDS,
                 interval: float = LOCK_POLL_SECONDS):
    """Hold the browser lock for the block; raise BrowserBusy after waiting `timeout` seconds."""
    descriptor = os.open(path, _OPEN_FLAGS, 0o666)
    try:
        deadline = time.monotonic() + timeout
        while not _try_lock(descriptor):
            if time.monotonic() >= deadline:
                raise BrowserBusy(f"another job has held the browser for {timeout:.0f} s")
            time.sleep(interval)
        try:
            yield
        finally:
            _unlock(descriptor)
    finally:
        os.close(descriptor)
