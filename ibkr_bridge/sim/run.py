"""python -m ibkr_bridge sim: one order from the plan to the end of the trade, three times.

  stop   the price falls through the stop: the stop sells at IBKR
  gap    the price jumps past the stop's limit: the stop can't fill, and the system asks you to sell
  no     you refuse the order: nothing is sent

The day is driven by the same loop as on the server (`protect.taps_pass` and `protect.fast_pass`). It starts the swing
desk at its slot, prepares the order, reads your decision and watches the stop. This file moves the clock and the price,
asks the question, and prints what happened.

With --app the questions go to the iPhone app instead (`app.py` is its server). The simulated clock stops while the app
waits for you.
"""
from __future__ import annotations

import errno
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
from contextlib import ExitStack
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest import mock

from . import app as phone
from . import claude, gateway, guard, pages, web, yahoo
from .clock import Clock
from .inbox import Inbox
from .market import ET, Market, feed

DAY, SEED, STEP_S = date(2026, 12, 22), 15, 15
START, GIVE_UP_AFTER = datetime(2026, 12, 22, 10, 14, tzinfo=ET), timedelta(minutes=40)
ACCOUNT, PAPER, CASH = "SIM000001", "DU1234567", 50_000
SYMBOLS = (claude.SYMBOL, "SPY", "QQQ", "IWM", "VIX", "VIX3M")
ENDINGS = {"stop": "the price falls through the stop", "gap": "the price jumps past the stop",
           "no": "you refuse the order"}
EXPECTED = {"stop": "the stop sold the shares", "gap": "the sale you approved closed the position",
            "no": "no order was sent"}
# what other jobs of the server write and the order rules read: file in the state folder -> what the rule loses
DATA = {"pulse/regime.json": "the market status (WAIT, SELLOFF or CRASH)", "events/doc.json": "the earnings calendar",
        "stopaudit/last.json": "the stop check's volatility (total risk of the account)",
        "evidence/cut.json": "strategy results (switching off a weak strategy)"}
MOVES = {"stop": "The price falls to the stop", "gap": "The price jumps past the stop"}      # the buttons in the app
# With the app, the day before counts too. At 17:15 the swing desk's last look of the day (16:30 to 17:10) is over.
EVENING = datetime(2026, 12, 21, 17, 15, tzinfo=ET)
PACE_S = 0.4                                       # with the app: real seconds for one step
TROUBLE = ("skipped", "failed", "error", "couldn't", "waiting:")


@dataclass
class World:
    """What a day starts with. A price is (yesterday's close, the price now)."""
    prices: dict[str, tuple[float, float]] = field(default_factory=lambda: {claude.SYMBOL: (480, 481)})
    positions: dict[str, tuple[float, float]] = field(default_factory=dict)        # symbol -> (shares, average cost)
    cash: float = CASH
    standing: dict = field(default_factory=dict)            # the rules the owner switched on (StandingConfig)
    ai: dict = field(default_factory=dict)                  # settings of AIConfig, such as the models
    runs: tuple[str, ...] = ("swingdesk", "desk")           # the modules of Claude that are on


class Day:
    """The stand-ins, connected to the real code. Everything is undone on exit.

    `answer(body, key, timeout)` takes the place of the request to Claude. With `real_claude` the network is open to
    Claude's address, and only to that one."""

    def __init__(self, folder: Path, real_claude: bool = False, start: datetime = START, world: World | None = None,
                 answer=None):
        self.folder, self.real_claude, self.start = Path(folder), real_claude, start
        self.world, self.answer = world or World(), answer
        self.symbols = tuple(dict.fromkeys((*self.world.prices, *SYMBOLS[1:])))
        self.jobs: list[list[str]] = []
        self.trouble: list[str] = []

    def __enter__(self) -> "Day":
        import ib_async

        from .. import ai, mcal, swingdesk, sysctl
        from ..broker import IBKRBroker
        from ..config import load_config
        from ..service import Bridge
        from ..store import Store
        settings = self.folder / "ibkr.json"
        settings.write_text(json.dumps({"state_dir": str(self.folder / "state"), "live": {
            "enabled": True, "sleeve_enabled": True, "account": ACCOUNT}, "standing": self.world.standing}))
        with ExitStack() as stack:
            self.guard = stack.enter_context(guard.Guard(self.folder, claude=self.real_claude))
            self.clock = stack.enter_context(Clock(self.start, self.folder))
            at = max("04:01", f"{self.start.astimezone(ET) + timedelta(minutes=1):%H:%M}")
            self.market = Market(SEED, DAY, self.clock.now, levels={s: was for s, (was, _) in self.world.prices.items()},
                                 script={s: [("04:00", was), (at, now)] for s, (was, now) in self.world.prices.items()})
            self.ibkr = gateway.Exchange({ACCOUNT: self.world.cash, PAPER: CASH}, {4001: ACCOUNT, 4002: PAPER},
                                         now=self.clock.now, on_sleep=self.clock.advance)
            self.ibkr.accounts[ACCOUNT].positions = {s: [float(n), float(c)] for s, (n, c) in self.world.positions.items()}
            answer = self.answer or (claude.real(ai._post) if self.real_claude else claude.scripted)
            for p in (mock.patch.object(ib_async, "IB", gateway.connection(self.ibkr)),
                      mock.patch.dict(sys.modules, {"yfinance": yahoo.module(self.market)}),
                      mock.patch.object(ai, "_post", answer),
                      mock.patch.object(swingdesk, "_spawn", lambda state, args, log=None: self.jobs.append(args) or True),
                      mock.patch.object(sys, "argv", ["vantage", "protectd"])):    # the process that owns the orders
                stack.enter_context(p)
            cfg = self.cfg = load_config(str(settings))
            for name, value in self.world.ai.items():
                setattr(cfg.ai, name, value)
            guard.lock_account(cfg)
            stack.callback(mcal.use_state, mcal._STATE)
            mcal.use_state(cfg.state_path)
            for name, module in sysctl.MODULES.items():
                if module["group"] == "claude" and name not in self.world.runs:
                    sysctl.set_switch(cfg.state_path, name, False, by="Owner", why="the simulation runs the swing desk")
            self.app = Inbox(cfg.state_path)
            self.bridge = Bridge(cfg, Store(cfg.state_path / "ibkr.db"), lambda ro: IBKRBroker(cfg, readonly=ro),
                                 lambda ro, account=None: IBKRBroker(cfg, readonly=ro, live=True, account=account))
            self.bridge.notify = lambda title, body, sym: self.app.alert(title, body, sym, "high", kind="orders",
                                                                         book="real", push=True)
            self.state, self.store = cfg.state_path, self.bridge.store
            stack.callback(self.bridge.store.db.close)
            self._stack = stack.pop_all()
        return self

    def __exit__(self, *exc):
        return self._stack.__exit__(*exc)

    def log(self, line) -> None:
        if any(w in str(line) for w in TROUBLE):
            self.trouble.append(f"{self.clock.now().astimezone(ET):%H:%M:%S} {line}")

    def step(self, seconds: float = STEP_S) -> None:
        """One turn of the server's loop, with the jobs it starts, and `seconds` on the clock."""
        from .. import protect, remote, swingdesk
        b, app = self.bridge, self.app
        feed(self.cfg.state_path, self.market, self.ibkr, self.symbols)
        remote.live_holdings(b, log=self.log, remote=app)
        protect.taps_pass(b, app, self.clock.now(), self.log)
        protect.fast_pass(b, app, self.clock.now(), self.log)
        while self.jobs:
            args = self.jobs.pop(0)
            if args[0] == "run":
                # the real model looks at one name: the price of the others is not steered
                one = dict(slot="quick", only=claude.SYMBOL) if self.real_claude else dict(slot=args[2])
                self.log(swingdesk.run_job(self.cfg, app, log=self.log, **one))
            elif args[0] == "fire":
                self.log(swingdesk.fire_job(self.cfg, b, app, args[2], log=self.log))
        remote.push(b, app)
        b.refresh()
        self.clock.advance(seconds)

    def plans(self) -> list[dict]:
        from .. import swingdesk
        return list(swingdesk.load(self.cfg.state_path)["plans"].values())

    def shares(self) -> float:
        return self.ibkr.held(ACCOUNT, claude.SYMBOL)


def outcome(day: Day) -> str:
    """What happened, read from the simulated IBKR."""
    if not day.ibkr.trades:
        return EXPECTED["no"]
    if day.shares():
        return f"you still hold {day.shares():g} shares"
    sale = next((t for t in day.ibkr.trades if t.order.action == "SELL" and t.orderStatus.status == "Filled"), None)
    if sale is None:
        return "the order did not fill"
    return EXPECTED["stop"] if sale.order.orderType == "STP LMT" else EXPECTED["gap"]


class Story:
    """Prints each new event of the day once."""

    def __init__(self, day: Day, say=print):
        self.day, self.say = day, say
        self.seen, self.cancelled = dict(plans=0, alerts=0, fills=0, answers=0), set()

    def tell(self, who: str, text: str) -> None:
        self.say(f"{self.day.clock.now().astimezone(ET):%H:%M:%S}  {who:<9} {text}")

    def news(self) -> None:
        day, seen, tell = self.day, self.seen, self.tell
        plans = day.plans()
        for p in plans[seen["plans"]:]:
            tell("Claude", f"{'' if day.real_claude else '(scripted) '}plan: buy {p['symbol']}, grade {p['grade']}, "
                 f"exit when a day closes under {p['wrongIf']['level']:g}")
        for a in [a for a in day.app.alerts[seen["alerts"]:] if a["rings"]]:
            tell("Phone", a["title"])
        for a in day.app.answers[seen["answers"]:]:
            tell("Vantage", {"submitted": "checked the order again and sent it", "rejected": "order refused by you"}.get(
                a["status"], f"{a['status']}: {a['message']}"))
        for t in day.ibkr.trades:
            if t.orderStatus.status in ("Cancelled", "Inactive") and t.order.orderId not in self.cancelled:
                self.cancelled.add(t.order.orderId)
                tell("IBKR", f"{t.order.action} {t.order.orderType} order cancelled")
        for f in day.ibkr.fills[seen["fills"]:]:
            e = f.execution
            tell("IBKR", f"{'bought' if e.side == 'BOT' else 'sold'} {e.shares:g} {f.contract.symbol} at {e.price:.2f}")
        self.seen = dict(plans=len(plans), alerts=len(day.app.alerts), fills=len(day.ibkr.fills),
                         answers=len(day.app.answers))

    def order(self, lines) -> None:
        self.tell("Order", ("\n" + " " * 20).join(line.strip() for line in lines))


class Terminal:
    """The owner answers in the terminal."""

    def __init__(self, day: Day, ending: str, ask):
        self.day, self.ending, self.ask = day, ending, ask

    def step(self) -> None:
        self.day.step()

    def decide(self, order: dict) -> bool:
        """-> did the owner say yes"""
        yes = self.ask(order["order_lines"])
        self.day.app.decide(order["id"], "approve" if yes else "reject", version=order["version"])
        return yes

    def next_move(self) -> str:
        return self.ending


class App:
    """The owner answers in the iPhone app. While they look around, the simulated day stands still."""

    def __init__(self, day: Day, server: phone.Server, say=print):
        self.day, self.server, self.say = day, server, say
        self._before = None
        self._pause = threading.Event()                 # time.sleep would move the simulated clock

    def step(self, seconds: float = STEP_S) -> None:
        with self.server.lock:
            self.day.step(seconds)
        self.refresh()
        self._pause.wait(PACE_S)

    def refresh(self) -> None:
        app = self.day.app
        now = ([(o["id"], o["status"]) for o in app.orders.values()], len(self.day.ibkr.fills),
               [r["status"] for r in app.requests.values()])
        if now != self._before:
            pages.write(self.day, pages.OFTEN, self.server.lock)
            self._before = now
        now = self.day.clock.now().astimezone(ET)
        self.server.status.update(clock=now.strftime("%-d %b, %H:%M"), day=now.date().isoformat())

    def wait(self, answered) -> None:
        while not answered():
            self.rest()

    def rest(self) -> None:
        for row in self.day.app.reads():
            pages.answer(self.day, row, self.server.lock)
        if self.day.app.busy():
            self.step(0)
        else:
            self._pause.wait(PACE_S)

    def decide(self, order: dict) -> bool:
        orders = self.day.app.orders
        self.say(f"{'':20}Your answer in the app: open Orders.")
        self.wait(lambda: orders[order["id"]]["status"] != "proposed")
        return orders[order["id"]]["status"] not in ("rejected", "cancelled", "expired")

    def next_move(self) -> str:
        self.say(f"{'':20}You hold the shares. Look around in the app, then choose there what the price does.")
        self.server.offer(MOVES)
        self.wait(lambda: self.server.chosen or not self.day.shares())
        self.server.offer({})
        return self.server.chosen or "stop"


def play(day: Day, owner, story: Story) -> str:
    """Run the day to its end. -> the outcome"""
    asked, moved, refused = set(), None, False
    while day.clock.now() < START + GIVE_UP_AFTER:
        owner.step()
        story.news()
        for order in [o for o in day.app.waiting() if o["id"] not in asked]:
            asked.add(order["id"])
            story.order(order["order_lines"])
            refused = not owner.decide(order) or refused
            story.news()
        if day.shares() and moved is None:
            order = next(t.order for t in day.ibkr.trades if t.order.action == "SELL")
            stop, floor = float(order.auxPrice), float(order.lmtPrice)
            jump = owner.next_move() == "gap"
            target = round(floor * 0.96 if jump else stop * 0.997, 2)
            first = 3 if jump else 6                       # minutes: a jump takes one, a fall takes four
            day.market.steer(claude.SYMBOL, [(2, day.market.price(claude.SYMBOL)), (first, target)])
            moved = day.clock.now()
            story.tell("Market", f"{claude.SYMBOL} will {'jump' if jump else 'fall'} to {target:.2f}. The stop sells "
                       f"under {stop:.2f}, but not lower than {floor:.2f}")
        plans = day.plans()
        done = plans and all(p["status"] in ("closed", "skipped", "cancelled", "expired", "missed") for p in plans)
        if done or (refused and moved and day.clock.now() - moved > timedelta(minutes=12)):
            break
    return outcome(day)


def problems(day: Day) -> list[str]:
    return day.trouble + day.ibkr.problems + [f"blocked: {b}" for b in day.guard.blocked] + [
        f"no stand-in for {fn}" for fn in sorted(day.app.unanswered)]


def in_terminal(ending: str, ask, real_claude: bool = False, say=print) -> tuple[str, list[str], list[str]]:
    """Run one day. `ask(order lines) -> bool` is the approval. -> (outcome, problems, rules without data)"""
    with tempfile.TemporaryDirectory(prefix="vantage-sim-") as folder, Day(Path(folder), real_claude) as day:
        result = play(day, Terminal(day, ending, ask), Story(day, say))
        return result, problems(day), [what for name, what in DATA.items() if not (day.state / name).exists()]


def with_app(real_claude: bool = False, say=print) -> None:
    """Run one day with the iPhone app, and answer the app until the program is stopped."""
    from .. import changes
    with tempfile.TemporaryDirectory(prefix="vantage-sim-") as folder, \
            Day(Path(folder), real_claude, EVENING) as day, web.installed(day.clock.now), \
            phone.Server(day.app, day.clock.now, phone.PORT) as server:
        told = 0

        def tell_problems() -> None:
            nonlocal told
            found = problems(day) + server.problems
            for p in found[told:]:
                say(f"Problem: {p}")
            told = len(found)

        owner = App(day, server, say)
        say("Writing the app's pages. This takes about 15 seconds.")
        day.market.full = True
        pages.owner_data(day.app.tables)
        changes.ask(day.state, "limit", dict(name="newNames", value=4), "You asked for one more new position this week")
        for at, jobs in ((EVENING, pages.EVENING), (START, pages.ONCE)):
            day.clock.move_to(at)
            day.step(0)
            pages.write(day, jobs, server.lock)
        owner.refresh()
        pages.write(day, pages.LAST, server.lock)
        say(f"Ready on port {server.port}. Run the app in the iPhone Simulator (README: The iPhone app).\n")
        server.status.update(ready=True)
        result = play(day, owner, Story(day, say))
        server.status.update(result=result)
        say(f"\nResult: {result}.\nThe app stays connected. Ctrl-C stops the simulation.")
        while True:
            tell_problems()
            owner.rest()


def _question(ending: str, automatic: bool):
    def ask(_lines) -> bool:
        if automatic:
            say = ending != "no"
            print(f"{'':20}Send this order? [y/n] {'y' if say else 'n'}   (automatic answer)", flush=True)
        else:
            while (reply := input(f"{'':20}Send this order? [y/n] ").strip().lower()) not in ("y", "yes", "n", "no"):
                pass
            say = reply.startswith("y")
        return say
    return ask


def main(ending: str = "all", automatic: bool = False, real_claude: bool = False, brief: bool = False,
         app: bool = False) -> int:
    """-> exit code: 1 when a run had a problem, or when automatic answers led to another ending."""
    if real_claude and not os.environ.get("ANTHROPIC_API_KEY", "").strip():
        print("--claude needs an API key in ANTHROPIC_API_KEY.")
        return 2
    if app:
        if ending != "all" or automatic:
            print("With --app you answer and choose the ending in the app: use --app without an ending and without --yes.")
            return 2
        print(f"Simulation: made-up prices, {'real' if real_claude else 'scripted'} Claude, "
              f"simulated IBKR account {ACCOUNT}.")
        try:
            with_app(real_claude, say=lambda text: print(text, flush=True))
        except KeyboardInterrupt:
            print("\nStopped.")
            return 0
        except OSError as e:
            if e.errno != errno.EADDRINUSE:
                raise
            print(f"Port {phone.PORT} is in use. Stop the other simulation first.")
            return 2
    if ending == "all":                       # one process for each: some modules remember the time between two turns
        flags = ["--yes"] * automatic + ["--claude"] * real_claude
        codes = []
        for name in ENDINGS:
            codes.append(subprocess.run([sys.executable, "-m", "ibkr_bridge", "sim", name, *flags,
                                         *["--brief"] * (name != list(ENDINGS)[-1])],
                                        cwd=Path(__file__).resolve().parents[2]).returncode)
            print(flush=True)
        return max(codes)
    print(f"{ENDINGS[ending].upper()}\nSimulation: made-up prices, {'real' if real_claude else 'scripted'} Claude, "
          f"simulated IBKR account {ACCOUNT}.", flush=True)
    if ending == "no" and not automatic:
        print("Answer n to see this ending.")
    print()
    try:
        result, found, missing = in_terminal(ending, _question(ending, automatic), real_claude,
                                             say=lambda text: print(text, flush=True))
    except socket.gaierror as e:
        print(f"Claude's address could not be found: {e}")
        return 2
    except EOFError:
        print("\nThere is no terminal to answer in. Use --yes for automatic answers.")
        return 2
    print(f"\nResult: {result}.")
    for p in found:
        print(f"Problem: {p}")
    if not brief:
        print("\nThe order rules had no data for:\n" + "\n".join(f"  {m}" for m in missing))
    return int(bool(found) or (automatic and not real_claude and result != EXPECTED[ending]))
