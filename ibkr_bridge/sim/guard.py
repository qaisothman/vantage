"""What a simulated run can't do: reach a network, start another program, read your settings or use a real account.

The interpreter reports each connection and each new program before it happens (`sys.addaudithook`). While a guard is
on, the answer is an error. This holds for every library that uses Python's sockets, so a stand-in that is missing
gives an error and not a real request. A child process would start without the stand-ins, so none can start.

With `claude=True` one address stays open: api.anthropic.com on port 443.
"""
from __future__ import annotations

import os
import socket
import sys
from pathlib import Path
from unittest import mock

CLAUDE = "api.anthropic.com"
NETWORK = ("socket.connect", "socket.getaddrinfo", "socket.gethostbyname", "socket.gethostbyaddr", "socket.sendto",
           "socket.sendmsg")
PROGRAMS = ("subprocess.Popen", "os.system", "os.exec", "os.posix_spawn", "os.fork", "os.forkpty")
KEEP = ("PATH", "LANG", "LC_ALL", "LC_CTYPE", "TERM", "TMPDIR", "TZ")      # every other variable is hidden
ACCOUNT = "SIM"                                                            # no IBKR account id starts with this

_active: "Guard | None" = None
_hooked = False


class Blocked(OSError):
    pass


class RealAccount(RuntimeError):
    pass


def _hook(event: str, args: tuple) -> None:
    g = _active
    if g is None or not (event in NETWORK or event in PROGRAMS):
        return
    if event == "socket.connect" and isinstance(args[1], tuple) and args[1][:2] in g.open:
        return
    what = event if event in PROGRAMS or not args else f"{event} {args[1] if event == 'socket.connect' else args[0]}"
    g.blocked.append(what)
    raise Blocked(f"the simulation blocked {what}")


class Guard:
    """`folder` becomes the home folder and holds the state. `blocked` lists what was stopped."""

    def __init__(self, folder: Path, claude: bool = False):
        self.folder, self.claude = Path(folder), claude
        self.blocked: list[str] = []
        self.open: set[tuple] = set()
        self._undo: list = []

    def __enter__(self) -> "Guard":
        global _active, _hooked
        if _active is not None:
            raise RuntimeError("a guard is already on")
        env = {k: v for k, v in os.environ.items() if k in KEEP}
        env.update(HOME=str(self.folder), VANTAGE_STATE=str(self.folder / "state"), ANTHROPIC_API_KEY="scripted")
        patches = [mock.patch.dict(os.environ, env, clear=True)]
        if self.claude:
            env["ANTHROPIC_API_KEY"] = os.environ.get("ANTHROPIC_API_KEY", "")
            if not env["ANTHROPIC_API_KEY"].strip():
                raise RuntimeError("ANTHROPIC_API_KEY is not set")
            patches = [mock.patch.dict(os.environ, env, clear=True)]
            found = socket.getaddrinfo(CLAUDE, 443, type=socket.SOCK_STREAM)     # asked once, before the guard is on
            self.open = {row[4][:2] for row in found}
            ask = socket.getaddrinfo
            patches.append(mock.patch.object(socket, "getaddrinfo", lambda host, port, *a, **k:
                                             found if (host, port) == (CLAUDE, 443) else ask(host, port, *a, **k)))
        try:                                              # this library has its own network code
            from curl_cffi import requests as curl
            patches += [mock.patch.object(c, "request", self._curl) for c in (curl.Session, curl.AsyncSession)]
        except ImportError:
            pass
        for p in patches:
            p.start()
            self._undo.append(p.stop)
        if not _hooked:                                   # a hook can't be removed: one is enough
            sys.addaudithook(_hook)
            _hooked = True
        _active = self
        return self

    def __exit__(self, *_) -> None:
        global _active
        _active = None
        while self._undo:
            self._undo.pop()()

    def _curl(self, method, url, *a, **k):
        self.blocked.append(f"curl {method} {url}")
        raise Blocked(f"the simulation blocked {method} {url}")


def lock_account(cfg) -> None:
    """Refuse to start when a setting names an account that is not simulated, or when IBKR is not the simulated one."""
    import ib_async
    if _active is None:
        raise RuntimeError("the guard is off")
    for account in [cfg.live.account, *cfg.live.roles.values()]:
        if not str(account or "").startswith(ACCOUNT):
            raise RealAccount("the simulation runs only with an account id that starts with SIM")
    if not getattr(ib_async.IB, "simulated", False):
        raise RealAccount("the IBKR connection is not the simulated one")
