"""Cross-process locks: flock on files under .state/locks.

Three uses:
  - protect ownership: the protect process holds `protect.lock` for its whole life; the watcher runs the
    protection jobs itself only when it can take that lock (protect dead or not deployed). The kernel drops a
    flock when its process dies, so a crashed protect hands protection back to the watcher on the next loop,
    with no stale state.
  - the shared IBKR order client: the watcher and protect both connect as the configured client id (IBKR only
    lets the client id that PLACED an order modify or cancel it). One connection at a time, across processes.
  - one approval at a time per proposal: two processes can't send the same order twice.

Locks are reentrant inside one process (a nested take of the same lock just counts).
The containers share one host kernel and the bind-mounted .state, so flock works across them.
"""
from __future__ import annotations

import fcntl
import hashlib
import os
import time
from pathlib import Path

_HELD: dict[str, list] = {}          # path -> [fd, count]


def _path(state, name: str) -> Path:
    p = Path(state) / "locks" / name
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


def acquire(path, wait: float = 0.0, poll: float = 0.2, note: str = "") -> str | None:
    """Take the lock; wait up to `wait` seconds. -> token (release it) or None when someone else holds it."""
    key = str(path)
    if key in _HELD:
        _HELD[key][1] += 1
        return key
    Path(key).parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(key, os.O_RDWR | os.O_CREAT, 0o644)
    deadline = time.monotonic() + max(0.0, wait)
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            break
        except BlockingIOError:
            if time.monotonic() >= deadline:
                os.close(fd)
                return None
            time.sleep(poll)
    _HELD[key] = [fd, 1]
    try:
        os.ftruncate(fd, 0)
        os.write(fd, f"{os.getpid()} {int(time.time())} {note}\n".encode())
    except OSError:
        pass
    return key


def release(token: str | None):
    if not token or token not in _HELD:
        return
    _HELD[token][1] -= 1
    if _HELD[token][1] > 0:
        return
    fd = _HELD.pop(token)[0]
    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def release_all(token: str | None):
    """Drop the lock completely, however many times this process took it."""
    if token and token in _HELD:
        _HELD[token][1] = 1
    release(token)


def holder(path) -> str:
    """What the lock file says about its last holder ('pid unix-time note') — for the system check."""
    try:
        return Path(path).read_text().strip()
    except OSError:
        return ""


def held_here(path) -> bool:
    """True when this process holds the lock right now."""
    return str(path) in _HELD


def held_elsewhere(path) -> bool:
    """True when another process holds the lock right now (we don't take it)."""
    if str(path) in _HELD:
        return False
    tok = acquire(path, wait=0)
    if tok is None:
        return True
    release(tok)
    return False


# ---------------------------------------------------------------- named locks
def protect_lock(state) -> Path:
    return _path(state, "protect.lock")


def client_lock(state, port: int, client_id: int) -> Path:
    return _path(state, f"ibkr-{int(port)}-{int(client_id)}.lock")


def approve_lock(state, pid: str) -> Path:
    """64 stripes, so the folder never fills up with one file per proposal."""
    n = int(hashlib.sha1(str(pid).encode()).hexdigest(), 16) % 64
    return _path(state, f"approve-{n:02d}.lock")
