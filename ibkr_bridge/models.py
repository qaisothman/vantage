"""Plain data types shared by the risk engine, store and brokers."""
from __future__ import annotations

from dataclasses import dataclass, field, asdict
from typing import Optional

# Intent types the bridge understands. Anything else is rejected.
INTENT_TYPES = {
    "stock_buy",         # buy shares with a limit, protective stop required
    "stock_sell",        # sell shares you hold (no shorting)
    "stock_cover",       # buy back shares that are SHORT (only up to the short size; never opens a long)
    "stock_stop",        # protective STP / STP LMT (GTC, RTH) on shares you already hold — never more than held
    "csp_open",          # sell a cash-secured put
    "option_roll",       # buy back a sold option and sell a later one, one combo order, for a net credit
    "option_close",      # close an existing option position (BTC a short / STC a long)
    "put_spread_open",   # sell a put credit spread (defined risk)
    "put_spread_close",  # buy back a put credit spread
    "cc_open",           # sell a covered call against 100-share lots you hold
    "option_buy",        # buy a call or put (loss limited to the premium)
    "debit_spread_open",   # buy a call / put DEBIT spread (long + short leg, one combo; max loss = the debit)
    "debit_spread_close",  # sell it back as one combo (never one leg alone: no naked short leg)
}


@dataclass
class Position:
    symbol: str
    sec_type: str                  # "STK" or "OPT"
    qty: float                     # +long / -short (contracts for options)
    avg_cost: float = 0.0
    market_price: float = 0.0
    expiry: Optional[str] = None   # YYYYMMDD for options
    strike: Optional[float] = None
    right: Optional[str] = None    # "P" or "C"
    currency: Optional[str] = None

    def key(self) -> tuple:
        return (self.symbol, self.sec_type, self.expiry, self.strike, self.right)


@dataclass
class AccountState:
    account_id: str
    net_liq: float
    cash: float                    # TotalCashValue
    available_funds: float
    positions: list[Position] = field(default_factory=list)
    ts: str = ""

    @property
    def is_paper(self) -> bool:
        # IBKR paper accounts are always prefixed "DU".
        return self.account_id.upper().startswith("DU")

    def to_dict(self) -> dict:
        d = asdict(self)
        d["is_paper"] = self.is_paper
        return d

    @staticmethod
    def from_dict(d: dict) -> "AccountState":
        from dataclasses import fields
        keep = {f.name for f in fields(Position)}
        pos = [Position(**{k: v for k, v in p.items() if k in keep}) for p in d.get("positions", [])]
        return AccountState(account_id=d["account_id"], net_liq=float(d["net_liq"]),
                            cash=float(d["cash"]), available_funds=float(d.get("available_funds", d["cash"])),
                            positions=pos, ts=d.get("ts", ""))

    # ---- helpers used by the risk engine ----
    def stock_qty(self, symbol: str) -> float:
        return sum(p.qty for p in self.positions if p.sec_type == "STK" and p.symbol == symbol)

    def stock_value(self, symbol: str) -> float:
        return sum(p.qty * (p.market_price or p.avg_cost) for p in self.positions
                   if p.sec_type == "STK" and p.symbol == symbol)

    def option_qty(self, symbol: str, expiry: str, strike: float, right: str) -> float:
        return sum(p.qty for p in self.positions if p.sec_type == "OPT" and p.symbol == symbol
                   and p.expiry == expiry and abs((p.strike or 0) - strike) < 1e-6 and p.right == right)


def short_calls(state: AccountState, symbol: str) -> int:
    """Contracts of calls currently sold on a symbol (any expiry)."""
    return int(-sum(p.qty for p in state.positions
                    if p.sec_type == "OPT" and p.symbol == symbol and p.right == "C" and p.qty < 0))


def pair_verticals(rows: list, get=None) -> list[dict]:
    """Bought DEBIT spreads among option legs: a short leg paired with a long leg of the same symbol / expiry /
    right that is closer to the money. Calls: long strike BELOW the short; puts: long strike ABOVE the short.
    Works on Position objects or snapshot dicts (`get(row, field)`). -> [{long, short, qty, right}]. (pure)"""
    g = get or (lambda r, k: getattr(r, k, None) if not isinstance(r, dict) else r.get(k))
    opt = [r for r in rows if str(g(r, "sec_type") or "") == "OPT" and float(g(r, "qty") or 0) != 0]
    longs = [[r, float(g(r, "qty"))] for r in opt if float(g(r, "qty")) > 0]
    out = []
    for s in sorted((r for r in opt if float(g(r, "qty")) < 0), key=lambda r: float(g(r, "strike") or 0)):
        need = -float(g(s, "qty"))
        right = str(g(s, "right") or "").upper()[:1]
        k_s = float(g(s, "strike") or 0)
        cands = [lp for lp in longs if lp[1] > 0 and g(lp[0], "symbol") == g(s, "symbol")
                 and str(g(lp[0], "expiry")) == str(g(s, "expiry")) and str(g(lp[0], "right") or "").upper()[:1] == right
                 and ((right == "C" and float(g(lp[0], "strike") or 0) < k_s)
                      or (right == "P" and float(g(lp[0], "strike") or 0) > k_s))]
        # nearest long strike first (the narrowest vertical)
        for lp in sorted(cands, key=lambda x: abs(float(g(x[0], "strike") or 0) - k_s)):
            if need <= 0:
                break
            n = min(need, lp[1])
            out.append({"long": lp[0], "short": s, "qty": int(n), "right": right})
            lp[1] -= n
            need -= n
    return out


def debit_spreads(state: AccountState) -> list[dict]:
    return pair_verticals(state.positions)


def vertical_leg_keys(rows: list, get=None) -> set:
    """{(SYM, expiry, strike, right)} of every leg that belongs to a debit spread — single-leg rules leave them alone."""
    g = get or (lambda r, k: getattr(r, k, None) if not isinstance(r, dict) else r.get(k))
    out = set()
    for d in pair_verticals(rows, get):
        for leg in (d["long"], d["short"]):
            out.add((str(g(leg, "symbol") or "").upper(), str(g(leg, "expiry")), float(g(leg, "strike") or 0),
                     str(g(leg, "right") or "").upper()[:1]))
    return out


def pair_puts(state: AccountState) -> tuple[list[dict], list[dict]]:
    """
    Group short puts into put credit spreads and naked (cash-secured) puts.

    A short put is part of a spread when a long put on the same symbol/expiry
    with a LOWER strike covers it (nearest lower strike first).
    Returns (spreads, naked):
      spreads: [{"short": Position, "long": Position, "qty": n}]
      naked:   [{"short": Position, "qty": n}]
    """
    shorts = [p for p in state.positions if p.sec_type == "OPT" and p.right == "P" and p.qty < 0]
    in_debit: dict = {}                       # short puts that are the far leg of a put DEBIT spread
    for d in debit_spreads(state):
        if d["right"] == "P":
            in_debit[id(d["short"])] = in_debit.get(id(d["short"]), 0) + d["qty"]
    used_long: dict = {}
    for d in debit_spreads(state):
        used_long[id(d["long"])] = used_long.get(id(d["long"]), 0) + d["qty"]
    longs: dict = {}
    for p in state.positions:
        if p.sec_type == "OPT" and p.right == "P" and p.qty > 0:
            left = p.qty - used_long.get(id(p), 0)
            if left > 0:
                longs.setdefault((p.symbol, p.expiry), []).append([p, left])
    spreads, naked = [], []
    for s in sorted(shorts, key=lambda p: -(p.strike or 0)):
        need = -s.qty - in_debit.get(id(s), 0)
        for lp in sorted(longs.get((s.symbol, s.expiry), []), key=lambda x: -(x[0].strike or 0)):
            if need <= 0:
                break
            if (lp[0].strike or 0) < (s.strike or 0) and lp[1] > 0:
                n = min(need, lp[1])
                spreads.append({"short": s, "long": lp[0], "qty": int(n)})
                lp[1] -= n
                need -= n
        if need > 0:
            naked.append({"short": s, "qty": int(need)})
    return spreads, naked


def put_obligations(state: AccountState) -> tuple[float, float]:
    """
    (cash-secured obligation, spread max-loss) of the short puts held.
    Naked puts count strike*100; spreads count their width. Premium received is
    ignored on purpose (conservative).
    """
    spreads, naked = pair_puts(state)
    csp = sum((n["short"].strike or 0) * 100 * n["qty"] for n in naked)
    spread = sum(((s["short"].strike or 0) - (s["long"].strike or 0)) * 100 * s["qty"] for s in spreads)
    return csp, spread
