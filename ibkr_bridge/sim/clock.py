"""The simulated clock.

Inside `with Clock(start, folder):` the whole process reads the simulated time, and a wait moves it forward instead of
taking real time. The code compares the age of its state files with the clock, so files written in `folder` get the
simulated time too.
"""
from __future__ import annotations

import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock


def real_time() -> float:
    """The computer's own time, also while a simulated clock is on."""
    from time_machine import escape_hatch
    return escape_hatch.time.time() if escape_hatch.is_travelling() else time.time()


class Clock:
    def __init__(self, start: datetime, folder: Path | None = None):
        if start.tzinfo is None:
            raise ValueError("the start needs a time zone")
        self.start, self.folder = start, Path(folder) if folder else None
        self._stamped: dict[str, int] = {}
        self._undo: list = []

    def __enter__(self) -> "Clock":
        import time_machine
        travel = time_machine.travel(self.start, tick=False)
        self._traveller = travel.start()
        self._undo = [travel.stop]
        for name, fn in (("sleep", self.advance), ("monotonic", lambda: self.now().timestamp())):
            p = mock.patch.object(time, name, fn)
            p.start()
            self._undo.append(p.stop)
        return self

    def __exit__(self, *_) -> None:
        self.stamp()
        for undo in reversed(self._undo):
            undo()

    def now(self) -> datetime:
        return datetime.now(timezone.utc)

    def advance(self, seconds: float) -> None:
        self.stamp()
        if seconds > 0:
            self._traveller.shift(timedelta(seconds=seconds))

    def move_to(self, at: datetime) -> None:
        self.advance((at - self.now()).total_seconds())

    def stamp(self) -> None:
        """Give the files that changed since the last step the simulated time."""
        if not self.folder:
            return
        ns = int(self.now().timestamp() * 1e9)
        for root, _, names in os.walk(self.folder):
            for name in names:
                p = os.path.join(root, name)
                try:
                    if os.stat(p).st_mtime_ns != self._stamped.get(p):
                        os.utime(p, ns=(ns, ns))
                        self._stamped[p] = os.stat(p).st_mtime_ns
                except FileNotFoundError:                # a temporary file that was renamed meanwhile
                    pass
