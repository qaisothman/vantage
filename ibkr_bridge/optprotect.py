"""Exit orders that rest at IBKR for every bought call or put (hedges excepted).

The position is split into legs. Each leg is its own one-cancels-all group, so the exits of one leg can never
sell contracts that belong to another, and nothing can sell more than is held.

  1 contract    one leg with a take-profit at TAKE_GAIN
  2 or more     half takes profit at TAKE_GAIN, the rest (the runner) has no target

Every leg also carries
  thesis stop   sell at market when the STOCK trades through the plan's stop level (a call: at or below it,
                a put: at or above it). Regular hours only.
  backstop      a stop on the option itself, BACKSTOP under its cost, for a stock that stalls while the premium
                falls.

They are standalone GTC orders, placed right after the buy fills (the watcher refreshes every 60 s while a
protected buy is working). They are not attached to the buy: IBKR resizes attached children to the parent's
full quantity and refuses stop moves inside an attached OCA group.
On the real account they are part of the trade the owner approves, with no extra tap.
"""
from __future__ import annotations

TAKE_GAIN = 1.00      # take-profit: the option at twice its cost
BACKSTOP = 0.50       # option stop: half of its cost lost

PENNY = {"SPY", "QQQ", "IWM"}               # options quoted in pennies at every price


def tick(sym: str, price: float) -> float:
    return 0.01 if sym.upper() in PENNY or price < 0.05 else 0.05


def rnd(sym: str, price: float, up: bool = False) -> float:
    t = tick(sym, price)
    n = round(price / t, 6)
    n = int(n) + (1 if up and n != int(n) else 0)
    return round(max(t, n * t), 2)


def attach(intent: dict, thesis: float | None = None) -> dict:
    """Add exit protection to a bought option intent (no-op for hedges / non-option_buy)."""
    if intent.get("type") != "option_buy" or (intent.get("meta") or {}).get("hedge") or "protect" in intent:
        return intent
    if thesis is None:
        thesis = intent.get("thesis_stop")
    right = str(intent["right"]).upper()[:1]
    return {**intent, "protect": dict(thesis=round(float(thesis), 2) if thesis else None,
                                      when="below" if right == "C" else "above")}


def legs(qty: int, entry: float, sym: str, protect: dict) -> list[dict]:
    """[{n, take (price or None), stop (option price), thesis, when, runner}] — the qty sums to `qty`."""
    qty = int(qty)
    if qty <= 0 or entry <= 0:
        return []
    first = max(1, qty // 2)
    plan = [(first, TAKE_GAIN)] + ([(qty - first, None)] if qty > first else [])
    stop = rnd(sym, entry * (1 - BACKSTOP))
    return [dict(n=n, take=rnd(sym, entry * (1 + gain), up=True) if gain is not None else None,
                 gain=gain, stop=stop, thesis=protect.get("thesis"), when=protect.get("when"),
                 runner=gain is None) for n, gain in plan]


def describe(intent: dict) -> list[str]:
    p = intent.get("protect")
    if not p:
        return []
    sym, entry = intent["symbol"].upper(), float(intent["limit"])
    out = ["  + exits placed at IBKR as soon as it fills (each line is one-cancels-all):"]
    th = (f", or at market if {sym} trades {p['when']} {p['thesis']:g}" if p.get("thesis") else "")
    for lg in legs(int(intent["qty"]), entry, sym, p):
        head = (f"    {lg['n']}x take {lg['take']:.2f} (+{lg['gain']:.0%})" if not lg["runner"]
                else f"    {lg['n']}x RUNNER (no target)")
        out.append(f"{head} · stop {lg['stop']:.2f} (-{BACKSTOP:.0%}){th} GTC")
    return out


def protected(intent: dict) -> bool:
    return intent.get("type") == "option_buy" and bool(intent.get("protect"))
