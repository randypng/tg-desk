"""Per-account session lock, so a long-running ``watch`` and one-shot commands can share one session.

A Telethon session file must never be used by two processes at once (Telegram can kill an auth key
that is used from two live connections, and the SQLite file would be contended). So every process
that opens an account's session first takes an exclusive ``flock`` on ``<sessions>/<account>.lock``.

``watch`` holds that lock all day. When another command (``send``, ``read``, ``login`` ...) wants the
account it drops a small marker file in ``<sessions>/<account>.yield.d/`` and waits for the lock.
The watcher sees the marker (it checks about once a second), disconnects, releases the lock, waits
until no fresh markers remain, then reconnects and catches up on anything it missed meanwhile
(Telethon ``catch_up``). The command therefore waits a second or two instead of failing.
"""

from __future__ import annotations

import asyncio
import fcntl
import os
import secrets
import time
from contextlib import asynccontextmanager
from pathlib import Path

from .config import Paths, ensure_private_dir

MARKER_MAX_AGE = 600.0  # a marker older than this (or from a dead pid) is ignored


def lock_path(paths: Paths, account: str) -> Path:
    return paths.sessions_dir / f"{account}.lock"


def yield_dir(paths: Paths, account: str) -> Path:
    return paths.sessions_dir / f"{account}.yield.d"


def _marker_alive(p: Path, now: float) -> bool:
    try:
        if now - p.stat().st_mtime > MARKER_MAX_AGE:
            return False
        pid = int(p.name.split("-", 1)[0])
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except (OSError, ValueError):
        return True if p.exists() else False


def pending_requests(paths: Paths, account: str, now: float = None) -> int:
    d = yield_dir(paths, account)
    now = time.time() if now is None else now
    try:
        names = list(d.iterdir())
    except OSError:
        return 0
    n = 0
    for p in names:
        if _marker_alive(p, now):
            n += 1
        else:
            try:
                p.unlink()
            except OSError:
                pass
    return n


def _try_lock(path: Path):
    fd = os.open(str(path), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return fd
    except OSError:
        os.close(fd)
        return None


def _release(fd) -> None:
    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


class AccountBusy(Exception):
    pass


@asynccontextmanager
async def account_lock(paths: Paths, account: str, timeout: float = 90.0, poll: float = 0.25):
    """Exclusive access to an account's session. Asks a running watcher to step aside."""
    ensure_private_dir(paths.sessions_dir)
    lp = lock_path(paths, account)
    fd = _try_lock(lp)
    marker = None
    if fd is None:
        d = ensure_private_dir(yield_dir(paths, account))
        marker = d / f"{os.getpid()}-{secrets.token_hex(4)}"
        marker.touch()
        deadline = time.monotonic() + timeout
        try:
            while fd is None:
                if time.monotonic() > deadline:
                    from .ops import OpError
                    raise OpError(f"account {account!r} is busy (session locked by another process); try again shortly", code=7)
                await asyncio.sleep(poll)
                fd = _try_lock(lp)
        except BaseException:
            marker.unlink(missing_ok=True)
            raise
        marker.unlink(missing_ok=True)
    try:
        yield
    finally:
        _release(fd)


class WatcherLock:
    """Held by ``watch``; can be dropped and retaken when a command asks for the session."""

    def __init__(self, paths: Paths, account: str):
        self.paths, self.account, self.fd = paths, account, None

    async def acquire(self, poll: float = 0.5) -> None:
        ensure_private_dir(self.paths.sessions_dir)
        lp = lock_path(self.paths, self.account)
        while True:
            if pending_requests(self.paths, self.account) == 0:
                fd = _try_lock(lp)
                if fd is not None:
                    self.fd = fd
                    return
            await asyncio.sleep(poll)

    def release(self) -> None:
        if self.fd is not None:
            _release(self.fd)
            self.fd = None

    def should_yield(self) -> bool:
        return pending_requests(self.paths, self.account) > 0
