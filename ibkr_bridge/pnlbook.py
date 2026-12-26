"""P&L so far, per stock and per option.

One basis: every REAL IBKR execution recorded since the journal started (.state/journal/fills.json, every real
account, the owner's own IBKR-app trades and the system's alike). No bridge / manual split: a system buy that
the owner sold, or an owner's buy that the system closed, is ONE position, counted once.

  - Positions are paired per account + contract at AVERAGE cost (adds raise the average, sells don't move it).
  - Realized P&L is booked on the New York date of each CLOSING fill, so a scale-out over two days lands on
    two days.
  - Fees: abs(commission) of every fill is subtracted on the New York date it was paid (opening fees
    included).
  - A close with no opening fill (position bought before the log started) uses IBKR's own realizedPNL, which
    is already after fees.
  - An option still open after its expiry and no longer held = closed at expiry: at intrinsic value when the
    underlying's close for that day is in a local cache, else at 0 (said in `gaps`).
  - Owner = who BOUGHT the shares / contracts: every opening fill keeps its own owner, so a position that both
    the owner and the system added to is split by quantity, and whoever sells it, the result belongs to
    whoever bought it:
      'system' = a system proposal (any strategy, incl. orders Claude made on its own, even approved by hand),
      'asked'  = an order the owner asked for in the chat or on the trade-check page,
      'app'    = no orderRef: the owner placed it directly in the IBKR app.
    'yours' (= asked + app) is kept for the older screens.
  - Open P&L marks open positions at the IBKR stream price (fresh), else the snapshot's market price. Holdings
    the fills don't explain (bought before the log started) use IBKR's average cost and are listed in `gaps`.

Stocks = sec STK; options = OPT / FOP / BAG (debit / credit spreads included).
-> bridge_docs 'pnl'. Pure build(); publish() reads the files.
"""
from __future__ import annotations

import json
import time as _time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from .store import ET

OPTION_SECS = ("OPT", "FOP", "BAG")
OWNERS = ("system", "asked", "app")
OWNER_LABELS = {"system": "System", "asked": "You through Claude", "app": "You in the IBKR app"}


def owner_key(o) -> str:
    """Old owner_of functions answer 'yours' for no orderRef = the IBKR app."""
    return o if o in OWNERS else "app"


TRADED_SECS = ("STK",) + OPTION_SECS
WINDOWS = ("today", "week", "month", "all")
DAYS_BACK = 60
TOP_SYMBOLS = 60
QUOTES_FRESH_S = 900
MAX_GAPS = 14


# ------------------------------------------------------------------ small helpers
def _num(x) -> float | None:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if v == v and abs(v) < 1e300 else None


def _load(p: Path, d):
    try:
        return json.loads(Path(p).read_text()) if Path(p).exists() else d
    except Exception:  # noqa: BLE001
        return d


def ny_date(t) -> date:
    """The New York calendar date of an ISO timestamp (a 19:30 ET fill is that day, not the next UTC day)."""
    dt = datetime.fromisoformat(str(t).replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(ET).date()


def _right(r) -> str | None:
    return str(r).upper()[:1] if r else None


def _strike(k) -> float | None:
    v = _num(k)
    return v if v else None


def _exp(e) -> str | None:
    s = str(e or "").replace("-", "")
    return s or None


def contract_key(acct, sec, sym, exp=None, k=None, right=None) -> tuple:
    sec = str(sec or "STK").upper()
    if sec == "STK":
        return (str(acct), "STK", str(sym).upper(), None, None, None)
    return (str(acct), sec, str(sym).upper(), _exp(exp), _strike(k), _right(right))


def _fill_key(f) -> tuple:
    return contract_key(f.get("acct"), f.get("sec"), f.get("sym"), f.get("exp"), f.get("k"), f.get("right"))


def _desc(key: tuple) -> str:
    if key[1] == "STK":
        return key[2]
    k = f"{key[4]:g}" if key[4] else "?"
    return f"{key[2]} {key[3] or '?'} {k}{key[5] or ''}"


def _kind(sec) -> str:
    return "options" if str(sec).upper() in OPTION_SECS else "stocks"


def _opt_quote_key(sym, exp, k, right) -> str:
    return f"{str(sym).upper()} {exp} {float(k):g}{str(right)[:1].upper()}"


def _exp_date(exp) -> date | None:
    s = _exp(exp)
    if not s or len(s) < 8:
        return None
    try:
        return date(int(s[:4]), int(s[4:6]), int(s[6:8]))
    except ValueError:
        return None


# ------------------------------------------------------------------ the position engine
class _Pos:
    __slots__ = ("key", "sec", "sym", "exp", "k", "right", "mult", "side", "qty", "cost", "owner", "strategy",
                 "opened", "net", "closed", "prelog", "ofee", "lots")

    def __init__(self, f, key, side, owner, strategy):
        self.key, self.sec, self.sym = key, key[1], key[2]
        self.exp, self.k, self.right = key[3], key[4], key[5]
        self.mult = _num(f.get("mult")) or (100.0 if self.sec in OPTION_SECS else 1.0)
        if self.sec == "BAG" and self.mult <= 1.0:              # journal.fill_row records a combo's multiplier as 1
            self.mult = 100.0
        self.side, self.qty, self.cost = side, 0.0, 0.0        # cost = open qty x average price (per share)
        self.owner, self.strategy = owner, strategy
        self.opened = f.get("t")
        self.net = 0.0                                          # realized + fees of this position (wins)
        self.closed = None
        self.prelog = False                                     # closed with no opening fill (IBKR's own figure)
        self.ofee = 0.0                                         # opening fees carried by the open quantity
        self.lots: dict = {}                                    # (owner, strategy) -> [qty, cost] (who bought what)

    def add(self, owner, strategy, q, px):
        lot = self.lots.setdefault((owner, strategy), [0.0, 0.0])
        lot[0] += q
        lot[1] += q * px
        self.qty += q
        self.cost += q * px

    def shares(self, q) -> list:
        """Split q of the open quantity across its buyers by quantity -> [(owner, strategy, part, lot_avg)];
        the lots are reduced. Sum of part * lot_avg == q * avg, so the split never changes the total."""
        tot = sum(v[0] for v in self.lots.values())
        if tot <= 1e-12:
            return [(self.owner, self.strategy, q, self.avg)]
        out = []
        for k, v in list(self.lots.items()):
            if v[0] <= 1e-12:
                continue
            part = q * v[0] / tot
            avg = v[1] / v[0]
            out.append((k[0], k[1], part, avg))
            v[0] -= part
            v[1] -= part * avg
        return out

    @property
    def sign(self) -> int:
        return 1 if self.side == "long" else -1

    @property
    def avg(self) -> float:
        return self.cost / self.qty if self.qty else 0.0


def _split_factor(P, q, px) -> float | None:
    """A stock sale of a whole multiple (2-20x) of the shares on record, at about cost / that multiple = a split
    the fills never saw (IBKR doesn't send one). Options and partial sales are left alone."""
    if P.sec != "STK" or P.side != "long" or P.qty <= 1e-9 or q <= P.qty * 1.5 or px <= 0:
        return None
    f = round(q / P.qty)
    if f < 2 or f > 20 or abs(q / P.qty - f) > 0.02:
        return None
    ratio = px * f / P.avg if P.avg else 0
    return float(f) if 0.6 <= ratio <= 1.5 else None


def _dedupe_bags(fills: list[dict]) -> tuple[list[dict], list[str]]:
    """IBKR reports a combo (BAG) execution AND each leg's execution: keep the legs, drop the BAG row that shares a
    permId with them (else the spread would count twice). A BAG with no legs recorded stays as its own contract."""
    leg_perms = {f.get("perm") for f in fills if str(f.get("sec")).upper() != "BAG" and f.get("perm")}
    out, gaps = [], []
    for f in fills:
        if str(f.get("sec")).upper() == "BAG":
            if f.get("perm") and f.get("perm") in leg_perms:
                continue
            gaps.append(f"{f.get('sym')}: a spread fill came without its legs — counted as one combo"
                        + ("" if f.get("exp") else " (no expiry on record: combos on this name share one line)"))
        out.append(f)
    return out, gaps


def replay(fills: list[dict], owner_of, short_keys: set | None = None) \
        -> tuple[list[dict], list[_Pos], list[_Pos], list[str]]:
    """Real fills -> (money events, still-open positions, closed positions, gaps).
    short_keys = contracts the live snapshot shows SHORT (a sell past zero there is a real flip, not old shares).
    An event = {d (NY date), sym, kind stocks|options, owner, strategy, amount, fee (bool), pos}."""
    events: list[dict] = []
    book: dict[tuple, _Pos] = {}
    closed: list[_Pos] = []
    gaps: list[str] = []
    pre_log: set[str] = set()
    splits: set[str] = set()
    other_secs: set[str] = set()
    use, bag_gaps = _dedupe_bags([f for f in fills if f.get("book") == "real"])
    gaps += bag_gaps
    for f in sorted(use, key=lambda x: str(x.get("t"))):
        sec = str(f.get("sec") or "").upper()
        if sec not in TRADED_SECS:
            if sec and sec != "CASH":                 # CASH = currency conversions, not trades
                other_secs.add(sec)
            continue
        key = _fill_key(f)
        d = ny_date(f["t"])
        buy = str(f.get("side") or "").upper().startswith("B")
        q, px = float(f.get("qty") or 0), float(f.get("px") or 0)
        if q <= 0:
            continue
        fee = abs(_num(f.get("comm")) or 0.0)
        rz = _num(f.get("realized"))
        P = book.get(key)
        kind = _kind(sec)
        if P is None and rz not in (None, 0.0):
            # closing a position opened before the log started: IBKR's realizedPNL already counts the fees
            owner, strat = owner_of(f.get("ref"))
            gross = rz + fee
            ghost = _Pos(f, key, "short" if buy else "long", owner, strat)
            ghost.net = rz
            ghost.closed = f["t"]
            ghost.prelog = True
            closed.append(ghost)
            events.append(dict(d=d, sym=key[2], kind=kind, owner=owner, strategy=strat, amount=gross, fee=False,
                               pos=ghost))
            if fee:
                events.append(dict(d=d, sym=key[2], kind=kind, owner=owner, strategy=strat, amount=-fee, fee=True,
                                   pos=ghost))
            pre_log.add(key[2])
            continue
        f_owner, f_strat = owner_of(f.get("ref"))
        if P is None:
            P = book[key] = _Pos(f, key, "long" if buy else "short", f_owner, f_strat)
        adding = buy == (P.side == "long")
        if adding:
            if fee:                             # an opening fee belongs to whoever bought
                events.append(dict(d=d, sym=P.sym, kind=kind, owner=f_owner, strategy=f_strat, amount=-fee,
                                   fee=True, pos=P))
                P.net -= fee
            P.add(f_owner, f_strat, q, px)
            P.ofee += fee
            continue
        # only when IBKR gives no realized figure for the sale (with it, the pre-log path below books IBKR's own
        # number) and the account isn't really short (a flip or a sale of pre-log shares is not a split)
        factor = _split_factor(P, q, px) if rz in (None, 0.0) and key not in (short_keys or ()) else None
        if factor:
            # Stock split since the buy: scale the quantity, keep the cost. Without this the sale of the
            # post-split
            # shares books a false loss and a false short.
            P.qty *= factor
            for lot in P.lots.values():
                lot[0] *= factor
            splits.add(f"{P.sym} ({factor:g}:1)")
        cq = min(q, P.qty)
        carried = P.ofee * cq / P.qty if P.qty else 0.0         # opening fees of the part being closed
        P.ofee -= carried
        avg = P.avg
        gross = (px - avg) * cq * P.mult * P.sign
        parts = P.shares(cq)
        P.cost -= avg * cq
        P.qty -= cq
        P.net += gross
        for o_, s_, part, lavg in parts:                        # the result goes to whoever bought each part
            events.append(dict(d=d, sym=P.sym, kind=kind, owner=o_, strategy=s_,
                               amount=(px - lavg) * part * P.mult * P.sign, fee=False, pos=P))
        if fee:                                                 # the closing fee follows the parts sold
            for o_, s_, part, _l in parts:
                events.append(dict(d=d, sym=P.sym, kind=kind, owner=o_, strategy=s_,
                                   amount=-fee * part / cq if cq else -fee, fee=True, pos=P))
            P.net -= fee
        left = q - cq
        if P.qty <= 1e-9 and left > 1e-9 and rz not in (None, 0.0) and key not in (short_keys or ()):
            # Sold MORE than the fills explain (the rest was bought before the log). IBKR's realizedPNL covers
            # the
            # whole fill after fees, so the rest = that figure minus what is already booked for this fill (gross
            # on
            # the explained part less its fee) — no false short.
            # IBKR's figure also carries the logged buys' commissions in its cost basis; those were already
            # booked as their own fee events, so they are added back here (else counted twice).
            extra = rz - (gross - fee - carried)
            P.net += extra
            events.append(dict(d=d, sym=P.sym, kind=kind, owner=P.owner, strategy=P.strategy, amount=extra,
                               fee=False, pos=P))
            pre_log.add(P.sym)
            left = 0.0
        if P.qty <= 1e-9:
            P.qty, P.cost, P.closed = 0.0, 0.0, f["t"]
            closed.append(P)
            del book[key]
            if left > 1e-9:          # flipped through zero (IBKR shows the account short, or no IBKR figure)
                N = book[key] = _Pos(f, key, "long" if buy else "short", f_owner, f_strat)
                N.add(f_owner, f_strat, left, px)
    if pre_log:
        gaps.append("Bought before the journal started, closed since (P&L from IBKR's own figure): "
                    + ", ".join(sorted(pre_log)))
    if other_secs:
        gaps.append("Not counted (not stocks or options): " + ", ".join(sorted(other_secs)))
    if splits:
        gaps.append("Split while held (shares multiplied, cost unchanged): " + ", ".join(sorted(splits)))
    return events, list(book.values()), closed, gaps


def _expire(open_pos: list[_Pos], events: list[dict], closed: list[_Pos], held: set | None, closes: dict,
            today: date, share_hints: set | None = None) -> tuple[list[_Pos], list[str]]:
    """Options past their expiry that IBKR no longer holds = closed at expiry (intrinsic on the expiry day's close,
    else 0). share_hints = {(account, symbol)} holding shares the fills don't explain."""
    keep, gaps, zero, moved = [], [], [], []
    hints = set(share_hints or ())
    for P in open_pos:
        ed = _exp_date(P.exp) if P.sec in OPTION_SECS else None
        if ed is None or ed >= today or (held is not None and P.key in held):
            if P.sec == "BAG" and ed is None:
                gaps.append(f"{_desc(P.key)}: a combo with no expiry on record stays open until it is closed")
            keep.append(P)
            continue
        under = (closes or {}).get(P.sym) or {}
        uc = _num(under.get(ed.isoformat()))
        if P.sec == "BAG":                              # a combo's strikes aren't on record: its expiry value isn't known
            value = 0.0
            zero.append(_desc(P.key))
        elif uc is not None and P.k and P.right in ("C", "P"):
            value = max(0.0, uc - P.k) if P.right == "C" else max(0.0, P.k - uc)
        else:
            value = 0.0
            zero.append(_desc(P.key))
        if value > 0:
            acct = P.key[0]
            took_shares = (acct, P.sym) in hints or any(
                c.prelog and c.sec == "STK" and c.key[0] == acct and c.sym == P.sym and c.closed
                and ny_date(c.closed) >= ed for c in closed)
            if took_shares:
                # Exercised / assigned: the shares that came with it carry the option's value in IBKR's cost
                # basis
                # (held, or sold with IBKR's own figure). Booking intrinsic too would count it twice.
                value = P.avg
                moved.append(_desc(P.key))
            else:
                gaps.append(f"{_desc(P.key)} expired in the money at {value:.2f} — if it was "
                            f"exercised or assigned, the shares that came with it aren't in the fills")
        gross = (value - P.avg) * P.qty * P.mult * P.sign
        P.net += gross
        P.closed = ed.isoformat() + "T21:00:00+00:00"
        for o_, s_, part, lavg in P.shares(P.qty):
            events.append(dict(d=ed, sym=P.sym, kind="options", owner=o_, strategy=s_,
                               amount=(value - lavg) * part * P.mult * P.sign, fee=False, pos=P))
        P.qty, P.cost = 0.0, 0.0
        closed.append(P)
    if zero:
        gaps.append("Expired with no underlying close on hand, counted as worthless: " + ", ".join(zero))
    if moved:
        gaps.append("Exercised or assigned at expiry — its result is in the shares that came with it, not counted "
                    "again: " + ", ".join(moved))
    return keep, gaps


# ------------------------------------------------------------------ marks + held positions
def _snapshot_rows(snapshot: dict | None) -> list[dict]:
    out = []
    for p in (snapshot or {}).get("all_positions") or []:
        q = _num(p.get("qty"))
        if not q:
            continue
        sec = "OPT" if str(p.get("sec_type") or "STK").upper() == "OPT" else "STK"
        key = contract_key(p.get("account") or "", sec, p.get("symbol"), p.get("expiry"), p.get("strike"),
                           p.get("right"))
        out.append(dict(key=key, qty=q, avg=_num(p.get("avg_cost")),          # per share (options: / 100 already)
                        mark=_num(p.get("market_price"))))
    return out


def _mark(P_key: tuple, quotes: dict, snap_mark: float | None) -> float | None:
    sym, sec = P_key[2], P_key[1]
    if sec == "STK":
        q = (quotes or {}).get(sym) or {}
        live = _num(q.get("last"))
    else:
        q = (quotes or {}).get(_opt_quote_key(sym, P_key[3], P_key[4] or 0, P_key[5] or "C")) if P_key[4] else {}
        q = q or {}
        from .liveview import _mid                 # mid, or a real print today — never a stale close
        live = _num(_mid(q)) if q else None
    return live or snap_mark


# ------------------------------------------------------------------ doc
def _bucket() -> dict:
    return dict(realized=0.0, fees=0.0, stocks=dict(realized=0.0, n=0, wins=0), options=dict(realized=0.0, n=0, wins=0),
                system=0.0, yours=0.0, by={o: dict(realized=0.0, stocks=0.0, options=0.0) for o in OWNERS},
                strategies={})


def _r(x) -> float:
    return round(float(x or 0.0), 2)


def settle(fills: list[dict], owner_of, snapshot: dict | None, closes: dict | None, today: date):
    """replay() + options that expired, exactly as the P&L page counts them (shared with partscore.py)
    -> (events, open positions, closed positions, gaps, snapshot rows, held keys | None)."""
    snap_rows = _snapshot_rows(snapshot)
    events, open_pos, closed, gaps = replay(fills, owner_of, {r["key"] for r in snap_rows if r["qty"] < 0})
    held = {r["key"] for r in snap_rows} if snapshot is not None else None
    stock_explained: dict[tuple, float] = {}
    for P in open_pos:
        if P.sec == "STK":
            stock_explained[(P.key[0], P.sym)] = stock_explained.get((P.key[0], P.sym), 0.0) + P.qty * P.sign
    stock_held: dict[tuple, float] = {}
    for r in snap_rows:
        if r["key"][1] == "STK":
            stock_held[(r["key"][0], r["key"][2])] = stock_held.get((r["key"][0], r["key"][2]), 0.0) + r["qty"]
    share_hints = {k for k, q in stock_held.items() if abs(q - stock_explained.get(k, 0.0)) > 1e-6}
    open_pos, g2 = _expire(open_pos, events, closed, held, closes or {}, today, share_hints)
    return events, open_pos, closed, gaps + g2, snap_rows, held


def build(fills: list[dict], owner_of=None, snapshot: dict | None = None, quotes: dict | None = None,
          closes: dict | None = None, now: datetime | None = None) -> dict:
    """Pure. fills = journal fills (any book; only 'real' counted); owner_of(ref) -> (owner, strategy);
    snapshot = ibkr_live_snapshot.json (or None); quotes = stream quotes {SYM | option key: {last, bid, ask}};
    closes = {underlying: {ISO day: close}} for options that expired."""
    now = now or datetime.now(timezone.utc)
    today = now.astimezone(ET).date()
    owner_of = owner_of or (lambda ref: ("system", None) if ref else ("yours", None))
    events, open_pos, closed, gaps, snap_rows, held = settle(fills, owner_of, snapshot, closes, today)
    snap_at = None
    if snapshot is not None and snapshot.get("at"):
        try:
            snap_at = datetime.fromisoformat(str(snapshot["at"]).replace("Z", "+00:00"))
        except ValueError:
            snap_at = None
    last_fill: dict[tuple, datetime] = {}
    for f in fills:
        if f.get("book") == "real" and f.get("t"):
            k_ = _fill_key(f)
            t_ = datetime.fromisoformat(str(f["t"]).replace("Z", "+00:00"))
            if k_ not in last_fill or t_ > last_fill[k_]:
                last_fill[k_] = t_

    def snap_newer(key) -> bool:
        """The snapshot was read after this contract's last fill (so it knows about it)."""
        lf = last_fill.get(key)
        return snap_at is None or lf is None or snap_at >= lf

    starts = dict(today=today, week=today - timedelta(days=today.weekday()), month=today.replace(day=1),
                  all=date.min)
    win = {w: _bucket() for w in WINDOWS}
    syms: dict[str, dict] = {}
    days: dict[date, list[float]] = {}
    own_days: dict[date, dict] = {}                  # realized per NY day by who bought (results chart)
    own_trades: dict[date, dict] = {}                # closed positions per day by who opened them: [n, wins]

    def sym_row(s):
        return syms.setdefault(s, dict(symbol=s, realized={w: 0.0 for w in WINDOWS}, open=0.0,
                                       stocks=dict(realized=0.0, open=0.0), options=dict(realized=0.0, open=0.0),
                                       trades=0, wins=0, lastClosed=None, owners=set(),
                                       by={o: {w: 0.0 for w in WINDOWS} for o in OWNERS}))

    for e in events:
        amt, d, kind = e["amount"], e["d"], e["kind"]
        for w in WINDOWS:
            if d >= starts[w] and d <= today:
                b = win[w]
                b["realized"] += amt
                b[kind]["realized"] += amt
                ok = owner_key(e["owner"])
                b["system" if ok == "system" else "yours"] += amt
                b["by"][ok]["realized"] += amt
                b["by"][ok][kind] += amt
                if ok == "system":
                    sk = e.get("strategy") or "other"
                    b["strategies"][sk] = b["strategies"].get(sk, 0.0) + amt
                if e["fee"]:
                    b["fees"] += -amt
        row = sym_row(e["sym"])
        row["owners"].add(owner_key(e["owner"]))
        for w in WINDOWS:
            if starts[w] <= d <= today:
                row["realized"][w] += amt
                row["by"][owner_key(e["owner"])][w] += amt
        row[kind]["realized"] += amt
        v = days.setdefault(d, [0.0, 0.0])
        v[0 if kind == "stocks" else 1] += amt
        if d <= today:
            od = own_days.setdefault(d, {o: 0.0 for o in OWNERS})
            od[owner_key(e["owner"])] += amt

    for P in closed:                                    # trades and wins by the day the position went flat
        cd = ny_date(P.closed)
        kind = _kind(P.sec)
        row = sym_row(P.sym)
        row["trades"] += 1
        row["wins"] += P.net > 0
        row["lastClosed"] = max(row["lastClosed"] or "", cd.isoformat())
        if cd <= today:
            ot = own_trades.setdefault(cd, {o: [0, 0] for o in OWNERS})
            ot[owner_key(P.owner)][0] += 1
            ot[owner_key(P.owner)][1] += P.net > 0
        for w in WINDOWS:
            if starts[w] <= cd <= today:
                win[w][kind]["n"] += 1
                win[w][kind]["wins"] += P.net > 0

    # open P&L: positions the fills explain, then what IBKR holds beyond that
    snap_by_key = {}
    for r in snap_rows:
        s = snap_by_key.setdefault(r["key"], dict(qty=0.0, avg=r["avg"], mark=r["mark"]))
        s["qty"] += r["qty"]
    open_tot = dict(total=0.0, stocks=0.0, options=0.0)
    open_by = {o: 0.0 for o in OWNERS}
    explained: dict[tuple, float] = {}
    no_mark, not_held = [], []
    for P in open_pos:
        signed = P.qty * P.sign
        explained[P.key] = explained.get(P.key, 0.0) + signed
        if held is not None and P.key not in held and snap_newer(P.key):
            not_held.append(_desc(P.key))
            continue
        m = _mark(P.key, quotes or {}, (snap_by_key.get(P.key) or {}).get("mark"))
        if m is None:
            no_mark.append(P.sym)
            continue
        v = (m - P.avg) * P.qty * P.mult * P.sign
        kind = _kind(P.sec)
        open_tot["total"] += v
        open_tot[kind] += v
        row = sym_row(P.sym)
        row["open"] += v
        row[kind]["open"] += v
        lots = [(k_[0], q_[0], q_[1] / q_[0]) for k_, q_ in P.lots.items() if q_[0] > 1e-12] \
            or [(P.owner, P.qty, P.avg)]
        for o_, q_, a_ in lots:
            open_by[owner_key(o_)] += (m - a_) * q_ * P.mult * P.sign
            row["owners"].add(owner_key(o_))
    before = []
    for key, s in snap_by_key.items():
        extra = s["qty"] - explained.get(key, 0.0)
        if abs(extra) < 1e-6 or not snap_newer(key):
            continue
        m = _mark(key, quotes or {}, s["mark"])
        if m is None or s["avg"] is None:
            no_mark.append(key[2])
            continue
        mult = 100.0 if key[1] in OPTION_SECS else 1.0
        v = (m - s["avg"]) * extra * mult
        kind = _kind(key[1])
        open_tot["total"] += v
        open_tot[kind] += v
        open_by["app"] += v                         # held from before the journal: bought by the owner
        row = sym_row(key[2])
        row["open"] += v
        row[kind]["open"] += v
        before.append(f"{_desc(key)} ({extra:g})")
    if before:
        gaps.append("Held but not explained by the fills since the journal started (open P&L from IBKR's average "
                    "cost): " + ", ".join(sorted(before)))
    if not_held:
        gaps.append("The fills say these are open but IBKR doesn't hold them (moved, assigned or missed fill) — "
                    "left out of open P&L: " + ", ".join(sorted(set(not_held))))
    if no_mark:
        gaps.append("No price for: " + ", ".join(sorted(set(no_mark))))

    first = min((str(f["t"]) for f in fills if f.get("book") == "real" and f.get("t")), default=None)
    since = ny_date(first).isoformat() if first else None
    out_w = {}
    for w, b in win.items():
        out_w[w] = dict(realized=_r(b["realized"]), fees=_r(b["fees"]),
                        stocks=dict(realized=_r(b["stocks"]["realized"]), n=b["stocks"]["n"],
                                    wins=b["stocks"]["wins"]),
                        options=dict(realized=_r(b["options"]["realized"]), n=b["options"]["n"],
                                     wins=b["options"]["wins"]),
                        system=_r(b["system"]), yours=_r(b["yours"]),
                        by={o: dict(label=OWNER_LABELS[o], realized=_r(x["realized"]), stocks=_r(x["stocks"]),
                                    options=_r(x["options"])) for o, x in b["by"].items()},
                        strategies=[dict(key=k, label=strategy_label(k), realized=_r(v))
                                    for k, v in sorted(b["strategies"].items(), key=lambda kv: kv[1])
                                    if abs(v) >= 0.005])
    rows = []
    for s in syms.values():
        rows.append(dict(symbol=s["symbol"], realized={w: _r(v) for w, v in s["realized"].items()}, open=_r(s["open"]),
                         stocks=dict(realized=_r(s["stocks"]["realized"]), open=_r(s["stocks"]["open"])),
                         options=dict(realized=_r(s["options"]["realized"]), open=_r(s["options"]["open"])),
                         trades=s["trades"], wins=s["wins"], lastClosed=s["lastClosed"],
                         owners=sorted(s["owners"]),
                         by={o: {w: _r(v) for w, v in x.items()} for o, x in s["by"].items()
                             if any(abs(v) >= 0.005 for v in x.values())}))
    keep_syms: set[str] = set()
    for w in WINDOWS:                    # each period's list keeps its own biggest names
        ranked = sorted(rows, key=lambda r: -(abs(r["realized"][w]) + abs(r["open"])))
        keep_syms.update(r["symbol"] for r in ranked[:TOP_SYMBOLS] if r["realized"][w] or r["open"] or w == "all")
    rows = [r for r in rows if r["symbol"] in keep_syms]
    rows.sort(key=lambda r: -(abs(r["realized"]["all"]) + abs(r["open"])))
    lo = max(today - timedelta(days=DAYS_BACK - 1), date.fromisoformat(since) if since else today)
    day_rows = []
    d = lo
    while d <= today:
        v = days.get(d)
        if v or d.weekday() < 5:
            v = v or [0.0, 0.0]
            day_rows.append(dict(d=d.isoformat(), stocks=_r(v[0]), options=_r(v[1]), total=_r(v[0] + v[1])))
        d += timedelta(days=1)
    daily = []                                         # every weekday since the first real fill (+ days with results)
    if since:
        d = date.fromisoformat(since)
        while d <= today:
            if d.weekday() < 5 or d in own_days or d in own_trades:
                od = own_days.get(d) or {}
                ot = own_trades.get(d) or {}
                daily.append(dict(d=d.isoformat(), **{o: _r(od.get(o)) for o in OWNERS},
                                  n={o: (ot.get(o) or [0, 0])[0] for o in OWNERS},
                                  wins={o: (ot.get(o) or [0, 0])[1] for o in OWNERS}))
            d += timedelta(days=1)
    return dict(asOf=now.isoformat(timespec="seconds"), since=since, daily=daily,
                note=("All real accounts, your own IBKR trades and the system's, after fees. A result belongs to "
                      "whoever bought: the system, you through Claude, or you in the IBKR app"
                      + (f", since {since}" if since else "") + ". Realized is booked on the New York day of each "
                      "closing fill; fees on the day they were paid. Open P&L at the latest IBKR price."),
                windows=out_w, open=dict({k: _r(v) for k, v in open_tot.items()},
                                         by={o: _r(v) for o, v in open_by.items()}),
                owners=OWNER_LABELS,
                symbols=rows, days=day_rows, gaps=gaps[:MAX_GAPS])


# ------------------------------------------------------------------ files -> doc
def _owner(intent) -> bool:
    """An order the owner asked for: the chat (meta.asked, not Claude's own meta.auto), their word, or the
    trade-check page. Orders the system made and the owner only tapped stay 'system'."""
    from .owner import owner_ask
    m = (intent or {}).get("meta") or {}
    if m.get("auto") or m.get("claude_decided"):
        return False
    return bool(owner_ask(m) or m.get("owner_word") or m.get("check"))


def strategy_label(k) -> str:
    try:
        from .scorecard import label_of
        return label_of(k) if k and k != "other" else "Not on record"
    except Exception:  # noqa: BLE001
        return str(k)


def owner_lookup(store):
    """ref -> ('system' | 'asked', strategy) for a proposal in the store, ('app', None) for no orderRef."""
    cache: dict = {}

    def owner_of(ref):
        if not ref:
            return ("app", None)
        if ref in cache:
            return cache[ref]
        strat = None
        found = False
        if store is not None:
            try:
                p = store.get(str(ref)) or store.get(str(ref)[:8])
            except Exception:  # noqa: BLE001
                p = None
            if p:
                found = True
                it = p.get("intent") or {}
                strat = (it.get("meta") or {}).get("strategy")
                if not strat:
                    try:
                        from .scorecard import strategy_of
                        strat = strategy_of(it)
                    except Exception:  # noqa: BLE001
                        strat = None
        who = "asked" if found and _owner(it) else "system"
        cache[ref] = (who, strat if found else None)
        return cache[ref]
    return owner_of


def _written_after_close(p: Path, day: str) -> bool:
    """The cache file was last written after that New York day's regular close (13:00 on half days)."""
    try:
        d = date.fromisoformat(day)
        mtime = datetime.fromtimestamp(p.stat().st_mtime, timezone.utc).astimezone(ET)
    except (ValueError, OSError):
        return False
    try:
        from .mcal import close_time
        ct = close_time(d)
    except Exception:  # noqa: BLE001
        ct = None
    if ct is None:
        from datetime import time as _t
        ct = _t(16, 0)
    return mtime.date() > d or (mtime.date() == d and mtime.time() >= ct)


def _local_closes(state: Path) -> dict:
    """Underlying closes already on disk (corrisk's daily cache) — never the network."""
    out: dict = {}
    for p in sorted((Path(state) / "corr").glob("closes-*.json")):
        d = _load(p, {})
        written = p.stem.replace("closes-", "")          # the day the cache was written
        done = _written_after_close(p, written)
        if isinstance(d, dict):
            for s, series in d.items():
                if isinstance(series, dict):
                    # the bar of the day a cache was written is an intraday price unless the file
                    # was written after that day's close
                    out.setdefault(s, {}).update({k: v for k, v in series.items()
                                                  if str(k) < written or (done and str(k) == written)})
    return out


def load_inputs(state, now: datetime | None = None) -> dict:
    state = Path(state)
    j = _load(state / "journal" / "fills.json", {})
    fills = list(j.values()) if isinstance(j, dict) else list(j or [])
    snap = _load(state / "ibkr_live_snapshot.json", None)
    qf = state / "stream" / "quotes.json"
    quotes = {}
    try:
        if _time.time() - qf.stat().st_mtime < QUOTES_FRESH_S:
            quotes = (_load(qf, {}) or {}).get("quotes") or {}
    except OSError:
        quotes = {}
    return dict(fills=fills, snapshot=snap, quotes=quotes, closes=_local_closes(state))


def build_from_state(state, store=None, now: datetime | None = None) -> dict:
    x = load_inputs(state, now)
    return build(x["fills"], owner_lookup(store), x["snapshot"], x["quotes"], x["closes"], now)


def publish(state, store, remote, now=None) -> dict:
    doc = build_from_state(state, store, now)
    try:                                       # the prompts and the evening summary read the last one
        d = Path(state) / "pnl"
        d.mkdir(parents=True, exist_ok=True)
        tmp = d / f"doc.{__import__('os').getpid()}.tmp"
        tmp.write_text(json.dumps({k: doc.get(k) for k in ("asOf", "windows", "open")}))
        tmp.replace(d / "doc.json")
    except Exception as e:  # noqa: BLE001
        print(f"pnl doc file: {e}")
    try:
        remote.publish("pnl", doc)
    except Exception as e:  # noqa: BLE001
        print(f"pnl doc: {e}")
    return doc
