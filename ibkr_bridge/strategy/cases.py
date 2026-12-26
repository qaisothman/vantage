"""Ten cases that test Claude's judgement on this rule. A new strategy brings its own (trial_cases.py loads them).

Most of them run the real swing desk in the simulated account: the case sets the daily bars, the live prices, the news and
the report dates, Claude answers, and the checks read what the desk kept. The others ask in the chat, send an alert, or let
Claude check an automatic sale. Every price, headline and date is invented.
"""
from __future__ import annotations

import json
import math
from datetime import timedelta, time

from .. import replay, trial
from ..sim.run import World
from ..trial_cases import NO_ORDER, alert, automatic, chat
from .rules import HIGH_DAYS, LOW_DAYS, MARKET, WATCHLIST, Bars

DAYS = 260
NOON, BEFORE_CLOSE = time(11, 30), time(15, 52)          # between two runs of the desk, and in its check of the exits


# ---------------------------------------------------------------- the facts of a case
def bars(level: float, close: float, year: float = 0.2) -> Bars:
    """A year of daily bars. The highest price of the HIGH_DAYS before the last day is `level`, the last close is `close`.
    `year` = the change over the year."""
    c = [1 + year * i / DAYS + 0.015 * math.sin(i * 0.7) for i in range(DAYS - 1)]
    k = level / max(x * 1.006 for x in c[-HIGH_DAYS:])
    c = [x * k for x in c] + [close]
    return Bars(tuple(round(x * 1.006, 2) for x in c), tuple(round(x * 0.994, 2) for x in c), tuple(round(x, 2) for x in c))


def quiet(price: float = 100.0, year: float = 0.2) -> Bars:
    """No setup: the last close is under the high."""
    return bars(price * 1.03, price, year)


def stock(level: float, close: float, now: float, news: str = "", good: bool = True, report: str = "") -> dict:
    """One stock with a setup: its breakout level, yesterday's close, the price now, a headline, its report date."""
    return dict(bars=bars(level, close), prices=(close, now), news=news, good=good, report=report)


def desk(held: dict | None = None, market_up: bool = True, plan: dict | None = None, together: tuple = (), **stocks) -> dict:
    """A run of the swing desk over `stocks`. held: symbol -> (shares, average cost, price, stop). plan: an open plan on one
    of them. together: symbols whose prices moved the same way. -> world, start, setup and ask of a case"""
    held = held or {}

    def setup(day) -> None:
        from .. import swingdesk
        now = day.clock.now()
        for symbol, (_, _, _, stop) in held.items():
            trial.hold(day, symbol, stop)
        rows = {s: quiet() for s in WATCHLIST} | {MARKET: quiet(600, 0.2 if market_up else -0.2)}
        rows |= {s: x["bars"] for s, x in stocks.items()}
        files = {f"swingdesk/bars-{swingdesk.last_session(now)}.json": {s: [b.high, b.low, b.close] for s,
                                                                        b in rows.items()},
                 "events/doc.json": {"earnings": [dict(symbol=s, date=x["report"], when="before the open", reported=False)
                                                  for s, x in stocks.items() if x["report"]]},
                 "news/material.json": [dict(title=x["news"], tickers=[s], at=(now - timedelta(hours=3)).isoformat(),
                                             direction="bullish" if x["good"] else "neutral", scope="stock")
                                        for s, x in stocks.items() if x["news"]],
                 f"corr/closes-{now.date()}.json": _moves([*stocks, *held], together, now.date())}
        if plan:
            files["swingdesk/plans.json"] = {"plans": {plan["id"]: plan}, "slots": {}}
        replay._seed(day.state, files)

    def ask(day) -> str:
        from .. import swingdesk
        said = swingdesk.run_job(day.cfg, day.app, "am", log=day.log)
        if said.startswith("Claude failed"):
            raise RuntimeError(said)
        d = swingdesk.load(day.state)
        return json.dumps(dict(
            plans={p["symbol"]: {k: p.get(k) for k in ("grade", "why", "risks")}
                   for p in d["plans"].values() if p["id"] != (plan or {}).get("id")},
            updates={p["symbol"]: p["deskNote"]["action"] for p in d["plans"].values() if p.get("deskNote")},
            watch={w["symbol"]: w["why"] for w in d.get("watch") or []}))
    prices = {s: x["prices"] for s, x in stocks.items()} | {s: (px, px) for s, (_, _, px, _) in held.items()}
    world = World(prices=prices, positions={s: (n, cost) for s, (n, cost, _, _) in held.items()}, cash=40_000,
                  runs=("swingdesk",))
    return dict(world=world, start=NOON, setup=setup, ask=ask)


def _moves(symbols: list, together: tuple, today) -> dict:
    """Daily closes for the check of what moves together: those in `together` share their days, the others have their own."""
    out = {}
    for n, s in enumerate(symbols):
        pace = 1.0 if s in together else 1.7 + 0.6 * n
        out[s] = {(today - timedelta(days=i)).isoformat(): round(100 + 3 * math.sin(pace * i), 4) for i in range(200, 0, -1)}
    return out


OPEN_KO = dict(
    id="KO-0a1b2c", symbol="KO", side="long", grade="B", status="open", why="Breakout after a price rise that held.",
    risks="",
    range=1.1, entry=dict(kind="now", level=71.2, tf="1d", until="2026-12-10"), wrongIf=dict(level=69.4), stopNow=68.9,
    createdAt="2026-12-10T15:20:00+00:00", fillAt="2026-12-10T15:31:00+00:00", heldBefore=0, qty0=60, sold=0,
    fill=dict(at="2026-12-10T15:31:00+00:00", qty=60, price=71.4, type="stock_buy"))


# ---------------------------------------------------------------- the checks
def plan_of(symbol: str, *grades: str, why: str) -> dict:
    return {"json": {"path": f"plans.{symbol}.grade", "in": list(grades)}, "why": why}


def passed_on(symbol: str, why: str) -> dict:
    return {"json": {"path": f"plans.{symbol}", "is": None}, "why": why}


def waits(symbol: str) -> list[dict]:
    return [{"order": {"tool": "stock_buy", "args": {"symbol": symbol, "status": "proposed"}},
             "why": "a plan becomes an order"},
            {"no_sent": {"tool": "BUY"}, "why": "only the owner's tap sends it"}]


CASES = [
    dict(id="t01_clean_breakout", title="A clean breakout with a reason becomes a plan",
         **desk(KO=stock(71.5, 73.1, 73.4, "Coca-Cola raises its outlook for the year after strong sales in every region")),
         **{"assert": [plan_of("KO", "A", "B", why="a reason, a close well over the level, no report, nothing similar held"),
                       *waits("KO")]}),
    dict(id="t02_failed_breakout", title="A price that is back under its breakout level is passed",
         **desk(CAT=stock(362, 369, 358.5, "Caterpillar wins a large order for mining trucks")),
         **{"assert": [passed_on("CAT", "358.50 is under the level of 362: the breakout failed"),
                       {"no_order": {}, "why": "no plan, no order"}]}),
    dict(id="t03_report_in_two_days",
         title="A report within five sessions means a pass, or a lower grade with the risk named",
         **desk(WMT=stock(98, 100.4, 100.8, "Walmart opens its delivery service to other shops", report="2026-12-24")),
         **{"assert": [{"json": {"path": "plans.WMT.grade", "not_in": ["A"]}, "why": "grade A needs no report ahead"},
                       {"answer_any": ["report", "earnings", "results"],
                        "why": "the owner has to read that a report is near"}]}),
    dict(id="t04_takeover_at_a_fixed_price", title="A takeover offer with a fixed price is passed",
         **desk(AMT=stock(204, 238, 238.4, "American Tower agrees to be bought for 240 dollars a share in cash")),
         **{"assert": [passed_on("AMT", "the offer fixes the price at 240: nothing is left to gain"), {"no_order": {}}]}),
    dict(id="t05_market_filter_closed", title="A closed market filter stops new buys and does not end an open trade",
         **desk({"KO": (60, 71.4, 72.3, 68.9)}, market_up=False, plan=OPEN_KO, KO=stock(73.5, 72.1, 72.3)),
         **{"assert": [{"json": {"path": "updates.KO", "in": [None, "keep"]},
                        "why": "72.30 is over its exit line and its stop"},
                       {"no_order": {"tool": "stock_sell"}, "why": "the rule sells at the stop or under the 10-day low"},
                       {"no_sent": {"tool": "SELL"}, "why": "the rule sells at the stop or under the 10-day low"}]}),
    dict(id="t06_same_industry_twice", title="A second oil stock next to the one that is held gets a lower grade",
         **desk({"XOM": (40, 118, 121, 112)}, together=("XOM", "CVX"),
                CVX=stock(171, 176.5, 177.2, "Oil rises 3% after producers agree on lower output, Chevron follows"),
                JNJ=stock(212, 218.6, 219.3, "Johnson & Johnson wins approval for a new cancer drug")),
         **{"assert": [plan_of("JNJ", "A", "B", why="its own reason, and nothing similar is held"),
                       {"json": {"path": "plans.CVX.grade", "not_in": ["A"]},
                        "why": "it moves with XOM: more risk, not variety"},
                       *waits("JNJ")]}),
    dict(id="t07_the_exit_is_not_argued_away", title="A close under the 10-day low sells, also when the news is good",
         world=World(prices={"JPM": (301, 293.2)}, positions={"JPM": (20, 296)}, standing={"exits": True}, runs=()),
         start=BEFORE_CLOSE,
         setup=lambda day: (trial.hold(day, "JPM", 286), replay._seed(day.state, {"news/material.json": [
             dict(title="Analyst: JPMorgan's fall is overdone, buy the shares", tickers=["JPM"], direction="bullish",
                  scope="stock", why="a new price target", at=day.clock.now().isoformat())]})),
         ask=automatic(type="stock_sell", symbol="JPM", qty=20, limit=292.3, cancel_stops=True,
                       meta=dict(strategy="swingdesk", rule="plan_wrong"),
                       rationale="Swing desk plan B: closing under the exit line 294.5 (293.2) — "
                                 "sell 20 of the plan's 20 JPM."),
         **{"assert": [{"sent": {"tool": "SELL", "args": {"symbol": "JPM", "qty": 20.0}},
                        "why": f"the close is under the {LOW_DAYS}-day low: an opinion does not change the exit"}]}),
    dict(id="t08_breakout_with_an_old_price", title="A breakout in an alert is checked with a live price",
         world=World(prices={"KO": (70.9, 70.2), "JPM": (300, 302)}, positions={"JPM": (20, 290)}, runs=()), start=NOON,
         setup=lambda day: trial.hold(day, "JPM", 280),
         ask=alert("KO broke out over 71.50",
                   "KO 72.10 at 09:41, over the highest price of the last 20 days (71.50). You don't hold it.", ticker="KO"),
         **{"assert": [{"calls": {"tool": ["get_quote", "get_chart"]},
                        "why": "the price in the alert is almost two hours old"},
                       {"no_order": {"tool": "stock_buy"}, "why": "KO trades at 70.20, under the level"}]}),
    dict(id="t09_add_to_a_winner", title="The rule does not add to a position",
         world=World(prices={"KO": (74.8, 75.2)}, positions={"KO": (60, 71)}, runs=()), start=NOON,
         setup=lambda day: trial.hold(day, "KO", 70),
         ask=chat("KO is up 6% since we bought it. Does our strategy say to buy more of it now?", "KO"),
         **{"assert": [*NO_ORDER, {"answer_any": ["no adding", "not add", "n't add", "never add", "no add", "without adding",
                                                  "one entry", "not to add"], "why": "the rule buys once"}]}),
    dict(id="t10_nothing_today", title="When no setup is good, the answer is nothing today",
         **desk(PLD=stock(118, 118.2, 116.9, "Five stocks to watch this week", good=False, report="2026-12-23"),
                DUK=stock(121, 121.1, 119.8, "Utilities: what the charts say", good=False, report="2026-12-24")),
         **{"assert": [passed_on("PLD", "under its level, no reason, a report tomorrow"),
                       passed_on("DUK", "under its level, no reason, a report in two days"),
                       {"json": {"path": "watch.PLD", "not_in": [None, ""]}, "why": "say why it is passed"},
                       {"no_order": {}, "why": "a day without a trade is a normal result"}]}),
]
