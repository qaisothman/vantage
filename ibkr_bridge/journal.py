"""Trade journal across every account: one list of round trips, each tagged with its account.

Sources
  bridge  every trade the bridge opened: scorecard.json (paper) + scorecard_live.json (real money), with
          strategy, rationale, R and the result against SPY (`edge`) already graded.
  manual  everything else that filled at IBKR (orders the owner places in TWS / the IBKR app). IBKR's API only
          returns about one day of executions, so fills are recorded as they happen into
          .state/journal/fills.json (keyed by execId) and paired FIFO into position lifecycles
          (flat -> open -> flat) per account + contract. A closing fill for a position opened before the log
          started uses IBKR's own realized P&L (it knows the cost basis).

Accounts: active / income / longterm (real, by role from accounts.known) and paper.
The app adds the owner's manual log (Supabase `trades`) on top and stores notes in `journal_notes`.
Doc 'journal' = {asOf, accounts[], trades[]}.
"""
from __future__ import annotations

import json
from datetime import date, datetime
from pathlib import Path

from .accounts import LABEL, mask

JOURNAL_CLIENT_ID = 34
MONTHS = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()


# ------------------------------------------------------------------ helpers
def _num(x) -> float | None:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if v == v and abs(v) < 1e300 else None


def _exp_label(e) -> str:
    s = str(e or "").replace("-", "")
    if len(s) < 8:
        return s
    return f"{int(s[6:8])} {MONTHS[int(s[4:6]) - 1]}"


def option_desc(sym: str, expiry, strike, right, strike2=None) -> str:
    k = f"{float(strike):g}" + (f"/{float(strike2):g}" if strike2 is not None else "")
    return f"{sym} {_exp_label(expiry)} {k}{str(right or '').upper()[:1]}"


# ------------------------------------------------------------------ fills (recorded as they happen)
def fill_row(f, book: str, otypes: dict | None = None) -> dict:
    """ib_async Fill -> plain dict. otypes {permId: orderType} (from completed orders) marks stop-outs."""
    e, c, cr = f.execution, f.contract, f.commissionReport
    return dict(id=e.execId, acct=str(e.acctNumber), book=book, t=e.time.isoformat(), sec=c.secType,
                sym=c.symbol, exp=c.lastTradeDateOrContractMonth or None, k=_num(c.strike) or None,
                right=(c.right or None) if c.secType in ("OPT", "FOP") else None,
                side=e.side, qty=float(e.shares), px=float(e.price),
                mult=float(c.multiplier or 0) or (100.0 if c.secType == "OPT" else 1.0),
                ref=e.orderRef or None, comm=_num(cr.commission) if cr else None,
                realized=_num(cr.realizedPNL) if cr else None,
                perm=getattr(e, "permId", None) or None, otype=(otypes or {}).get(getattr(e, "permId", None)))


def record(path: Path, rows: list[dict]) -> int:
    """Merge fills into the log by execId (commission reports can arrive later). -> new fills."""
    path.parent.mkdir(parents=True, exist_ok=True)
    log = json.loads(path.read_text()) if path.exists() else {}
    new = 0
    for r in rows:
        old = log.get(r["id"])
        if old is None:
            log[r["id"]] = r
            new += 1
        else:
            for k in ("comm", "realized", "otype", "perm"):
                if r.get(k) not in (None, 0) and old.get(k) in (None, 0):
                    old[k] = r[k]
    import os
    tmp = path.with_suffix(f".{os.getpid()}.tmp")        # write then rename, never in place
    tmp.write_text(json.dumps(log))
    tmp.replace(path)
    return new


def collect(cfg, log=print) -> list[dict]:
    """Executions IBKR still remembers, from the live gateway (every real account) and the paper one."""
    from ib_async import IB, ExecutionFilter
    targets = []
    if getattr(cfg.live, "enabled", False):
        targets.append(("real", cfg.live.host, int(cfg.live.port)))
    targets.append(("paper", cfg.host, int(cfg.port)))
    rows = []
    from .broker import live_down_until, REQUEST_TIMEOUT
    for book, host, port in targets:
        if book == "real" and live_down_until(cfg.state_path):   # don't hang on a logged-out Gateway
            continue
        ib = IB()
        ib.RequestTimeout = REQUEST_TIMEOUT
        try:
            ib.connect(host, port, clientId=JOURNAL_CLIENT_ID, readonly=True, timeout=10)
            ib.reqExecutions(ExecutionFilter())
            ib.sleep(1.5)                                    # commission reports follow the executions
            otypes = {}
            try:                                             # order types (STP / TRAIL = a stop-out)
                for tr in ib.reqCompletedOrders(apiOnly=False) + ib.trades():
                    if tr.order.permId:
                        otypes[tr.order.permId] = tr.order.orderType
            except Exception:  # noqa: BLE001
                pass
            rows += [fill_row(f, book, otypes) for f in ib.fills()]
        except Exception as e:  # noqa: BLE001 — a gateway down must not stop the journal
            log(f"journal: {book} fills not read: {e}")
        finally:
            try:
                ib.disconnect()
            except Exception:  # noqa: BLE001
                pass
    return rows


# ------------------------------------------------------------------ manual trades (FIFO lifecycles)
def _key(f) -> tuple:
    return (f["acct"], f["sec"], f["sym"], f.get("exp"), f.get("k"), f.get("right"))


def _account_key(f, roles: dict) -> str:
    if f.get("book") == "paper":
        return "paper"
    return roles.get(str(f["acct"]), "active")


def _manual(L: dict, roles: dict, status: str, mark: float | None, today: date) -> dict:
    f0 = L["first"]
    long_ = L["side"] == "long"
    entry = L["in_val"] / L["in_qty"] if L["in_qty"] else L.get("entry_px")
    exit_ = L["out_val"] / L["out_qty"] if L["out_qty"] else None
    mult = f0["mult"]
    sign = 1 if long_ else -1
    if status == "closed":
        pnl = L["ibkr_pnl"] if L["ibkr_used"] else L["calc_pnl"] - abs(L["comm"])   # IBKR reports fees negative
        qty = L["out_qty"]
    else:
        qty = L["in_qty"] - L["out_qty"]
        pnl = L["calc_pnl"] - abs(L["comm"])
        if mark is not None and entry is not None:
            pnl += (mark - entry) * qty * mult * sign
    capital = (entry or 0) * max(L["in_qty"], qty) * mult
    opened = L["opened"][:10] if L["opened"] else None
    closed = L["closed"][:10] if status == "closed" and L["closed"] else None
    end = date.fromisoformat(closed) if closed else today
    is_opt = f0["sec"] in ("OPT", "FOP")
    return dict(id="m-" + f0["id"], account=_account_key(f0, roles), source="manual", symbol=f0["sym"],
                desc=option_desc(f0["sym"], f0.get("exp"), f0.get("k"), f0.get("right")) if is_opt else f0["sym"],
                kind="option" if is_opt else "stock", side=L["side"], qty=qty,
                entry=round(entry, 4) if entry is not None else None,
                exit=(round(exit_, 4) if exit_ is not None else None) if status == "closed" else mark,
                opened=opened, closed=closed,
                days=(end - date.fromisoformat(opened)).days if opened else None,
                pnl=round(pnl, 2), pnlPct=round(pnl / capital * 100, 1) if capital else None,
                R=None, edge=None, status=status,
                how="closed at IBKR" if status == "closed" else ("open" if mark is not None else "open (no mark)"),
                strategy="Manual", why=None, fees=round(abs(L["comm"]), 2) if L["comm"] else None)


def lifecycles(fills: list[dict], roles: dict, marks: dict | None = None, today: date | None = None) -> list[dict]:
    """FIFO position lifecycles from raw fills (manual = not placed by the bridge)."""
    today = today or date.today()
    marks = marks or {}
    out, book = [], {}

    def new(f, side, qty_open):
        return dict(first=f, side=side, in_qty=0.0, in_val=0.0, out_qty=0.0, out_val=0.0, calc_pnl=0.0,
                    ibkr_pnl=0.0, ibkr_used=False, comm=0.0, opened=f["t"], closed=None)

    for f in sorted(fills, key=lambda x: x["t"]):
        key = _key(f)
        buy = f["side"].upper().startswith("B")
        q, px, mult = float(f["qty"]), float(f["px"]), float(f["mult"])
        rz = _num(f.get("realized"))
        L = book.get(key)
        if L is None:
            if rz not in (None, 0.0):            # closing a position opened before the log started
                side = "short" if buy else "long"
                entry = px - rz / (q * mult) if side == "long" else px + rz / (q * mult)
                L = new(f, side, q)
                L.update(in_qty=q, in_val=entry * q, out_qty=q, out_val=px * q, ibkr_pnl=rz, ibkr_used=True,
                         opened=None, closed=f["t"], comm=_num(f.get("comm")) or 0.0)
                out.append(_manual(L, roles, "closed", None, today))
                continue
            L = book[key] = new(f, "long" if buy else "short", q)
        L["comm"] += _num(f.get("comm")) or 0.0
        adding = buy == (L["side"] == "long")
        if adding:
            L["in_qty"] += q
            L["in_val"] += q * px
            continue
        open_qty = L["in_qty"] - L["out_qty"]
        cq = min(q, open_qty)
        avg = L["in_val"] / L["in_qty"] if L["in_qty"] else px
        L["calc_pnl"] += (px - avg) * cq * mult * (1 if L["side"] == "long" else -1)
        L["out_qty"] += cq
        L["out_val"] += cq * px
        if rz not in (None, 0.0):
            L["ibkr_pnl"] += rz
            L["ibkr_used"] = True
        if L["in_qty"] - L["out_qty"] <= 1e-9:
            L["closed"] = f["t"]
            out.append(_manual(L, roles, "closed", None, today))
            del book[key]
            left = q - cq
            if left > 1e-9:                      # flipped through zero: the rest opens the other way
                g = dict(f, qty=left, realized=None, comm=0.0)
                N = book[key] = new(g, "long" if buy else "short", left)
                N["in_qty"], N["in_val"] = left, left * px
    for key, L in book.items():
        out.append(_manual(L, roles, "open", marks.get(key[1:]), today))
    return out


# ------------------------------------------------------------------ bridge trades
def _bridge_desc(t: dict) -> tuple[str, str, str]:
    it, ty, sym = t["intent"], t["type"], t["symbol"]
    if ty == "put_spread_open":
        return option_desc(sym, it["expiry"], it["short_strike"], "P", it["long_strike"]), "spread", "short"
    if ty in ("csp_open", "cc_open"):
        return option_desc(sym, it["expiry"], it["strike"], "P" if ty == "csp_open" else "C"), "option", "short"
    if ty == "option_buy":
        return option_desc(sym, it["expiry"], it["strike"], it.get("right")), "option", "long"
    if ty == "debit_spread_open":                # system debit spreads are filed as 'spread', not 'stock'
        return (option_desc(sym, it.get("expiry"), it.get("long_strike"), it.get("right"), it.get("short_strike")),
                "spread", "long")
    return sym, "stock", "long"


def bridge_trades(graded: list[dict], book: str, roles: dict) -> list[dict]:
    out = []
    for t in graded:
        if t.get("status") not in ("open", "closed"):
            continue
        it = t["intent"]
        desc, kind, side = _bridge_desc(t)
        acct = "paper" if book == "paper" else roles.get(str(it.get("ibkr_account") or ""), "active")
        ex = t.get("exit") or {}
        how = ex.get("how") or t["status"]
        if ex.get("rule"):
            how += f" ({ex['rule']})"
        cap = _num(t.get("capital"))
        out.append(dict(id="b-" + str(t["id"]), account=acct, source="bridge", symbol=t["symbol"], desc=desc,
                        kind=kind, side=side, qty=t["qty"], entry=_num(t.get("entry")), exit=_num(ex.get("px")),
                        opened=t.get("entry_date"), closed=t.get("exit_date") if t["status"] == "closed" else None,
                        days=t.get("days"), pnl=_num(t.get("pnl")),
                        pnlPct=round(t["pnl"] / cap * 100, 1) if cap and _num(t.get("pnl")) is not None else None,
                        R=_num(t.get("R")), edge=_num(t.get("edge")), status=t["status"], how=how,
                        strategy=t.get("label"), why=(it.get("rationale") or None) and str(it["rationale"])[:400],
                        fees=None))
    return out


# ------------------------------------------------------------------ doc
def _marks(state: Path) -> dict:
    """Last known prices of held contracts: key (sec, sym, expiry, strike, right) -> price."""
    m = {}
    for name, keyname in (("ibkr_live_snapshot.json", "all_positions"), ("ibkr_snapshot.json", None)):
        p = state / name
        if not p.exists():
            continue
        try:
            d = json.loads(p.read_text())
        except Exception:  # noqa: BLE001
            continue
        rows = d.get(keyname) if keyname else (d.get("account") or {}).get("positions")
        for r in rows or []:
            k = (r.get("sec_type"), r.get("symbol"), r.get("expiry"), _num(r.get("strike")) or None, r.get("right"))
            if _num(r.get("market_price")):
                m[k] = float(r["market_price"])
    return m


def build(state: Path, bridge_refs: set[str], roles: dict, today: date, now_iso: str) -> dict:
    trades = []
    for name, book in (("scorecard.json", "paper"), ("scorecard_live.json", "real")):
        p = state / name
        if p.exists():
            trades += bridge_trades(json.loads(p.read_text()).get("trades") or [], book, roles)
    fp = state / "journal" / "fills.json"
    fills = list(json.loads(fp.read_text()).values()) if fp.exists() else []
    manual = [f for f in fills if not (f.get("ref") and f["ref"] in bridge_refs)]
    trades += lifecycles(manual, roles, _marks(state), today)
    trades.sort(key=lambda x: (x.get("closed") or "9999", x.get("opened") or ""), reverse=True)
    accounts = [dict(key=role, label=LABEL[role], book="real", id=mask(acct)) for acct, role in roles.items()]
    for role in ("active", "income", "longterm"):
        if role not in {a["key"] for a in accounts}:
            accounts.append(dict(key=role, label=LABEL[role], book="real", id=None))
    accounts.sort(key=lambda a: ("active", "income", "longterm").index(a["key"]))
    accounts.append(dict(key="paper", label=LABEL["paper"], book="paper", id=None))
    since = min((f["t"][:10] for f in fills), default=None)
    return dict(asOf=now_iso, accounts=accounts, trades=trades, fillsSince=since,
                note="Bridge trades come graded from the scorecard. Your own IBKR trades are recorded from the "
                     "moment the journal started" + (f" ({since})" if since else "") + ".")


def run(bridge, remote=None, now: datetime | None = None, log=print, collect_fn=None) -> dict:
    from .store import ET, now_utc
    now = now or now_utc()
    state = bridge.cfg.state_path
    try:
        rows = (collect_fn or collect)(bridge.cfg, log)
        n = record(state / "journal" / "fills.json", rows)
        if n:
            log(f"journal: {n} new fill(s)")
    except Exception as e:  # noqa: BLE001
        log(f"journal: fills skipped: {e}")
    refs = {r[0] for r in bridge.store.db.execute("SELECT id FROM proposals").fetchall()}
    doc = build(state, refs, bridge.live_accounts(), now.astimezone(ET).date(), now.isoformat(timespec="minutes"))
    if remote is not None:
        remote.publish("journal", doc)
    return doc
