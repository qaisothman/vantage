"""The watcher's jobs: what runs at what time.

A job is `python -m ibkr_bridge <command>` in a process of its own, so a slow data source never holds up an order.

  ONCE      once a day, or once per slot, inside a window. A marker file remembers it, also across a restart.
  REPEAT    every few minutes inside a window.
  waiting   started by the work itself: queued alerts, orders on the desk, a decision round, orders to review.

A repeating or waiting job never runs twice at the same time. All windows are New York time, on trading days unless a row
says otherwise. jobhealth.py checks from outside that the jobs ran.
"""
from __future__ import annotations

import subprocess
import sys
import time as _time
from dataclasses import dataclass, field
from datetime import datetime, time
from pathlib import Path

from .store import ET

MON, SAT = 0, 5
SHADOW_EVERY_S = 600                      # the one decider's shadow answers (decide.py)
CLAUDE_EVERY_S = 60                       # how often to look for an order that needs a review


@dataclass(frozen=True)
class Once:
    args: tuple[str, ...]
    folder: str                           # its markers and its run.log, in the state folder
    mark: str                             # marker file: <mark>-<day>[-<slot>]
    slots: dict[str, tuple[time, time]]   # slot name -> window; "" = the only one
    weekday: int | None = None
    live_only: bool = False
    extra: dict[str, tuple[str, ...]] = field(default_factory=dict)      # slot -> more arguments


@dataclass(frozen=True)
class Repeat:
    args: tuple[str, ...]
    folder: str
    every_s: int
    window: tuple[time, time]


ONCE = (
    Once(("events",), "events", "run", {"am": (time(8, 15), time(9, 30)), "mid": (time(12, 30), time(13, 30)),
                                        "pm": (time(16, 30), time(18, 0))}, extra={"am": ("--alert",)}),
    Once(("indicators",), "indicators", "run", {"am": (time(9, 10), time(9, 40)), "pm": (time(16, 50), time(17, 40))}),
    # what each real account may trade: a permission added at IBKR counts from the same day
    Once(("caps",), "caps", "run", {"am": (time(9, 0), time(9, 25)), "pm": (time(16, 30), time(17, 0))}, live_only=True),
    # every real stop against its position; the long windows catch up after a restart
    Once(("stopaudit",), "stopaudit", "done", {"am": (time(9, 50), time(11, 30)), "pm": (time(15, 35), time(15, 50))}),
    Once(("drill",), "drill", "done", {"": (time(9, 35), time(10, 30))}, weekday=MON),
    Once(("tradecheck", "grade"), "tradechecks", "graded", {"": (time(16, 40), time(19, 0))}),
    # after the end-of-day scorecard: the week by part, and the records Claude reads about its own calls
    Once(("nightly",), "learned", "started", {"": (time(16, 55), time(19, 30))}),
)

REPEAT = (
    Repeat(("pulse",), "pulse", 180, (time(8, 30), time(16, 20))),
    Repeat(("newsfeed",), "news", 900, (time(7, 0), time(20, 0))),
)

BRIEF = {"am": (time(7, 15), time(8, 30)), "pm": (time(16, 45), time(18, 0))}
WEEKLY = (time(10, 0), time(12, 0))                                     # Saturday
OVERNIGHT_S, OVERNIGHT_REGULAR_S = 300, 600


def _in(window: tuple[time, time], t: time) -> bool:
    return window[0] <= t <= window[1]


def slot_of(slots: dict[str, tuple[time, time]], t: time) -> str | None:
    return next((s for s, w in slots.items() if _in(w, t)), None)


def analysis_slot(t: time) -> str | None:
    """The technical read: before the open, every half hour of the session, after the close."""
    if time(8, 45) <= t < time(9, 30):
        return "pre"
    if time(9, 45) <= t <= time(15, 50):
        return f"{t.hour}-{t.minute // 30}"
    return "close" if time(16, 25) <= t <= time(17, 30) else None


def _spawn(args: list[str], log: Path):
    log.parent.mkdir(parents=True, exist_ok=True)
    with open(log, "a") as out:           # the child keeps its own copy of the handle
        return subprocess.Popen([sys.executable, "-m", "ibkr_bridge", *args], stdout=out, stderr=subprocess.STDOUT,
                                cwd=str(Path(__file__).resolve().parent.parent))


class Jobs:
    """The watcher holds one of these and calls tick() on every pass."""

    def __init__(self, cfg, store, live: bool = False, log=print, spawn=_spawn, clock=_time.time):
        self.cfg, self.store, self.live, self.log = cfg, store, live, log
        self.state = Path(cfg.state_path)
        self._spawn, self._clock = spawn, clock
        self._running: dict[str, object] = {}
        self._last: dict[str, float] = {}
        self._analysis = ""

    # ---- starting
    def busy(self, name: str) -> bool:
        p = self._running.get(name)
        return p is not None and p.poll() is None

    def start(self, name: str, args, folder: str):
        self._running[name] = self._spawn(list(args), self.state / folder / "run.log")
        self._last[name] = self._clock()

    def _due(self, name: str, every_s: float) -> bool:
        return not self.busy(name) and self._clock() - self._last.get(name, float("-inf")) >= every_s

    def _first(self, folder: str, name: str, text: str = "started") -> bool:
        """True once per marker."""
        mark = self.state / folder / name
        if mark.exists():
            return False
        mark.parent.mkdir(parents=True, exist_ok=True)
        mark.write_text(text)
        return True

    # ---- the pass
    def tick(self, now: datetime, bridge=None):
        """Starts everything that is due. One job that can't start never keeps the others from running."""
        et = now.astimezone(ET)
        for name, step in (("agentic", self._agentic), ("round", self._round), ("desk", self._desk),
                           ("decide", self._decide), ("daily jobs", self._once), ("repeating jobs", self._repeat),
                           ("overnight", self._overnight), ("analysis", self._analyse),
                           ("claude preflight", self._preflight), ("claude", self._claude)):
            try:
                step(now, et, bridge)
            except Exception as e:  # noqa: BLE001
                self.log(f"{name} skipped: {e!r}")

    def _trading_day(self, et: datetime) -> bool:
        from .mcal import is_trading_day
        return is_trading_day(et)

    def _once(self, now, et, bridge):
        if not self._trading_day(et):
            return
        for j in ONCE:
            slot = slot_of(j.slots, et.time())
            if slot is None or (j.live_only and not self.live) or (j.weekday is not None and et.weekday() != j.weekday):
                continue
            if self._first(j.folder, "-".join(x for x in (j.mark, et.date().isoformat(), slot) if x)):
                self.start(j.args[0], j.args + j.extra.get(slot, ()), j.folder)
                self.log(f"{' '.join(j.args)} started")

    def _repeat(self, now, et, bridge):
        if not self._trading_day(et):
            return
        for j in REPEAT:
            if _in(j.window, et.time()) and self._due(j.args[0], j.every_s):
                self.start(j.args[0], j.args, j.folder)

    def _overnight(self, now, et, bridge):
        """Futures, Asia, Europe and the held positions, around the clock except from Friday 20:00 to Sunday 18:00."""
        from .overnight import session
        sess = session(now)
        every = OVERNIGHT_REGULAR_S if sess == "regular" else OVERNIGHT_S
        if self.cfg.overnight.enabled and sess != "closed" and self._due("overnight", every):
            self.start("overnight", ["overnight"], "overnight")

    def _analyse(self, now, et, bridge):
        slot = analysis_slot(et.time()) if self._trading_day(et) else None
        key = f"{et.date()}-{slot}"
        if slot and key != self._analysis and not self.busy("analysis"):
            self._analysis = key
            self.start("analysis", ["analysis"], "analysis")

    # ---- work that waits
    def _agentic(self, now, et, bridge):
        """Queued alerts: Claude looks and acts, one push per decision. Around the clock."""
        from .agentic import ready
        if not self.busy("agentic") and ready(self.state):
            self.start("agentic", ["agentic"], "agentic")

    def _round(self, now, et, bridge):
        """The decision rounds: the strongest model decides every holding."""
        from . import rounds
        slot = None if self.busy("round") else rounds.due(self.state, now)
        if slot:
            rounds.start(self.state, slot, now)
            self.start("round", ["round", "--slot", slot], "rounds")

    def _desk(self, now, et, bridge):
        """Orders that wait for Claude, decided together."""
        from . import desk
        if bridge is not None:
            desk.release_stale(bridge, now, log=self.log)
        if not self.busy("desk") and desk.ready(self.store, self.state, now):
            self.start("desk", ["desk"], "desk")

    def _decide(self, now, et, bridge):
        from .decide import ready
        if self._due("decide", SHADOW_EVERY_S) and ready(self.cfg, now):
            self.start("decide", ["decide", "shadow"], "decide")

    def _preflight(self, now, et, bridge):
        """Can Claude be reached? One small call before the open, repeated while the last one failed."""
        from .ai import preflight_due
        if self.cfg.ai.enabled and self._trading_day(et) and not self.busy("preflight") and preflight_due(self.state, et):
            self.start("preflight", ["ai", "preflight"], "ai")

    def _claude(self, now, et, bridge):
        """The briefs, the weekly evaluation and the reviews of waiting real orders: one at a time."""
        from .ai import can_run
        if not (self.cfg.ai.enabled and self._due("claude", CLAUDE_EVERY_S)):
            return
        self._last["claude"] = self._clock()
        if not can_run(self.cfg):
            return
        job = self._claude_job(et)
        if job:
            self.start("claude", ["ai", *job], "ai")
            self.log(f"claude {' '.join(job)} started")

    def _claude_job(self, et: datetime) -> list[str] | None:
        from .ai import _load, pm_brief_needed, resting, review_todo
        day = et.date().isoformat()
        slot = slot_of(BRIEF, et.time()) if self._trading_day(et) else None
        if slot and not (self.state / "ai" / f"brief-{day}-{slot}").exists():
            if slot == "am" or pm_brief_needed(self.cfg, et.date()):
                self._first("ai", f"brief-{day}-{slot}")
                return ["brief", slot]
            self._first("ai", f"brief-{day}-{slot}", "skipped: quiet day")
        if et.weekday() == SAT and _in(WEEKLY, et.time()) and self._first("ai", f"weekly-{day}"):
            return ["weekly"]
        reviewed = _load(self.state / "ai" / "reviews.json", {})
        if not resting(self.state) and review_todo(self.state, self.store, reviewed):
            return ["review"]
        return None
