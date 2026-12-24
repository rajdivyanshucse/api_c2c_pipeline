"""Thread-safe and process-safe mutex lock for MS Word COM / docx2pdf operations."""

from __future__ import annotations

from contextlib import contextmanager
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
from typing import Iterator

BASE_DIR = Path(__file__).resolve().parent
SCRATCH_DIR = BASE_DIR / "scratch"
LOCK_FILE = SCRATCH_DIR / ".word_com.lock"

_THREAD_LOCK = threading.Lock()


def kill_hung_word_instances() -> None:
    """Terminate hung Microsoft Word instances on Windows (no-op elsewhere)."""
    if sys.platform != "win32":
        return
    try:
        subprocess.run(
            ["taskkill", "/f", "/im", "winword.exe"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=10,
            check=False,
        )
    except Exception:
        pass


def _try_remove_stale_lock(lock_path: Path, stale_seconds: float) -> None:
    try:
        if not lock_path.exists():
            return
        age = time.time() - lock_path.stat().st_mtime
        if age > stale_seconds:
            lock_path.unlink(missing_ok=True)
    except OSError:
        pass


@contextmanager
def word_com_lock(
    timeout: float = 120.0,
    poll_interval: float = 0.25,
    stale_seconds: float = 180.0,
    lock_path: Path = LOCK_FILE,
) -> Iterator[None]:
    """Acquire an in-process thread lock and cross-process file lock for Word COM."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    acquired_thread = _THREAD_LOCK.acquire(timeout=timeout)
    if not acquired_thread:
        raise TimeoutError(f"Timed out waiting for in-process Word COM lock after {timeout}s.")

    fd: int | None = None
    deadline = time.monotonic() + timeout
    try:
        while True:
            _try_remove_stale_lock(lock_path, stale_seconds)
            try:
                fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.write(fd, f"{os.getpid()}:{time.time()}".encode("utf-8"))
                os.close(fd)
                fd = None
                break
            except FileExistsError:
                if time.monotonic() >= deadline:
                    raise TimeoutError(
                        f"Timed out waiting for file Word COM lock '{lock_path}' after {timeout}s."
                    )
                time.sleep(poll_interval)
        yield
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            lock_path.unlink(missing_ok=True)
        except OSError:
            pass
        _THREAD_LOCK.release()
