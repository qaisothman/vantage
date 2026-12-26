"""
Broker adapters.

IBKRBroker  talks to IB Gateway / TWS through ib_async. Refuses live accounts.
FakeBroker  in-memory stand-in used by tests and `--fake` dry runs.

Every order carries orderRef = proposal id, so fills can be matched back to
the proposal across reconnects.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

from .models import AccountState, Position


REQUEST_TIMEOUT = 30.0     # seconds any blocking IBKR request may take before it raises
STATUS_CACHE_S = 20         # one completed-orders pull per refresh pass (statuses)

class LiveAccountRefused(RuntimeError):
    pass


class Refused(RuntimeError):
    """IBKR said no to the order."""


def has_stop_order(intent: dict, live: bool) -> bool:
    """Does this buy go to IBKR together with its stop? (a real-money buy of a long-term fund has none)"""
    return intent.get("type") == "stock_buy" and not (live and intent.get("purpose") == "core")


# A protective stop is a STP LMT: floor = trigger - max(STOP_BUFFER_PCT, half a daily range), at most STOP_BUFFER_MAX.
# IBKR cancels a stop-limit whose limit is "too far through" the stop (it refuses about 3%).
STOP_BUFFER_PCT = 0.01
STOP_BUFFER_MAX = 0.02
STOP_HOURS = "regular hours (a wider emergency line is watched outside them)"


def stop_limit_price(trigger: float, intent: dict | None = None) -> float:
    """Limit of a protective STP LMT: once triggered it sells at the trigger or better, down to this floor. A gap
    below the floor leaves it resting; stopchase.py then sells. Stops rest for REGULAR HOURS only, so a thin
    after-hours print can't sell a position; outside them extstop.py / gapguard.night watch a wider line."""
    trig = float(trigger)
    atr = None
    try:
        atr = float(((intent or {}).get("meta") or {}).get("stop", {}).get("atr") or 0) or None
    except (TypeError, ValueError, AttributeError):
        atr = None
    buf = max(STOP_BUFFER_PCT * trig, 0.5 * (atr or 0.0))
    buf = min(buf, STOP_BUFFER_MAX * trig)
    return round(trig - buf, 2)


def describe(intent: dict) -> list[str]:
    """Human-readable description of exactly what will be sent."""
    t, s, q, lim = intent["type"], intent["symbol"].upper(), int(intent["qty"]), float(intent["limit"])
    where = f" · {intent['ibkr_label']} account" if intent.get("ibkr_label") else ""
    money = "SIMULATED" if str(intent.get("ibkr_account") or "").startswith("SIM") else "REAL MONEY"   # sim/guard.py
    note = [f"  ({(intent.get('meta') or {})['route_note']})"] if (intent.get("meta") or {}).get("route_note") else []
    if intent.get("account") == "live" and intent.get("purpose") == "sleeve":
        base = {k: v for k, v in intent.items() if k not in ("account", "purpose", "ibkr_label", "meta")}
        return [f"LIVE ACCOUNT — {money}{where}"] + note + describe({**base, "meta": {
            k: v for k, v in (intent.get("meta") or {}).items() if k != "route_note"}})
    if intent.get("account") == "live":
        ccy = intent.get("currency", "USD")
        side = "BUY" if t == "stock_buy" else "SELL"
        return [f"LIVE ACCOUNT — {money}{where}"] + note + [
                f"{side} {q} {s} ({intent.get('exchange', 'SMART')}) LMT {lim:.2f} {ccy} DAY ≈ {q * lim:,.0f} {ccy}"]
    if t == "stock_buy":
        tif = "GTC (rests until filled)" if intent.get("tif") == "GTC" else "DAY"
        trig = float(intent.get("server_stop") or intent["stop"])
        return [f"BUY {q} {s} LMT {lim:.2f} {tif}, day + extended hours",
                f"  + protective SELL {q} {s} STP {trig:.2f} LMT {stop_limit_price(trig, intent):.2f} GTC, {STOP_HOURS}"]
    if t == "stock_stop":
        trig = float(intent["stop"])
        floor = lim if lim < trig else stop_limit_price(trig, intent)
        if intent.get("add_only"):                   # a top-up for shares with no stop
            return [f"PROTECTIVE SELL {q} {s} STP {trig:.2f} LMT {floor:.2f} GTC, {STOP_HOURS}",
                    f"  (ADDED for {s} shares that have no stop; the stop already working stays as it is — IBKR's own "
                    "count decides how many, never more than no order covers)"]
        return [f"PROTECTIVE SELL {q} {s} STP {trig:.2f} LMT {floor:.2f} GTC, {STOP_HOURS}",
                "  (replaces any working stop on these shares)"]
    if t == "stock_cover":
        return [f"BUY TO COVER {q} {s} LMT {lim:.2f} DAY, day + extended hours",
                "  (closes a short position; never buys more than is short)"]
    if t == "stock_sell":
        extra = ["  (first cancels the working stop on these shares so it can't sell short later)"] \
            if intent.get("cancel_stops") else []
        if intent.get("cancel_stops_of"):
            extra = ["  (first cancels only the stop that came with these shares; other stops on the name stay)"]
        if intent.get("keep_qty") is not None:
            extra = [f"  (first shrinks the working stop to the {int(intent['keep_qty'])} shares that stay)"]
        if intent.get("overnight"):
            return [f"OVERNIGHT SESSION · SELL {q} {s} LMT {lim:.2f} (IBKR overnight venue, 20:00-03:50 New York)"] + extra
        return [f"SELL {q} {s} LMT {lim:.2f} DAY, day + extended hours"] + extra
    if t == "csp_open":
        return [f"SELL {q} {s} {intent['expiry']} {float(intent['strike']):g}P LMT {lim:.2f} credit DAY "
                f"(cash-secured: ${float(intent['strike'])*100*q:,.0f})"]
    if t == "cc_open":
        return [f"SELL {q} {s} {intent['expiry']} {float(intent['strike']):g}C LMT {lim:.2f} credit DAY "
                f"(covered by {q * 100} shares you hold)"]
    if t == "option_buy":
        from .optprotect import describe as protect_lines
        r = str(intent["right"]).upper()[:1]
        return [f"BUY {q} {s} {intent['expiry']} {float(intent['strike']):g}{r} LMT {lim:.2f} DAY "
                f"(max loss = premium ${lim * 100 * q:,.0f})"] + protect_lines(intent)
    if t == "option_close":
        return [f"CLOSE {q} {s} {intent['expiry']} {float(intent['strike']):g}{intent['right'].upper()} LMT {lim:.2f} DAY"]
    if t == "option_roll":
        r = intent["right"].upper()[:1]
        return [f"ROLL {q}x {s}: BUY BACK {intent['expiry']} {float(intent['strike']):g}{r} / SELL "
                f"{intent['new_expiry']} {float(intent['new_strike']):g}{r} for {lim:.2f} net CREDIT DAY (one combo order)"]
    if t in ("debit_spread_open", "debit_spread_close"):
        r = str(intent["right"]).upper()[:1]
        lo_k, sh_k = float(intent["long_strike"]), float(intent["short_strike"])
        name = "CALL" if r == "C" else "PUT"
        if t == "debit_spread_open":
            return [f"{name} DEBIT SPREAD {q}x {s} {intent['expiry']}: BUY {lo_k:g}{r} / SELL {sh_k:g}{r} "
                    f"for {lim:.2f} debit DAY (max loss ${lim * 100 * q:,.0f}, max gain "
                    f"${(abs(sh_k - lo_k) - lim) * 100 * q:,.0f}) — one combo order"]
        return [f"CLOSE {name} DEBIT SPREAD {q}x {s} {intent['expiry']}: SELL {lo_k:g}{r} / BUY {sh_k:g}{r} "
                f"for {lim:.2f} credit DAY — one combo order (never one leg alone)"]
    hi, lo = float(intent["short_strike"]), float(intent["long_strike"])
    if t == "put_spread_open":
        return [f"PUT CREDIT SPREAD {q}x {s} {intent['expiry']}: SELL {hi:g}P / BUY {lo:g}P "
                f"for {lim:.2f} credit DAY (max loss ${(hi-lo-lim)*100*q:,.0f})"]
    return [f"CLOSE PUT SPREAD {q}x {s} {intent['expiry']}: BUY {hi:g}P / SELL {lo:g}P for {lim:.2f} debit DAY"]


# --------------------------------------------------------------------- IBKR
def _client_id(base: int) -> int:
    """The watcher keeps the configured client id; every other process (the desk, stop check, agentic, CLI runs in
    the daily container) gets its own, or IBKR refuses the second connection ("client id is already in use")."""
    import os
    import sys
    if "watch" in sys.argv[1:3] or "protectd" in sys.argv[1:3]:
        # the watcher (`remote watch`) and the protect process (`protectd`) share the order-owning client id: IBKR
        # lets only the client id that placed an order modify or cancel it. locks.client_lock keeps them to one
        # connection at a time.
        return base
    return base + 200 + os.getpid() % 700


CLIENT_LOCK_WAIT = 45        # s — the lock holder's connection is short (a refresh, one order, one stop move)


LIVE_SLOW_CONNECT_S = 25
LIVE_DOWN_S = 600


def _live_down_path(state):
    from pathlib import Path
    return Path(state) / "live_down_until"


def mark_live_down(state, seconds: int = LIVE_DOWN_S) -> None:
    """Mark the live Gateway as logged out for `seconds`. Without the mark every live connection spends ~50 s on
    timed-out startup requests, and app requests (chains, reads) wait behind them."""
    import time as _t
    try:                                         # weekends/holidays nobody re-logs it — pause an hour,
        from . import mcal                       # not 10 min (each slow try costs the app's chain read ~50 s)
        from .store import ET, now_utc
        if seconds == LIVE_DOWN_S and not mcal.is_trading_day(now_utc().astimezone(ET).date()):
            seconds = 3600
    except Exception:  # noqa: BLE001
        pass
    try:
        _live_down_path(state).write_text(str(_t.time() + seconds))
    except Exception:  # noqa: BLE001
        pass


def live_down_until(state) -> str | None:
    """'HH:MM UTC' while live reads are paused, else None."""
    import time as _t
    try:
        until = float(_live_down_path(state).read_text())
    except Exception:  # noqa: BLE001
        return None
    if until <= _t.time():
        return None
    return _t.strftime("%H:%M UTC", _t.gmtime(until))



class IBKRBroker:
    def __init__(self, cfg, readonly: bool = True, live: bool = False, account: str | None = None):
        """live: one of your configured real accounts (accounts.known) — `account` picks which
        (default: the active account). Every order and read is scoped to that account."""
        from ib_async import IB   # imported lazily so tests don't need it
        self.ib = IB()
        self.cfg = cfg
        self.live = live
        if live:
            if not cfg.live.enabled:
                raise LiveAccountRefused("live trading is off (live.enabled in ibkr.json)")
            host, port, cid = cfg.live.host, int(cfg.live.port), int(cfg.live.client_id)
            down = live_down_until(cfg.state_path)
            if down:                                   # see mark_live_down
                raise RuntimeError(f"live Gateway not answering (logged out?) — next try after {down}")
        else:
            host, port, cid = cfg.host, int(cfg.port), int(cfg.client_id)
        shared = _client_id(cid) == cid
        cid = _client_id(cid)
        self._lock = None
        if shared:                            # watcher + protect: one connection at a time (locks.py)
            from .locks import acquire, client_lock
            self._lock = acquire(client_lock(cfg.state_path, port, cid), wait=CLIENT_LOCK_WAIT,
                                 note=" ".join(__import__("sys").argv[1:3]))
            if self._lock is None:
                raise RuntimeError(f"IBKR client {cid} is busy in another Vantage process (waited {CLIENT_LOCK_WAIT}s)")
        try:
            self._init_connected(host, port, cid, readonly, live, account, cfg)
        except BaseException:
            try:
                self.ib.disconnect()
            except Exception:  # noqa: BLE001
                pass
            self._unlock()
            raise

    def _unlock(self):
        if getattr(self, "_lock", None):
            from .locks import release
            release(self._lock)
            self._lock = None

    def _init_connected(self, host, port, cid, readonly, live, account, cfg):
        import time as _t
        t0 = _t.time()
        self.ib.connect(host, port, clientId=cid, readonly=readonly, timeout=10)
        if live and _t.time() - t0 > LIVE_SLOW_CONNECT_S:
            # the API port answers but IBKR's startup requests (positions, account updates, executions) all timed
            # out = the Gateway is up but logged out. Stop knocking for a while so the watcher keeps its loop.
            mark_live_down(cfg.state_path)
            raise RuntimeError("live Gateway answered but returned nothing (logged out?) — pausing live reads 10 min")
        # ib_async waits forever by default: one qualifyContracts that IBKR never answers would freeze the whole
        # watcher (guard, crash protocol, stops). Every blocking request gives up after REQUEST_TIMEOUT.
        self.ib.RequestTimeout = REQUEST_TIMEOUT
        accts = self.ib.managedAccounts()
        if live:
            from .accounts import known
            want = str(account or cfg.live.account)
            if want not in known(cfg.live):
                self.ib.disconnect()
                raise LiveAccountRefused(f"{want} is not one of the configured real accounts — refusing")
            if want not in accts:
                self.ib.disconnect()
                raise LiveAccountRefused(f"the live Gateway is logged in to {accts}, not {want} — refusing")
            self.account = want
        else:
            self.account = cfg.account or (accts[0] if accts else "")
            if self.account and not self.account.upper().startswith("DU"):
                self.ib.disconnect()
                raise LiveAccountRefused(f"the paper port is logged in to {self.account}, a LIVE account — refusing")
        if not self.account:
            raise RuntimeError("Connected, but IBKR reported no managed accounts")

    def close(self):
        try:
            self.ib.disconnect()
        finally:
            self._unlock()

    def executions(self) -> list[dict]:
        """Today's IBKR executions for this account (any client, any session incl. after hours)."""
        from ib_async import ExecutionFilter
        out = []
        for f in self.ib.reqExecutions(ExecutionFilter(acctCode=self.account)):
            e = f.execution
            out.append(dict(symbol=f.contract.symbol, sec_type=f.contract.secType, side=e.side, shares=float(e.shares),
                            price=float(e.price), ref=e.orderRef or "", time=e.time.isoformat() if e.time else ""))
        return out

    def cancel_ref(self, ref: str, entry_only: bool = False) -> int:
        """Cancel every still-working order carrying this proposal ref (e.g. an orphaned stop).
        entry_only: cancel only the BUY entry — never the attached protective stop. A buy can fill just before the
        cancel, and cancelling its stop too would leave the shares unprotected. If the entry is no longer working
        (filled), nothing is cancelled and 0 comes back."""
        if not self.live and not self.account.startswith("DU"):
            raise LiveAccountRefused(f"{self.account} is a live account; this connection is for paper")
        live = [tr for tr in self.ib.reqAllOpenOrders() if tr.order.orderRef == ref
                and tr.orderStatus.status not in ("Cancelled", "ApiCancelled", "Inactive", "Filled")]
        if entry_only:
            live = [tr for tr in live if tr.order.action == "BUY"]
        for tr in live:
            self.ib.cancelOrder(tr.order)
        if live:
            self.ib.sleep(2)
        return len(live)

    def cancel_orphan_stop(self, sym: str, perm_id=None, order_id=None) -> tuple[int, str]:
        """Cancel ONE resting SELL stop on a stock this account no longer holds (a leftover bracket stop that fires on
        0 shares opens a short). Everything is re-checked here on fresh IBKR data and any doubt
        means nothing is done. -> (1, "done") only when it is gone, else (0, why):
          held / working_buy / not_found / unknown   nothing to hand over (not a leftover, or can't tell)
          hand / other_client / other_account / still_alive / not_a_stop   a leftover the system can't remove itself"""
        dead = ("Cancelled", "ApiCancelled", "Inactive", "Filled")
        try:
            held = sum(float(p.position) for p in self.ib.reqPositions()
                       if p.account == self.account and p.contract.symbol == sym and p.contract.secType == "STK")
        except Exception:  # noqa: BLE001 — unknown is not "0 held"
            return 0, "unknown"
        if held > 1e-9:
            return 0, "held"
        everything = self.ib.reqAllOpenOrders()
        open_buys = {tr.order.orderId for tr in everything if tr.contract.symbol == sym and tr.order.action == "BUY"
                     and tr.orderStatus.status not in dead}
        mine = getattr(getattr(self.ib, "client", None), "clientId", None)
        hit, seen = [], set()
        for tr in everything:                          # IBKR may list one order twice: one per permId
            if not ((perm_id and tr.order.permId == perm_id) or (not perm_id and order_id and tr.order.orderId == order_id)):
                continue
            k = tr.order.permId or ("id", tr.order.orderId)
            if k not in seen:
                seen.add(k)
                hit.append(tr)
        if len(hit) != 1:
            return 0, "not_found" if not hit else "unknown"
        tr = hit[0]
        o = tr.order
        if tr.orderStatus.status in dead:
            return 0, "not_found"
        if o.parentId and o.parentId in open_buys:
            return 0, "working_buy"
        if (tr.contract.symbol != sym or tr.contract.secType != "STK" or o.action != "SELL"
                or o.orderType not in ("STP", "STP LMT", "TRAIL", "TRAIL LIMIT")):
            return 0, "not_a_stop"
        if not o.orderRef or not o.orderId:
            return 0, "hand"
        if o.account != self.account:
            return 0, "other_account"
        if mine is not None and o.clientId != mine:
            return 0, "other_client"
        self.ib.cancelOrder(o)
        self.ib.sleep(2)
        alive = [t for t in self.ib.reqAllOpenOrders() if t.order.permId == o.permId
                 and t.orderStatus.status not in dead + ("PendingCancel",)]
        return (0, "still_alive") if alive else (1, "done")

    def account_state(self) -> AccountState:
        ib, acct = self.ib, self.account
        summ = {v.tag: v for v in ib.accountSummary(acct)}
        vals = ib.accountValues(acct)
        base = summ["NetLiquidation"].currency if "NetLiquidation" in summ else "USD"
        rates = {v.currency: float(v.value) for v in vals if v.tag == "ExchangeRate" and v.value}
        usd_rate = rates.get("USD", 1.0) or 1.0          # 1 USD = usd_rate units of base
        to_usd = (lambda x: x / usd_rate) if base != "USD" else (lambda x: x)
        usd_cash = next((float(v.value) for v in vals if v.tag == "CashBalance" and v.currency == "USD"), None)
        f = lambda tag: float(summ[tag].value) if tag in summ else 0.0
        positions = []
        if not ib.portfolio(acct):
            # One login over several accounts: the gateway only streams portfolio values (with market prices)
            # for the account subscribed to — subscribe this one, give it a moment.
            try:
                # low-level, non-blocking subscribe: ib.reqAccountUpdates() waits for "download end" with no
                # timeout and can freeze the whole watcher
                ib.client.reqAccountUpdates(True, acct)
                ib.sleep(2.0)
            except Exception:  # noqa: BLE001
                pass
        for it in ib.portfolio(acct):
            c = it.contract
            if c.secType not in ("STK", "OPT"):
                continue
            is_opt = c.secType == "OPT"
            positions.append(Position(
                symbol=c.symbol, sec_type=c.secType, qty=float(it.position),
                avg_cost=float(it.averageCost) / (100 if is_opt else 1),
                market_price=float(it.marketPrice or 0),
                expiry=(c.lastTradeDateOrContractMonth or None) if is_opt else None,
                strike=float(c.strike) if is_opt else None,
                right=(c.right[:1] if c.right else None) if is_opt else None,
                currency=c.currency or None))
        # With one login over several accounts, portfolio() only fills for the account the gateway streams;
        # positions() covers every account — add whatever portfolio() missed (no market price there).
        try:
            have = {(p.symbol, p.sec_type, p.expiry, p.strike, p.right) for p in positions}
            for it in ib.positions(acct):
                c = it.contract
                if c.secType not in ("STK", "OPT") or not it.position:
                    continue
                is_opt = c.secType == "OPT"
                k = (c.symbol, c.secType, (c.lastTradeDateOrContractMonth or None) if is_opt else None,
                     float(c.strike) if is_opt else None, (c.right[:1] if c.right else None) if is_opt else None)
                if k in have:
                    continue
                cost = float(it.avgCost) / (100 if is_opt else 1)
                positions.append(Position(symbol=c.symbol, sec_type=c.secType, qty=float(it.position),
                                          avg_cost=cost, market_price=cost,       # no live price here: cost
                                          expiry=k[2], strike=k[3], right=k[4], currency=c.currency or None))
        except Exception:  # noqa: BLE001
            pass
        return AccountState(
            account_id=acct,
            net_liq=to_usd(f("NetLiquidation")),
            # USD stocks/puts must be paid in USD; other-currency cash would create an FX loan.
            cash=usd_cash if usd_cash is not None else to_usd(f("TotalCashValue")),
            available_funds=to_usd(f("AvailableFunds")),
            positions=positions,
            ts=datetime.now(timezone.utc).isoformat())

    def open_orders(self) -> list[dict]:
        """Every working order on the account, including ones placed by hand in TWS."""
        out = []
        seen = set()
        for tr in self.ib.reqAllOpenOrders():
            o, c = tr.order, tr.contract
            if tr.orderStatus.status in ("Cancelled", "ApiCancelled", "Inactive", "Filled"):
                continue
            if o.account and o.account != self.account:      # another of your accounts
                continue
            if o.permId and o.permId in seen:
                continue
            seen.add(o.permId)
            aux = float(o.auxPrice) if o.auxPrice and o.auxPrice < 1e300 else None    # the library's prices are Decimal
            d = dict(order_id=o.orderId, perm_id=o.permId, client_id=o.clientId, symbol=c.symbol, account=o.account,
                     sec_type=c.secType, action=o.action, type=o.orderType, qty=float(o.totalQuantity),
                     stop=aux, limit=float(o.lmtPrice) if o.lmtPrice and o.lmtPrice < 1e300 else None,
                     tif=o.tif, ref=o.orderRef, status=tr.orderStatus.status, oca=o.ocaGroup or None,
                     conditional=bool(o.conditions), parent=o.parentId or None, outside_rth=bool(o.outsideRth),
                     filled=float(getattr(tr.orderStatus, "filled", 0) or 0))
            if c.secType == "OPT":
                d.update(expiry=c.lastTradeDateOrContractMonth, strike=float(c.strike), right=c.right)
            out.append(d)
        return out

    def _ours(self, tr) -> bool:
        """Placed by this very client: its cancel was accepted for sending and can only be late, not refused."""
        mine = getattr(getattr(self.ib, "client", None), "clientId", None)
        return mine is not None and getattr(tr.order, "clientId", None) == mine

    def _cancel_stops(self, sym: str, ref: str | None = None, perm: int | None = None):
        """Before selling a position, remove its protective stop(s). A stop left behind
        on shares that are gone would SELL SHORT if it triggered.
        ref: only the stops that carry this order reference (the bracket stop of ONE buy): a strategy sells
        its own shares while the owner holds the same stock with another stop."""
        everything = self.ib.reqAllOpenOrders()
        working = ("Cancelled", "ApiCancelled", "Inactive", "Filled")
        # Stops ATTACHED to buys still waiting to fill protect FUTURE shares, not the held
        # ones: leave them alone. Cancelling them would let those buys fill with no stop at all.
        open_buys = {tr.order.orderId for tr in everything if tr.contract.symbol == sym and tr.order.action == "BUY"
                     and tr.orderStatus.status not in working}
        stops = [tr for tr in everything
                 if tr.contract.symbol == sym and tr.contract.secType == "STK" and tr.order.action == "SELL"
                 and (not tr.order.account or tr.order.account == self.account)
                 and tr.order.orderType in ("STP", "STP LMT", "TRAIL", "TRAIL LIMIT")
                 and tr.orderStatus.status not in working
                 and not (tr.order.parentId and tr.order.parentId in open_buys)
                 and (ref is None or str(tr.order.orderRef or "") == str(ref))
                 and (perm is None or tr.order.permId == int(perm))]      # exactly one stop order
        if stops:                                   # snapshot FIRST, then f0: a fill during the read counts once
            self._snap_pos()
        f0 = {tr.order.permId: float(getattr(tr.orderStatus, "filled", 0) or 0) for tr in stops}
        for tr in stops:
            self.ib.cancelOrder(tr.order)
        if stops:
            perms = {t.order.permId for t in stops}
            for k in range(3):                           # a cancel can take more than 2 s to land
                self.ib.sleep(2)
                alive = [tr for tr in self.ib.reqAllOpenOrders() if tr.order.permId in perms
                         and tr.orderStatus.status not in ("Cancelled", "ApiCancelled", "Inactive", "Filled")]
                pend = [tr for tr in alive if tr.orderStatus.status == "PendingCancel" or self._ours(tr)]
                if not pend:
                    break
            gone = {t.order.permId for t in alive}
            self._note_undo("stk", sym, [tr for tr in stops if tr.order.permId not in gone], f0=f0)
            if any(tr.orderStatus.status == "PendingCancel" or self._ours(tr) for tr in alive):
                raise RuntimeError(f"{sym}'s stop is still being cancelled at IBKR — nothing sent. {self.NO_STOP} may be "
                                   f"the case on {sym} in a moment — CHECK it")
            if alive:
                raise RuntimeError(f"could not cancel {len(alive)} stop order(s) on {sym} (probably placed "
                                   f"by hand in TWS) — cancel them there first, then approve again")

    def _resize_stops(self, sym: str, qty: int):
        """Partial sell (overnight.py trims): shrink the resting protective stop(s) to the shares that stay,
        BEFORE the sell goes in, so a stop can never sell more than is held."""
        # The stops that stay must add up to `qty`: the highest triggers are kept, the rest shrink or go.
        # Shrinking each stop on its own is not enough: three stops of 4 + 4 + 6 would all stay whole after
        # selling 7 of 14 (stops for 14 on 7 held = short 7 if they fill).
        everything = self.ib.reqAllOpenOrders()
        dead = ("Cancelled", "ApiCancelled", "Inactive", "Filled")
        open_buys = {tr.order.orderId for tr in everything
                     if tr.order.action == "BUY" and tr.orderStatus.status not in dead
                     and tr.contract.symbol == sym}
        seen, stops = set(), []
        for tr in everything:
            o = tr.order
            if (tr.contract.symbol == sym and tr.contract.secType == "STK" and o.action == "SELL"
                    and (not o.account or o.account == self.account)
                    and o.orderType in ("STP", "STP LMT", "TRAIL", "TRAIL LIMIT")
                    and tr.orderStatus.status not in dead
                    and not (o.parentId and o.parentId in open_buys)      # a waiting bid's stop covers no held share
                    and (o.permId or ("id", o.orderId)) not in seen):      # (unacknowledged orders have no permId yet)
                seen.add(o.permId or ("id", o.orderId))
                stops.append(tr)
        left = max(int(qty), 0)
        if stops:
            self._snap_pos()
        trig = lambda o: float((getattr(o, "trailStopPrice", 0) if "TRAIL" in str(o.orderType) else o.auxPrice) or 0)
        for tr in sorted(stops, key=lambda t: -trig(t.order)):
            o = tr.order
            want = int(min(float(o.totalQuantity), left))
            left -= want
            if want <= 0:
                self._note_undo("stk", sym, [tr])
                self.ib.cancelOrder(o)
            elif want < float(o.totalQuantity):
                self._note_undo("stk", sym, [tr], resized_from=int(float(o.totalQuantity)))
                o.totalQuantity = want
                o.transmit = True
                self.ib.placeOrder(tr.contract, o)
        self.ib.sleep(1)

    # ------------------------------------------------------------------ put the old protection back
    # Every swap of a stop or an option exit cancels the old order FIRST and only then sends the new one. IBKR can
    # refuse the new one (a stop-limit floor "too far through", a bad price, a dropped connection, a rejected
    # sell), and the holding would sit with no stop until the next refresh finds it. The new one can't go first:
    # IBKR margins every extra resting SELL on an option as a naked short, and two stops on a stock can BOTH fire.
    # So the old orders are remembered when they are cancelled and put back exactly as they were whenever nothing
    # new is working, and never for more than is held now minus what other resting SELL orders already cover.
    _DEAD = ("Cancelled", "ApiCancelled", "Inactive")
    NO_STOP = "NO STOP at IBKR"            # service._with_broker rings a push on this text

    @staticmethod
    def _warning_only(tr) -> bool:
        """ib_async marks an order 'ValidationError' for warnings too (399 "won't be placed until 09:30", 2109
        outside-hours attribute, 10349) — the order IS working."""
        errs = [e for e in (tr.log or []) if getattr(e, "errorCode", 0)]
        return tr.orderStatus.status == "ValidationError" and bool(errs) and all(
            e.errorCode in (399, 2109, 10349) or str(e.message).lstrip().lower().startswith("warning")
            or "Warning:" in str(e.message) for e in errs)

    def _refused(self, tr) -> bool:
        st = tr.orderStatus.status
        return st in self._DEAD or (st == "ValidationError" and not self._warning_only(tr))

    def _guarded(self, fn, *a, **k):
        """Run an order call; if it raises after cancelling / shrinking protection, put that protection back."""
        self._undo_reset()
        self._pos0 = self._pos0_done = None
        sent, real = [], self.ib.placeOrder

        def rec(c, o):
            if getattr(o, "orderRef", None) == getattr(self, "_placing", None):
                self._left = True                        # from here on the order may be at IBKR
            tr = real(c, o)
            sent.append(tr)
            return tr
        self.ib.placeOrder = rec
        try:
            out = fn(*a, **k)
        except Exception as e:  # noqa: BLE001
            self.ib.placeOrder = real
            mod = {id(u["trade"].order) for u in (getattr(self, "_undo", None) or []) if u["resized"]}
            try:
                line = self._restore([tr for tr in sent if id(tr.order) not in mod])
            except Exception as e2:  # noqa: BLE001 — never hide the first error behind the second
                self._undo = []
                line = f" — COULD NOT put the old stop back ({e2}). {self.NO_STOP} may be the case now"
            if not line:
                raise
            try:
                err = type(e)(str(e) + line)
            except Exception:  # noqa: BLE001
                err = RuntimeError(str(e) + line)
            raise err from e
        finally:
            if self.ib.placeOrder is rec:
                self.ib.placeOrder = real
        self._undo_reset()
        return out

    def place(self, intent: dict, ref: str) -> list[str]:
        """Refused = IBKR said no. Unconfirmed = the order may be there and IBKR's answer is missing. Any other error
        came before the order left."""
        from .sending import Unconfirmed
        self._placing, self._left = ref, False
        try:
            return self._guarded(self._place_body, intent, ref)
        except (Refused, Unconfirmed):
            raise
        except Exception as e:  # noqa: BLE001
            if self._left:
                raise Unconfirmed(f"IBKR didn't confirm the order ({str(e) or type(e).__name__}). It is looked up there "
                                  f"and not sent a second time") from e
            raise
        finally:
            self._placing = None

    def find_order(self, ref: str) -> tuple[list[dict], list[dict]]:
        """Everything IBKR has under this reference: open orders of every client, finished orders and fills of today.
        -> (orders, fills). Raises when one of the three isn't answered."""
        rows = list(self.ib.reqAllOpenOrders()) + list(self.ib.reqCompletedOrders(apiOnly=True))
        orders, seen = [], set()
        for t in rows:
            o = t.order
            key = o.permId or o.orderId
            if o.orderRef != ref or (o.account and o.account != self.account) or key in seen:
                continue
            seen.add(key)
            orders.append(dict(order_id=o.orderId, perm_id=o.permId, parent_id=o.parentId, action=o.action,
                               type=o.orderType, status=t.orderStatus.status))
        return orders, [e for e in self.executions() if e["ref"] == ref]

    def option_stop(self, *a, **k) -> list[str]:
        return self._guarded(self._option_stop_body, *a, **k)

    def protect_option(self, *a, **k) -> list[str]:
        return self._guarded(self._protect_option_body, *a, **k)

    def _undo_reset(self):
        self._undo = []

    def _snap_pos(self):
        """What was held just before this call took protection down (once per call; only then — an order that
        cancels nothing pays no extra round trip)."""
        if getattr(self, "_pos0_done", None):
            return
        self._pos0_done = True
        try:
            self._pos0 = {p.key(): float(p.qty) for p in self.account_state().positions}
        except Exception:  # noqa: BLE001 — the fresh read at restore time still caps it
            self._pos0 = None

    def _note_undo(self, kind: str, sym: str, trades, resized_from: int | None = None, f0: dict | None = None):
        """f0: {permId: filled before the cancel} — a fill DURING the cancel counts as shares sold (the position read
        may lag); an order that filled completely is kept here with nothing to put back."""
        if not hasattr(self, "_undo") or self._undo is None:
            self._undo = []
        for tr in trades:
            o = tr.order
            prev = next((u for u in self._undo if u["trade"] is tr), None)
            if prev is not None:                 # shrunk first, then cancelled (an unconfirmed shrink):
                if resized_from is None:         # remembered once, put back as a fresh order of its first size
                    prev["resized"] = False
                continue
            now = float(getattr(tr.orderStatus, "filled", 0) or 0)
            before = float((f0 or {}).get(getattr(o, "permId", None), now))
            total = float(resized_from if resized_from is not None else (getattr(o, "totalQuantity", 0) or 0))
            rest = 0.0 if tr.orderStatus.status == "Filled" else max(0.0, total - now)
            self._undo.append(dict(kind=kind, sym=sym, trade=tr, contract=tr.contract, filled0=before,
                                   qty=int(rest),                        # what was still resting, not the original
                                   resized=resized_from is not None, order=self._order_copy(o)))

    @staticmethod
    def _order_copy(o):
        """The fields that make the order what it was (a fresh object: an order read back from IBKR carries ids and
        state that IBKR refuses on a new order)."""
        keep = ("action", "totalQuantity", "orderType", "lmtPrice", "auxPrice", "trailStopPrice", "trailingPercent",
                "lmtPriceOffset", "triggerMethod", "tif", "goodTillDate", "goodAfterTime", "outsideRth", "account",
                "orderRef", "ocaGroup", "ocaType", "conditions", "conditionsIgnoreRth", "conditionsCancelOrder")
        return {k: getattr(o, k) for k in keep if hasattr(o, k)}

    @staticmethod
    def _trigger(d: dict) -> float:
        v = d.get("trailStopPrice") if "TRAIL" in str(d.get("orderType")) else d.get("auxPrice")
        try:
            v = float(v or 0)
        except (TypeError, ValueError):
            return 0.0
        return v if v < 1e300 else 0.0

    @staticmethod
    def _key_of(sym: str, c) -> tuple:
        if str(getattr(c, "secType", "STK")) == "OPT":
            return (sym, "OPT", str(c.lastTradeDateOrContractMonth), float(c.strike), str(c.right)[:1])
        return (sym, "STK", None, None, None)

    def _held_now(self, sym: str, c, fills: float) -> float:
        """What is held now: the lower of a fresh read and (the read before this call − fills seen since). The
        portfolio push can show the old position for a few seconds after a fill."""
        key = self._key_of(sym, c)
        st = self.account_state()
        now = next((float(p.qty) for p in st.positions if p.key() == key), 0.0)
        before = (self._pos0 or {}).get(key) if getattr(self, "_pos0", None) is not None else None
        return now if before is None else min(now, before - fills)

    STOP_TYPES = ("STP", "STP LMT", "TRAIL", "TRAIL LIMIT")

    def _others_cover(self, sym: str, c, skip_perm: set, skip_obj: set) -> float:
        """Shares / contracts already protected by OTHER resting STOPS on this holding (a stop the swap never touched;
        for options also a conditional exit): a restore adds only what is left. A resting take-profit or exit limit
        is no protection and is not counted: counting it would keep the stop from coming back, and a stop + a working
        limit sell was the state before the swap too. Orders IBKR refused, orders being cancelled and this
        call's own new orders never count."""
        opt = str(getattr(c, "secType", "STK")) == "OPT"
        everything = self.ib.reqAllOpenOrders()
        open_buys = {t.order.orderId for t in everything if t.order.action == "BUY"
                     and t.contract.symbol == sym and t.orderStatus.status not in self._DEAD + ("Filled",)}
        groups, seen = {}, set()
        for t in everything:
            o = t.order
            if (o.action != "SELL" or t.orderStatus.status in self._DEAD + ("Filled", "PendingCancel")
                    or self._refused(t)
                    or not (o.orderType in self.STOP_TYPES or (opt and getattr(o, "conditions", None)))
                    or (o.account and o.account != self.account) or id(o) in skip_obj
                    or (o.permId and o.permId in skip_perm) or (o.permId or ("id", o.orderId)) in seen):
                continue
            if opt:
                if getattr(t.contract, "conId", None) != getattr(c, "conId", None):
                    continue
            elif t.contract.symbol != sym or str(getattr(t.contract, "secType", "STK")) != "STK":
                continue
            if o.parentId and o.parentId in open_buys:     # a waiting bid's stop covers no held share
                continue
            seen.add(o.permId or ("id", o.orderId))
            rest = max(0.0, float(o.totalQuantity or 0) - float(getattr(t.orderStatus, "filled", 0) or 0))
            g = o.ocaGroup or ("one", o.permId or o.orderId)
            groups[g] = max(groups.get(g, 0.0), rest)
        return sum(groups.values())

    def _restore(self, new_trades=()) -> str:
        """Put back what this call cancelled / shrank. Only when none of the orders it just sent is working (a
        working new stop or sell + the old stop = more SELL orders than shares), and never for more than is held
        now minus what other working SELL orders cover. Returns a line for the error."""
        undo, self._undo = list(getattr(self, "_undo", None) or []), []
        if not undo:
            return ""
        syms = ", ".join(sorted({u["sym"] for u in undo}))
        working = [tr for tr in new_trades if not self._refused(tr)]
        if working:
            return (f" — a new order may still be working at IBKR, so the old stop(s) were NOT put back: "
                    f"{self.NO_STOP} may be the case on {syms} until it fills — CHECK it")
        parked = [tr for tr in new_trades if tr.orderStatus.status not in ("Cancelled", "ApiCancelled")]
        for tr in parked:          # Inactive can be parked, an error status may still be live (321): make it dead
            try:
                self.ib.cancelOrder(tr.order)
            except Exception:  # noqa: BLE001
                pass
        if parked:
            self.ib.sleep(1)
            if any(tr.orderStatus.status not in self._DEAD for tr in parked):   # the cancel didn't land yet
                return (f" — a refused new order could not be confirmed cancelled, so the old stop(s) were NOT put "
                        f"back: {self.NO_STOP} may be the case on {syms} — CHECK it")
        from ib_async import Order
        sold = sum(float(getattr(tr.orderStatus, "filled", 0) or 0) for tr in new_trades if tr.order.action == "SELL")
        done, failed, oca, short = [], [], {}, []
        groups: dict = {}
        for u in undo:                                   # one coverage per OCA group (an option leg = take OR stop)
            key = (u["sym"], getattr(u["contract"], "conId", 0), u["order"].get("ocaGroup") or id(u))
            groups.setdefault(key, []).append(u)
        by_contract: dict = {}
        for key, us in groups.items():
            by_contract.setdefault(key[:2], []).append(us)
        for (sym, _), grps in by_contract.items():
            c = grps[0][0]["contract"]
            us_all = [u for us in grps for u in us]
            fills = sold + sum(max(0.0, float(getattr(u["trade"].orderStatus, "filled", 0) or 0) - u["filled0"])
                               for u in us_all)
            try:
                held = max(0.0, self._held_now(sym, c, fills))
                if held <= 0 and fills <= 0 and getattr(c, "conId", None):
                    # an empty portfolio read must not leave the holding without its stop:
                    # IBKR's position list decides (an unreadable one counts as 0: never a stop on nothing)
                    held = float(self._positions_qty(c))
                left = max(0.0, held - self._others_cover(
                    sym, c, {u["trade"].order.permId for u in us_all if u["trade"].order.permId},
                    {id(u["trade"].order) for u in us_all} | {id(tr.order) for tr in new_trades}))
            except Exception as e:  # noqa: BLE001
                failed.append(f"{sym}: couldn't read the position ({e})")
                continue
            if left <= 0:
                short.append(sym if held <= 0 else f"{sym} (other stops already cover the {held:g} held)")
            grps.sort(key=lambda us: -max(self._trigger(u["order"]) for u in us))
            for us in grps:
                n = int(min(max(u["qty"] for u in us), left))     # a whole group shrinks together, no leg dropped
                left -= n
                for u in us:
                    want = min(u["qty"], n)
                    try:
                        if u["resized"]:
                            o = u["trade"].order
                            if want <= 0:
                                self.ib.cancelOrder(o)
                            elif want != int(float(o.totalQuantity or 0)):
                                o.totalQuantity = want
                                o.transmit = True
                                done.append((sym, self.ib.placeOrder(u["contract"], o), want))
                            continue
                        if want <= 0:
                            continue
                        d = {**u["order"], "totalQuantity": want}
                        if d.get("ocaGroup"):            # a fresh name for the restored group: IBKR may treat a group
                            d["ocaGroup"] = oca.setdefault(d["ocaGroup"],   # whose members were cancelled as done
                                                           f"{d['ocaGroup']}-r{datetime.now(timezone.utc):%H%M%S}")
                        o = Order(**d)
                        o.transmit = True
                        done.append((sym, self.ib.placeOrder(u["contract"], o), want))
                    except Exception as e:  # noqa: BLE001
                        failed.append(f"{sym}: {e}")
        if done:
            self.ib.sleep(2)
        for sym, tr, want in done:
            if self._refused(tr):
                failed.append(f"{sym}: IBKR refused it again ("
                              + ("; ".join(str(e.message) for e in (tr.log or []) if e.message) or "no reason") + ")")
        put = sorted({s for s, tr, _ in done if not self._refused(tr)})
        if failed:
            return (" — COULD NOT put all the old stop(s) back: " + "; ".join(failed)
                    + f". {self.NO_STOP} now on " + ", ".join(sorted({f.split(':')[0] for f in failed}))
                    + " — CHECK it")
        tail = []
        if put:
            tail.append("the old stop(s) were put back on " + ", ".join(put))
        if short:
            tail.append("nothing was put back on " + ", ".join(short)
                        + (" — nothing is held any more" if all(" (" not in x for x in short) else ""))
        return " — " + "; ".join(tail) if tail else ""

    BUSY = "cancel that order in IBKR, then I can sell"

    def _sellable(self, sym: str, c) -> tuple[float, float]:
        """(held now — a stop can fill while it is being cancelled —, what other working sales at IBKR, any client and
        the owner's IBKR app included, will sell)."""
        fills = sum(max(0.0, float(getattr(u["trade"].orderStatus, "filled", 0) or 0) - u["filled0"])
                    for u in self._undo if u["kind"] == "stk" and u["sym"] == sym)
        held = self._held_now(sym, c, fills)
        if held <= 0 and fills <= 0 and getattr(c, "conId", None):
            held = float(self._positions_qty(c))           # a glitchy empty portfolio read never blocks an exit
        others = {}
        for t in self.ib.reqAllOpenOrders():
            o = t.order
            if (t.contract.symbol == sym and t.contract.secType == "STK" and o.action == "SELL"
                    and o.orderType not in self.STOP_TYPES and (not o.account or o.account == self.account)
                    and t.orderStatus.status not in self._DEAD + ("Filled",)):
                others[o.permId or ("id", o.orderId)] = max(
                    0.0, float(o.totalQuantity or 0) - float(getattr(t.orderStatus, "filled", 0) or 0))
        return held, sum(others.values())

    def _filling_buy_stops(self, sym: str) -> float:
        """Shares the stops of still-working buys that have ALREADY filled some shares can sell (each
        counted at its whole remaining size)."""
        everything = self.ib.reqAllOpenOrders()
        filling = {t.order.orderId for t in everything if t.order.action == "BUY" and t.contract.symbol == sym
                   and t.orderStatus.status not in self._DEAD + ("Filled",)
                   and float(getattr(t.orderStatus, "filled", 0) or 0) > 0}
        out = {}
        for t in everything:
            o = t.order
            if (t.contract.symbol == sym and str(getattr(t.contract, "secType", "STK")) == "STK" and o.action == "SELL"
                    and o.orderType in self.STOP_TYPES and (not o.account or o.account == self.account)
                    and t.orderStatus.status not in self._DEAD + ("Filled",) and o.parentId and o.parentId in filling):
                out[o.permId or ("id", o.orderId)] = max(
                    0.0, float(o.totalQuantity or 0) - float(getattr(t.orderStatus, "filled", 0) or 0))
        return sum(out.values())

    def _uncovered(self, sym: str, c) -> int:
        """Whole shares held that NO working SELL order covers. Stops and sales both count as cover, also those from
        the owner's own app, an order still being cancelled (it may yet fill), one in an error state (it may still be
        live), and OCA partners each on their own: every doubt counts as cover, so a top-up only ever adds less. The
        stop of a buy that is still working counts in FULL once that buy has filled any shares (IBKR can sell the whole
        child), and not at all while it has filled none (it protects future shares only)."""
        import math
        held, sells = self._sellable(sym, c)
        everything = self.ib.reqAllOpenOrders()
        open_buys = {t.order.orderId: float(getattr(t.orderStatus, "filled", 0) or 0) for t in everything
                     if t.order.action == "BUY" and t.contract.symbol == sym
                     and t.orderStatus.status not in self._DEAD + ("Filled",)}
        stops = {}
        for t in everything:
            o = t.order
            if (t.contract.symbol != sym or str(getattr(t.contract, "secType", "STK")) != "STK" or o.action != "SELL"
                    or o.orderType not in self.STOP_TYPES or (o.account and o.account != self.account)
                    or t.orderStatus.status in self._DEAD + ("Filled",)
                    or (o.parentId and o.parentId in open_buys and open_buys[o.parentId] <= 0)):
                continue
            stops[o.permId or ("id", o.orderId)] = max(
                0.0, float(o.totalQuantity or 0) - float(getattr(t.orderStatus, "filled", 0) or 0))
        return max(0, int(math.floor(held - sells - sum(stops.values()) + 1e-9)))

    def _qualify(self, contract):
        try:
            q = self.ib.qualifyContracts(contract)
        except Exception as e:  # noqa: BLE001 — asyncio.TimeoutError has an empty message
            raise RuntimeError(f"IBKR didn't answer for {contract} within {REQUEST_TIMEOUT:.0f}s ({type(e).__name__})")
        if not q or not getattr(q[0], "conId", 0):
            raise RuntimeError(f"IBKR could not identify contract: {contract}")
        return q[0]

    def _opt(self, sym, expiry, strike, right):
        from ib_async import Option
        return self._qualify(Option(sym, str(expiry), float(strike), right, "SMART", "100", "USD"))

    def _option_exit_orders(self, sym: str, intent: dict, qty: int, entry: float, ref: str,
                            parent_id: int | None) -> list:
        """The resting exits for a bought option (see optprotect): per leg an OCA group of
        take-profit LMT / backstop STP / thesis-stop conditional MKT, all GTC."""
        from ib_async import LimitOrder, StopOrder, Order, PriceCondition, Stock
        from .optprotect import legs
        p = intent.get("protect") or {}
        und = None
        if p.get("thesis"):
            und = self._qualify(Stock(sym, "SMART", "USD"))
        out = []
        for i, lg in enumerate(legs(qty, entry, sym, p)):
            grp = f"{ref}-L{i + 1}{'R' if lg['runner'] else ''}"
            kw = dict(tif="GTC", account=self.account, orderRef=ref, ocaGroup=grp, ocaType=1,
                      outsideRth=False, transmit=False)
            if parent_id:
                kw["parentId"] = parent_id
            if lg["take"]:
                out.append(LimitOrder("SELL", lg["n"], lg["take"], **kw))
            out.append(StopOrder("SELL", lg["n"], lg["stop"], **kw))
            if und is not None:
                cond = PriceCondition(isMore=lg["when"] == "above", price=float(lg["thesis"]),
                                      conId=und.conId, exch="SMART", triggerMethod=0)
                out.append(Order(action="SELL", totalQuantity=lg["n"], orderType="MKT",
                                 conditions=[cond], conditionsIgnoreRth=False, conditionsCancelOrder=False, **kw))
        return out

    CANCEL_WAIT_S = 8.0

    def _await_cancelled(self, perm_ids: set, wait_s: float | None = None) -> list:
        """Orders (by permId) still working after cancelOrder: polled once a second up to CANCEL_WAIT_S.
        PendingCancel counts as still working — it can still fill, and selling on top of it could open a short."""
        dead = ("Cancelled", "ApiCancelled", "Inactive", "Filled")
        waited, alive = 0.0, []
        limit = self.CANCEL_WAIT_S if wait_s is None else wait_s
        while True:
            self.ib.sleep(1.0)
            waited += 1.0
            alive = [tr for tr in self.ib.reqAllOpenOrders() if tr.order.permId in perm_ids
                     and tr.orderStatus.status not in dead]
            if not alive or waited >= limit:
                return alive

    def _positions_qty(self, c) -> int:
        """Contracts of `c` this account holds per IBKR's position list (reqPositions — not the portfolio
        push, which can come back empty on a multi-account login). 0 when it can't be read: an unknown is never
        counted as held (a stop for contracts not held would open a short option)."""
        try:
            return int(sum(float(p.position) for p in self.ib.reqPositions()
                           if (not getattr(p, "account", None) or p.account == self.account)
                           and getattr(p.contract, "conId", None) == c.conId and float(p.position) > 0))
        except Exception:  # noqa: BLE001
            return 0

    def _shrink_option_exits(self, c, keep: int) -> bool:
        """Before selling PART of a held option, make
        the resting SELL exits on the contract cover at most `keep` (what stays held after the sale) instead of
        cancelling them all — the rest stays protected at IBKR. An OCA group (take + stop of one leg) counts once and
        shrinks whole; the biggest groups are cut first; read back. Every change is remembered (_note_undo), so a
        refused sale puts the old exits back. False when IBKR didn't confirm (the caller then cancels everything)."""
        dead = ("Cancelled", "ApiCancelled", "Inactive", "Filled")
        keep = max(0, int(keep))

        def left_of(tr):
            return max(0.0, float(tr.order.totalQuantity or 0) - float(tr.orderStatus.filled or 0))

        def groups():
            seen, out = set(), {}
            for tr in self.ib.reqAllOpenOrders():
                if tr.order.permId in seen:
                    continue
                seen.add(tr.order.permId)
                if tr.contract.conId == c.conId and tr.order.action == "SELL" \
                        and (not tr.order.account or tr.order.account == self.account) \
                        and tr.orderStatus.status not in dead:
                    out.setdefault(tr.order.ocaGroup or ("p", tr.order.permId), []).append(tr)
            return out

        def cover(gs):
            return sum(max(left_of(t) for t in trs) for trs in gs.values())

        self._exit_fills_during_cancel = 0
        gs = groups()
        over = cover(gs) - keep
        if over <= 0:
            return True
        self._snap_pos()
        mine = [t for trs in gs.values() for t in trs]
        f0 = {tr.order.permId: float(tr.orderStatus.filled or 0) for tr in mine}
        for trs in sorted(gs.values(), key=lambda g: -max(left_of(t) for t in g)):
            if over <= 0:
                break
            gq = max(left_of(t) for t in trs)
            if gq <= over:
                self._note_undo("opt", c.symbol, trs, f0=f0)
                for tr in trs:
                    self.ib.cancelOrder(tr.order)
                over -= gq
            else:
                for tr in trs:
                    o = tr.order
                    self._note_undo("opt", c.symbol, [tr], resized_from=int(float(o.totalQuantity)), f0=f0)
                    o.totalQuantity = float(o.totalQuantity) - over
                    o.transmit = True
                    self.ib.placeOrder(tr.contract, o)
                over = 0
        waited, ok = 0.0, False
        while waited < self.CANCEL_WAIT_S:
            self.ib.sleep(1.0)
            waited += 1.0
            if cover(groups()) <= keep:
                ok = True
                break
        self._exit_fills_during_cancel = int(sum(max(0.0, float(tr.orderStatus.filled or 0)
                                                     - f0.get(tr.order.permId, 0.0)) for tr in mine))
        if not ok:                                  # a cancel IBKR hasn't confirmed is still resting —
            live = {tr.order.permId for trs in groups().values() for tr in trs}    # never put back a second copy
            self._undo = [u for u in (self._undo or []) if u["resized"]
                          or getattr(u["trade"].order, "permId", None) not in live]
        return ok

    def _cancel_option_exits(self, c) -> int:
        """Before selling a bought option by hand / by rule: remove its resting exits so nothing
        is left that could sell contracts we no longer hold (which would open a SHORT option)."""
        mine = [tr for tr in self.ib.reqAllOpenOrders()
                if tr.contract.conId == c.conId and tr.order.action == "SELL"
                and (not tr.order.account or tr.order.account == self.account)
                and tr.orderStatus.status not in ("Cancelled", "ApiCancelled", "Inactive", "Filled")]
        if mine:                                    # snapshot FIRST, then f0 (a fill during the read counts once)
            self._snap_pos()
        f0 = {tr.order.permId: float(tr.orderStatus.filled or 0) for tr in mine}
        for tr in mine:
            self.ib.cancelOrder(tr.order)
        self._exit_fills_during_cancel = 0
        if mine:
            ids = {t.order.permId for t in mine}
            # IBKR can take a few seconds to confirm the cancel, and an unconfirmed cancel refuses the new exit:
            # wait up to CANCEL_WAIT_S for the answer.
            alive = self._await_cancelled(ids)
            # a take-profit that filled while we cancelled: counted from the orders themselves,
            # because the portfolio push can show the old position for a few seconds more
            self._exit_fills_during_cancel = int(sum(max(0.0, float(tr.orderStatus.filled or 0)
                                                         - f0.get(tr.order.permId, 0.0)) for tr in mine))
            gone = {t.order.permId for t in alive}
            self._note_undo("opt", c.symbol, [tr for tr in mine if tr.order.permId not in gone], f0=f0)
            if alive:
                raise RuntimeError(f"could not cancel {len(alive)} resting exit(s) on {c.localSymbol} — not selling")
        return len(mine)

    def _held_after_cancel(self, sym: str, c, held: int) -> int:
        """Contracts still held once the old exits are cancelled. An old exit can FILL while it is being cancelled:
        the lower of a fresh read and the read before minus those fills. A 0 with no fill is read once more, then
        IBKR's position list decides (the portfolio push can come back empty)."""
        fills = getattr(self, "_exit_fills_during_cancel", 0)
        self.ib.sleep(0.5)
        now_held = int(self._held_now(sym, c, fills))
        if now_held <= 0 and fills <= 0:
            self.ib.sleep(1.0)
            now_held = int(self._held_now(sym, c, fills))
        if now_held <= 0 and fills <= 0:
            now_held = self._positions_qty(c)
        return min(now_held, int(held) - fills)

    def _option_stop_body(self, sym: str, expiry: str, strike: float, right: str, qty: int, stop: float,
                    limit: float, ref: str) -> list[str]:
        """A SELL STP LMT GTC on a HELD bought option (regular hours — options don't trade outside). Replaces its
        resting exits; never more contracts than held."""
        from ib_async import StopLimitOrder
        r = str(right).upper()[:1]
        c = self._opt(sym.upper(), str(expiry), float(strike), r)
        held = self.account_state().option_qty(sym.upper(), str(expiry), float(strike), r)
        qty = min(int(qty), int(held))
        if qty <= 0:
            raise RuntimeError(f"no bought {sym} {expiry} {strike:g}{r} held in this account")
        if limit > stop:
            raise RuntimeError("the limit must be at or under the stop")
        if self._cancel_option_exits(c):
            qty = min(qty, self._held_after_cancel(sym.upper(), c, held))
            if qty <= 0:
                raise RuntimeError(f"no bought {sym} {expiry} {strike:g}{r} held any more (an old exit filled)")
        o = StopLimitOrder("SELL", qty, round(float(limit), 2), round(float(stop), 2), tif="GTC",
                           account=self.account, orderRef=ref, outsideRth=False)
        tr = self.ib.placeOrder(c, o)
        self.ib.sleep(2)
        if tr.orderStatus.status in ("Cancelled", "ApiCancelled", "Inactive"):
            raise RuntimeError("IBKR refused the stop: " + "; ".join(e.message for e in tr.log if e.errorCode))
        return [str(tr.order.orderId)]

    def _protect_option_body(self, intent: dict, ref: str, qty: int, entry: float) -> list[str]:
        """(Re)place the resting exits for `qty` held contracts (no parent): after a partial fill,
        or for an older position bought before protection existed."""
        sym = intent["symbol"].upper()
        c = self._opt(sym, intent["expiry"], intent["strike"], str(intent["right"]).upper()[:1])
        held = self.account_state().option_qty(sym, str(intent["expiry"]), float(intent["strike"]),
                                               str(intent["right"]).upper()[:1])
        qty = min(int(qty), int(held))
        if qty <= 0:
            return []
        if self._cancel_option_exits(c):
            qty = min(qty, self._held_after_cancel(sym, c, held))
            if qty <= 0:
                return []
        orders = self._option_exit_orders(sym, intent, qty, entry, ref, None)
        self.last_protected_qty = qty
        placed = []
        for o in orders:
            o.transmit = True                    # standalone: an untransmitted order never leaves the Gateway
            placed.append(self.ib.placeOrder(c, o))
        self.ib.sleep(2)
        bad = [tr for tr in placed if tr.orderStatus.status in ("Cancelled", "ApiCancelled", "Inactive")]
        if bad:
            raise RuntimeError("IBKR refused exit order(s): " + " | ".join(
                "; ".join(e.message for e in tr.log if e.errorCode) for tr in bad))
        return [str(tr.order.orderId) for tr in placed]

    def _put_combo(self, sym, expiry, hi, lo, opening: bool):
        from ib_async import Contract, ComboLeg
        short_leg, long_leg = self._opt(sym, expiry, hi, "P"), self._opt(sym, expiry, lo, "P")
        # Opening: BUY the lower put, SELL the higher put. Closing: the reverse.
        legs = [ComboLeg(conId=long_leg.conId, ratio=1, action="BUY" if opening else "SELL", exchange="SMART"),
                ComboLeg(conId=short_leg.conId, ratio=1, action="SELL" if opening else "BUY", exchange="SMART")]
        return Contract(symbol=sym, secType="BAG", currency="USD", exchange="SMART", comboLegs=legs)

    def adjust_stop(self, ref: str, price: float | None = None, qty: int | None = None) -> int:
        """Move (only ever UP) and/or resize the resting protective stop(s) of a position at IBKR."""
        n, seen = 0, set()
        for tr in self.ib.reqAllOpenOrders():
            o = tr.order
            if o.permId in seen:                 # reqAllOpenOrders can list an order twice
                continue
            seen.add(o.permId)
            if o.orderRef != ref or o.action != "SELL" or o.orderType not in ("STP", "STP LMT", "TRAIL"):
                continue
            if tr.orderStatus.status in ("Cancelled", "ApiCancelled", "Inactive", "Filled"):
                continue
            old = float(o.auxPrice or 0)             # Decimal in ib_async 3
            if price is not None and o.orderType in ("STP", "STP LMT") and price > old:
                if o.orderType == "STP LMT" and o.lmtPrice and o.lmtPrice < 1e300:
                    o.lmtPrice = round(float(o.lmtPrice) + (price - old), 2)    # keep the same buffer
                o.auxPrice = round(price, 2)
            if qty is not None and qty > 0:
                o.totalQuantity = qty
            o.transmit = True
            self.ib.placeOrder(tr.contract, o)
            n += 1
        if n:
            self.ib.sleep(1)
        return n

    def modify_working(self, ref: str, limit: float | None = None, qty: int | None = None) -> int:
        """Change the limit price and/or size of a still-working entry/exit order (not its protective stop).
        Only the client id that placed it can do this: the watcher."""
        n, seen = 0, set()
        for tr in self.ib.reqAllOpenOrders():
            o = tr.order
            if o.permId in seen or o.orderRef != ref:
                continue
            seen.add(o.permId)
            if o.orderType not in ("LMT",) or tr.orderStatus.status in ("Cancelled", "ApiCancelled", "Inactive", "Filled"):
                continue
            if getattr(o, "parentId", 0) and o.action == "SELL" and tr.contract.secType == "STK":
                continue                                  # a child take-profit / stop of a bracket: leave it
            if limit is not None:
                o.lmtPrice = self._tick_round(tr.contract, float(limit))
            if qty is not None and qty > 0:
                o.totalQuantity = qty
            o.transmit = True
            self.ib.placeOrder(tr.contract, o)
            n += 1
        if n:
            self.ib.sleep(1)
        return n

    def _tick_round(self, contract, price: float, up: bool = False) -> float:
        """Round a limit to the listing's price increment (error 110 refuses any other price)."""
        import math
        try:
            d = self.ib.reqContractDetails(contract)
            inc = float(d[0].minTick or 0.01)
            rules = str(d[0].marketRuleIds or "").split(",")
            if rules and rules[0]:
                steps = self.ib.reqMarketRule(int(rules[0])) or []
                fit = [x for x in steps if float(x.lowEdge) <= price]
                if fit:
                    inc = float(max(fit, key=lambda x: float(x.lowEdge)).increment)
        except Exception:  # noqa: BLE001
            return round(price, 2)
        if inc <= 0:
            return round(price, 2)
        n = (math.ceil if up else math.floor)(round(price / inc, 6))
        return round(n * inc, 6)

    def core_contract(self, intent: dict):
        """The exact listing of a fund on its own exchange and in its currency, qualified with IBKR."""
        from ib_async import Stock
        sym, ccy, exch = intent["symbol"].upper(), intent.get("currency", "USD"), intent.get("exchange", "SMART")
        tries = [Stock(sym, "SMART", ccy, primaryExchange=exch)] if exch != "SMART" else []
        tries += [Stock(sym, exch, ccy), Stock(sym, "SMART", ccy)]
        last = None
        for c in tries:
            try:
                return self._qualify(c)
            except Exception as e:  # noqa: BLE001
                last = e
        raise RuntimeError(f"IBKR could not find {sym} ({exch}, {ccy}): {last}")

    def _place_body(self, intent: dict, ref: str) -> list[str]:
        from ib_async import Stock, LimitOrder, StopOrder
        st = self.account_state()
        wants_live = intent.get("account") == "live"
        if wants_live != self.live:
            raise LiveAccountRefused("order and connection disagree on paper vs live — refusing")
        if self.live:
            # Real money: buys/sells of long-term funds, or active-sleeve trades when the sleeve switch is on.
            purpose = intent.get("purpose")
            if purpose == "core":
                if intent["type"] not in ("stock_buy", "stock_sell"):
                    raise LiveAccountRefused("live orders in long-term funds are buys and sells only")
            elif purpose == "sleeve":
                if not self.cfg.live.sleeve_enabled:
                    raise LiveAccountRefused("the live sleeve is off (live.sleeve_enabled)")
            else:
                raise LiveAccountRefused("live orders must be core or sleeve")
            from .accounts import known
            if st.account_id not in known(self.cfg.live) or st.account_id != self.account:
                raise LiveAccountRefused("live account mismatch — refusing")
            want = intent.get("ibkr_account")
            if want and want != self.account:
                raise LiveAccountRefused(f"order is for {want} but this connection is {self.account} — refusing")
        elif not st.is_paper:
            raise LiveAccountRefused(f"{st.account_id} is a live account on the paper connection — refusing")
        t, sym = intent["type"], intent["symbol"].upper()
        q, lim = int(intent["qty"]), round(float(intent["limit"]), 2)
        common = dict(tif="DAY", account=self.account, orderRef=ref, outsideRth=False)
        # Every US stock/ETF buy and sell works pre-market + after hours too, so emergency exits can trigger outside
        # regular hours. Protective stops rest for regular hours only (stop_limit_price). Options trade in regular
        # hours only (exchange rule).
        ext = t in ("stock_buy", "stock_sell", "stock_cover")
        placed = []

        if intent.get("purpose") == "core" and self.live:       # a long-term fund: a plain limit order, no bracket
            c = self.core_contract(intent)
            lim = self._tick_round(c, lim, up=(t == "stock_sell"))
            us = str(intent.get("exchange", "SMART")).upper() in ("SMART", "NYSE", "NASDAQ", "ARCA", "BATS")
            placed.append(self.ib.placeOrder(c, LimitOrder("BUY" if t == "stock_buy" else "SELL", q, lim,
                                                           **{**common, "outsideRth": us})))
        elif t == "stock_cover":                      # buy back a short (e.g. after a manual oversell)
            stk = self._qualify(Stock(sym, "SMART", "USD"))
            held = st.stock_qty(sym)
            if held >= 0 or q > -held:
                raise LiveAccountRefused(f"cover {q} {sym} but the position is {held:g} — refusing (would open a long)")
            self._cancel_stops(sym)                     # no SELL stop may stay on a symbol that is short
            placed.append(self.ib.placeOrder(stk, LimitOrder("BUY", q, lim, **{**common, "outsideRth": True})))
        elif t == "stock_stop":                       # protective stop on shares already held
            from ib_async import StopLimitOrder
            stk = self._qualify(Stock(sym, "SMART", "USD"))
            held = st.stock_qty(sym)
            if q > held:
                raise LiveAccountRefused(f"stop for {q} {sym} but only {held:g} held — refusing (no shorting)")
            if intent.get("add_only"):
                # A TOP-UP for shares no order covers. The working stop(s) stay exactly as they are — no moment
                # without protection, nothing lowered or moved — and the new stop is only for what IBKR itself
                # shows uncovered (held − every working SELL: stops + sales).
                q = min(q, self._uncovered(sym, stk))
                if q < 1:
                    raise RuntimeError(f"every held {sym} share already has a stop or a sell order at IBKR — "
                                       "no stop added")
            else:
                import math
                # _cancel_stops never touches the stop of a buy still working, and once that buy has filled shares its
                # stop can sell its whole size. The new stop only covers what that stop can't, whatever the snapshot
                # said (IBKR's live order list decides here, not the board). Checked BEFORE anything is cancelled, so
                # a refusal never cancels the working stop.
                filling = self._filling_buy_stops(sym)
                if filling and math.floor(held - filling + 1e-9) < 1:
                    raise RuntimeError(f"the stop of a {sym} buy still filling already covers the {held:g} held — "
                                       "no second stop placed")
                # one stop per position ... and what is held is read again: the old stop can fill while it is
                # being cancelled. A read that fails or comes back empty with no stop fill seen never costs the
                # holding its stop (the read before the cancel stands).
                self._cancel_stops(sym)
                fills = sum(max(0.0, float(getattr(u["trade"].orderStatus, "filled", 0) or 0) - u["filled0"])
                            for u in (getattr(self, "_undo", None) or []) if u["kind"] == "stk" and u["sym"] == sym)
                try:
                    held_now = self._sellable(sym, stk)[0]
                except Exception:  # noqa: BLE001
                    held_now = None
                if held_now is None or (held_now <= 0 and fills <= 0):
                    held_now = held - fills
                q = min(q, int(math.floor(min(held, held_now) - self._filling_buy_stops(sym) + 1e-9)))
                if q < 1:
                    raise RuntimeError(f"nothing left to protect on {sym} after the old stop was cancelled "
                                       f"({held_now:g} held) — no stop placed")
            trig = round(float(intent["stop"]), 2)
            gtc = {**common, "tif": "GTC", "outsideRth": False}
            floor = lim if lim < trig else stop_limit_price(trig, intent)
            # IBKR sometimes refuses a floor "too far through the stop": step the floor closer until it is accepted;
            # the stop itself never moves.
            for f in (floor, trig * 0.99, trig * 0.995, trig * 0.998):
                f = round(min(f, trig), 2)
                tr = self.ib.placeOrder(stk, StopLimitOrder("SELL", q, f, trig, **gtc))
                for _ in range(12):                     # IBKR may show PreSubmitted, then cancel ~1-3 s later
                    self.ib.sleep(0.5)
                    if tr.orderStatus.status in ("Cancelled", "Inactive", "Filled"):
                        break
                msgs = " ".join(str(x.message) for x in (tr.log or [])) + " " + str(tr.advancedError or "")
                if tr.orderStatus.status in ("Cancelled", "Inactive") and "too far through" in msgs:
                    continue
                break
            placed.append(tr)
        elif t in ("stock_buy", "stock_sell"):
            stk = self._qualify(Stock(sym, "SMART", "USD"))
            if t == "stock_sell":
                emergency = (intent.get("meta") or {}).get("rule") in ("stop_gap", "ext_emergency")
                if emergency:                                     # judged BEFORE the stop is touched: a sale that can't
                    held_, other = self._sellable(sym, stk)       # go out never costs the holding its stop
                    if held_ >= 1 and held_ - other < 1:          # (nothing held: its leftover stop goes, then it stops)
                        raise RuntimeError(f"{other:g} {sym} are already in another sell order at IBKR — {self.BUSY}")
                if intent.get("cancel_stops"):
                    self._cancel_stops(sym)
                elif intent.get("cancel_stops_of"):               # only the bracket stop of that one buy
                    self._cancel_stops(sym, ref=str(intent["cancel_stops_of"]), perm=intent.get("cancel_stop_perm"))
                elif intent.get("keep_qty") is not None:          # partial trim: stops shrink to what stays
                    self._resize_stops(sym, int(intent["keep_qty"]))
                if (intent.get("meta") or {}).get("rule") == "stop_gap":
                    # This stop has ALREADY fired: it may fill while it is being cancelled. Only what it still had to
                    # sell is sold, so the stop's fill and this sale never sell the same shares (a short).
                    left = sum(int(u["qty"]) for u in (self._undo or []) if u["sym"] == sym)
                    if left <= 0:
                        raise RuntimeError(f"{sym}'s stop has nothing left to sell (it filled or is gone) — no sale sent")
                    q = min(q, left)
                # A sale that takes protection down sells only what is held NOW (a stop can fill while it is being
                # cancelled). An emergency stop's sale also skips the store's overlap check, so it is always capped
                # at IBKR's own numbers, also when no stop was left to cancel, and never sells what another working
                # order (the owner's own app too, however far above) already sells: together they would be a short.
                if emergency or self._undo:
                    held_, other = self._sellable(sym, stk)
                    q = int(min(q, held_ - (other if emergency else 0)))
                    if q <= 0 and held_ >= 1:
                        raise RuntimeError(f"{other:g} {sym} are already in another sell order at IBKR — {self.BUSY}")
                    if q <= 0:
                        raise RuntimeError(f"{sym}: every share is sold — no sale sent")
                if intent.get("overnight"):
                    # 20:00-03:50 ET: IBKR's OVERNIGHT venue (limit orders only, one session) — the emergency
                    # exit when stops can't work. primaryExchange = the stock's listing.
                    night = self._qualify(Stock(sym, "OVERNIGHT", "USD", primaryExchange=stk.primaryExchange))
                    # The venue is its own session: with outsideRth set IBKR cancels the order (warning 2109).
                    placed.append(self.ib.placeOrder(night, LimitOrder("SELL", q, lim, **{**common, "outsideRth": False})))
                else:
                    placed.append(self.ib.placeOrder(stk, LimitOrder("SELL", q, lim, **{**common, "outsideRth": ext})))
            else:
                # a resting GTC limit may fill pre-market and after hours too: it's our price either way
                tif = "GTC" if intent.get("tif") == "GTC" else "DAY"
                parent = LimitOrder("BUY", q, lim, transmit=False,
                                    **{**common, "outsideRth": True, "tif": tif})
                parent.orderId = self.ib.client.getReqId()
                from ib_async import StopLimitOrder
                trig = round(float(intent.get("server_stop") or intent["stop"]), 2)
                stop = StopLimitOrder("SELL", q, stop_limit_price(trig, intent), trig, parentId=parent.orderId,
                                      transmit=True, **{**common, "tif": "GTC"})
                placed += [self.ib.placeOrder(stk, parent), self.ib.placeOrder(stk, stop)]
        elif t == "csp_open":
            c = self._opt(sym, intent["expiry"], intent["strike"], "P")
            placed.append(self.ib.placeOrder(c, LimitOrder("SELL", q, lim, **common)))
        elif t == "option_buy":
            right = str(intent["right"]).upper()[:1]
            c = self._opt(sym, intent["expiry"], intent["strike"], right)
            # Exits (intent["protect"]) are NOT attached: IBKR resizes attached children to the parent's
            # full quantity and refuses to modify a stop in an attached OCA
            # group. They go in as standalone orders the moment the buy fills (Bridge.refresh).
            placed.append(self.ib.placeOrder(c, LimitOrder("BUY", q, lim, **common)))
        elif t == "cc_open":
            c = self._opt(sym, intent["expiry"], intent["strike"], "C")
            placed.append(self.ib.placeOrder(c, LimitOrder("SELL", q, lim, **common)))
        elif t == "option_close":
            right = intent["right"].upper()[:1]
            held = st.option_qty(sym, str(intent["expiry"]), float(intent["strike"]), right)
            c = self._opt(sym, intent["expiry"], intent["strike"], right)
            # Selling a bought option clears its resting exits first. A sale of a PART of it keeps the exits on what
            # stays, resized at IBKR.
            if held > 0:
                part = q < held
                if part:
                    if not self._shrink_option_exits(c, int(held) - q):
                        raise RuntimeError(f"IBKR didn't confirm resizing the resting exits on {c.localSymbol} — "
                                           f"not selling part of it (the old exits are put back)")
                else:
                    self._cancel_option_exits(c)
                # A take-profit that FILLED during the cancel (or just before it) isn't "alive"
                # any more, so read the position again: selling the old count would open a short option.
                self.ib.sleep(0.5)
                held = min(self.account_state().option_qty(sym, str(intent["expiry"]), float(intent["strike"]), right),
                           held - getattr(self, "_exit_fills_during_cancel", 0))
                if held <= 0:
                    raise RuntimeError(f"{sym} {intent['expiry']} {float(intent['strike']):g}{right} not "
                                       f"held any more (an exit filled) — nothing to close")
                q = min(q, int(held))
                if part and not self._shrink_option_exits(c, int(held) - q):
                    self._cancel_option_exits(c)     # an exit filled meanwhile: never more resting than stays held
            elif held == 0:
                raise RuntimeError(f"no {sym} {intent['expiry']} {float(intent['strike']):g}{right} held — nothing "
                                   f"to close")
            placed.append(self.ib.placeOrder(c, LimitOrder("BUY" if held < 0 else "SELL", q, lim, **common)))
        elif t == "option_roll":
            from ib_async import Contract, ComboLeg
            right = intent["right"].upper()[:1]
            if right == "C" and self.live and st.stock_qty(sym) < 100 * q:
                raise LiveAccountRefused("a call roll on the real account must stay covered")
            old = self._opt(sym, intent["expiry"], intent["strike"], right)
            new = self._opt(sym, intent["new_expiry"], intent["new_strike"], right)
            combo = Contract(symbol=sym, secType="BAG", currency="USD", exchange="SMART", comboLegs=[
                ComboLeg(conId=old.conId, ratio=1, action="BUY", exchange="SMART"),
                ComboLeg(conId=new.conId, ratio=1, action="SELL", exchange="SMART")])
            # same convention as the credit spread: a NEGATIVE limit on a BUY combo = credit received
            placed.append(self.ib.placeOrder(combo, LimitOrder("BUY", q, -lim, **common)))
        elif t in ("put_spread_open", "put_spread_close"):
            opening = t == "put_spread_open"
            combo = self._put_combo(sym, intent["expiry"], float(intent["short_strike"]),
                                    float(intent["long_strike"]), opening)
            # IBKR combo convention: a NEGATIVE limit on a BUY means you receive a credit.
            price = -lim if opening else lim
            placed.append(self.ib.placeOrder(combo, LimitOrder("BUY", q, price, **common)))
        elif t in ("debit_spread_open", "debit_spread_close"):
            from ib_async import Contract, ComboLeg
            r = str(intent["right"]).upper()[:1]
            long_leg = self._opt(sym, intent["expiry"], float(intent["long_strike"]), r)
            short_leg = self._opt(sym, intent["expiry"], float(intent["short_strike"]), r)
            if t == "debit_spread_close":
                if st.option_qty(sym, str(intent["expiry"]), float(intent["long_strike"]), r) < q or \
                        st.option_qty(sym, str(intent["expiry"]), float(intent["short_strike"]), r) > -q:
                    raise LiveAccountRefused(f"both legs of the {sym} spread must be held to close it as one combo")
            # legs: BUY the long strike, SELL the short strike. Opening = BUY the combo at a debit; closing = SELL the
            # same combo (IBKR reverses every leg) for a credit — both legs always move together, never one alone.
            combo = Contract(symbol=sym, secType="BAG", currency="USD", exchange="SMART", comboLegs=[
                ComboLeg(conId=long_leg.conId, ratio=1, action="BUY", exchange="SMART"),
                ComboLeg(conId=short_leg.conId, ratio=1, action="SELL", exchange="SMART")])
            side = "BUY" if t == "debit_spread_open" else "SELL"
            placed.append(self.ib.placeOrder(combo, LimitOrder(side, q, lim, **common)))
        else:
            raise ValueError(f"unsupported intent {t}")

        self.ib.sleep(2)   # let IBKR acknowledge / reject
        for _ in range(8 if self._undo else 0):     # protection was taken down for this order — IBKR may
            if any(self._refused(tr) for tr in placed) or all(   # still cancel it 1-3 s after showing it as accepted
                    tr.orderStatus.status == "Filled" for tr in placed):
                break
            self.ib.sleep(0.5)
        warning_only = self._warning_only
        dead = [tr for tr in placed if tr.orderStatus.status in ("Cancelled", "ApiCancelled", "Inactive",
                                                                  "ValidationError") and not warning_only(tr)]
        if dead:
            msgs = [f"{tr.order.orderId} {tr.orderStatus.status}: "
                    + "; ".join(e.message for e in tr.log if e.message) for tr in dead]
            raise Refused("IBKR rejected: " + " | ".join(msgs) + self._cancel_rest(placed, sym))
        return [str(tr.order.orderId) for tr in placed]

    def _cancel_rest(self, placed, sym: str) -> str:
        """IBKR refused one part of the order (a buy or its stop): the other part goes too, and IBKR confirms it.
        -> the words for the owner. Raises when the buy filled first, or when the cancel isn't confirmed."""
        from .sending import Unconfirmed
        rest = [tr for tr in placed if not self._refused(tr)]
        if not rest:
            return ""
        for tr in rest:
            if tr.orderStatus.status != "Filled":
                self.ib.cancelOrder(tr.order)
        for _ in range(10):                              # a cancel can take a few seconds
            if all(tr.orderStatus.status in self._DEAD + ("Filled",) for tr in rest):
                break
            self.ib.sleep(1)
        if any(tr.order.action == "BUY" and float(getattr(tr.orderStatus, "filled", 0) or 0) > 0 for tr in rest):
            raise Unconfirmed(f"IBKR refused the stop, and {sym} was bought before the buy could be cancelled. "
                              f"{self.NO_STOP} on {sym} now")
        if any(tr.orderStatus.status not in self._DEAD for tr in rest):
            raise Unconfirmed(f"IBKR refused one part of the {sym} order and didn't confirm the cancel of the other")
        return ". The rest of the order is cancelled at IBKR"

    def statuses(self, ref: str) -> list[dict]:
        """
        Every order carrying this ref: working ones (ib.trades) AND finished ones
        (reqCompletedOrders). A fresh connection only sees working orders, so without the
        second source a cancelled or filled order would simply vanish.
        """
        # One pull of completed orders per connection, reused for STATUS_CACHE_S: one pull per ref makes a refresh with
        # many working orders take minutes and blocks the whole watcher (guard, stop chaser, tripwires).
        import time as _t
        c = getattr(self, "_st_cache", None)
        if c is None or _t.time() - c["at"] > STATUS_CACHE_S:
            self.ib.sleep(1)
            try:
                done = list(self.ib.reqCompletedOrders(apiOnly=True))
            except Exception:  # noqa: BLE001 — older Gateways: fall back to working orders only
                done = []
            c = self._st_cache = {"at": _t.time(), "done": done, "execs": None}
        trades = [tr for tr in self.ib.trades() if tr.order.orderRef == ref]
        trades += [tr for tr in c["done"] if tr.order.orderRef == ref]
        execs = c["execs"]
        out, seen = [], set()
        for tr in trades:
            key = tr.order.permId or (tr.order.orderId, tr.order.action, tr.order.orderType)
            if key in seen:
                continue
            seen.add(key)
            s = tr.orderStatus
            avg = float(s.avgFillPrice or 0)
            if s.status == "Filled" and not avg:          # completed orders don't carry the price
                if execs is None:
                    try:
                        execs = self.ib.reqExecutions()
                    except Exception:  # noqa: BLE001
                        execs = []
                    c["execs"] = execs
                mine = [f for f in execs if f.execution.orderRef == ref and
                        (not tr.order.permId or f.execution.permId == tr.order.permId)]
                whole = [f for f in mine if f.contract.secType in ("BAG", "STK")] or mine
                if whole:
                    avg = float(whole[-1].execution.avgPrice or 0)
            out.append(dict(order_id=tr.order.orderId, perm_id=tr.order.permId,
                            parent_id=tr.order.parentId, action=tr.order.action,
                            type=tr.order.orderType, status=s.status, filled=float(s.filled or 0),
                            remaining=float(s.remaining or 0), avg_price=avg))
        return out


# --------------------------------------------------------------------- Fake
class FakeBroker:
    """Deterministic stand-in. Orders sit at 'Submitted' until fill() is called."""

    def __init__(self, state: AccountState, path: Path | None = None, live: bool = False):
        self.state, self.path, self.live = state, path, live
        self.orders: dict[str, list[dict]] = {}
        self._next = 1000

    @classmethod
    def from_file(cls, path: str):
        p = Path(path)
        return cls(AccountState.from_dict(json.load(open(p))), p)

    def close(self):
        pass

    def account_state(self) -> AccountState:
        return self.state

    def executions(self) -> list[dict]:
        return list(getattr(self, "execs", []))

    def find_order(self, ref: str) -> tuple[list[dict], list[dict]]:
        return self.statuses(ref), [e for e in self.executions() if e.get("ref") == ref]

    def cancel_ref(self, ref: str, entry_only: bool = False) -> int:
        n = 0
        for o in self.orders.get(ref, []):
            if entry_only and str(o.get("action", "BUY")).upper() != "BUY":
                continue
            if o["status"] not in ("Cancelled", "Filled"):
                o["status"] = "Cancelled"; n += 1
        for o in getattr(self, "manual_orders", []):
            if o.get("ref") == ref and o.get("status") != "Cancelled":
                o["status"] = "Cancelled"; n += 1
        return n

    def core_contract(self, intent: dict):
        return intent["symbol"]

    def cancel_orphan_stop(self, sym: str, perm_id=None, order_id=None) -> tuple[int, str]:
        if self.state.stock_qty(sym) > 0:
            return 0, "held"
        key = str(order_id or perm_id or "")
        for o in getattr(self, "manual_orders", []):
            if str(o.get("order_id")) == key and o.get("symbol") == sym and o.get("ref") and o.get("status") != "Cancelled":
                o["status"] = "Cancelled"
                return 1, "done"
        for ref, orders in self.orders.items():
            if len(orders) > 1 and str(orders[1]["order_id"]) == key and orders[1]["status"] == "Submitted" \
                    and orders[0]["status"] != "Submitted" and orders[1]["intent"]["symbol"].upper() == sym:
                orders[1]["status"] = "Cancelled"
                return 1, "done"
            if orders and str(orders[0]["order_id"]) == key and orders[0]["intent"]["type"] == "stock_stop" \
                    and orders[0]["status"] == "Submitted" and orders[0]["intent"]["symbol"].upper() == sym:
                orders[0]["status"] = "Cancelled"
                return 1, "done"
        return 0, "not_found"

    def modify_working(self, ref: str, limit: float | None = None, qty: int | None = None) -> int:
        o = (self.orders.get(ref) or [None])[0]
        if not o or o.get("status") != "Submitted":
            return 0
        if limit is not None:
            o["intent"] = {**o["intent"], "limit": float(limit)}
        if qty:
            o["qty"] = qty
        return 1

    def adjust_stop(self, ref: str, price: float | None = None, qty: int | None = None) -> int:
        n = 0
        for o in self.orders.get(ref, []):
            if o.get("kind"):
                if o["kind"] == "stop" and o["status"] == "Submitted":
                    if price is not None and price > float(o["price"]):
                        o["price"] = price
                    n += 1
                continue
        for o in self.orders.get(ref, [])[1:]:
            if o.get("kind"):
                continue
            if o["status"] == "Submitted":
                old = float(o.get("stop_price") or o["intent"].get("server_stop") or o["intent"]["stop"])
                if price is not None and price > old:
                    o["stop_price"] = price
                if qty:
                    o["qty"] = qty
                n += 1
        return n

    def place(self, intent: dict, ref: str) -> list[str]:
        if (intent.get("account") == "live") != self.live:
            raise LiveAccountRefused("order and connection disagree on paper vs live — refusing")
        if not self.live and not self.state.is_paper:
            raise LiveAccountRefused(f"{self.state.account_id} is a live account; this connection is for paper")
        if self.live and intent.get("ibkr_account") and intent["ibkr_account"] != self.state.account_id:
            raise LiveAccountRefused(f"order is for {intent['ibkr_account']} but this connection is "
                                     f"{self.state.account_id} — refusing")
        if self.live and intent.get("purpose") not in ("core", "sleeve"):
            raise LiveAccountRefused("live orders must be core or sleeve")
        if self.live and intent.get("purpose") == "core" and intent["type"] not in ("stock_buy", "stock_sell"):
            raise LiveAccountRefused("live orders in long-term funds are buys and sells only")
        if intent["type"] == "stock_sell" and (intent.get("cancel_stops") or intent.get("cancel_stops_of")):
            only = intent.get("cancel_stops_of")
            for ref_, orders in self.orders.items():
                if only and str(ref_) != str(only):
                    continue
                for i, o in enumerate(orders):
                    if i == 1 and o["intent"]["type"] == "stock_buy" and \
                            o["intent"]["symbol"].upper() == intent["symbol"].upper():
                        o["status"] = "Cancelled"
        if intent["type"] == "option_close":
            self._close_option(intent)
        n = 2 if intent["type"] == "stock_buy" and intent.get("stop") is not None else 1
        ids = []
        for _ in range(n):
            self._next += 1
            ids.append(str(self._next))
        self.orders[ref] = [dict(order_id=i, status="Submitted", filled=0, avg_price=0.0,
                                 parent_id=(ids[0] if k else 0), intent=intent) for k, i in enumerate(ids)]
        return ids

    def _exit_orders(self, intent: dict, qty: int, entry: float, parent: str | int) -> list[dict]:
        from .optprotect import legs
        out = []
        for i, lg in enumerate(legs(qty, entry, intent["symbol"], intent["protect"])):
            kinds = (["take"] if lg["take"] else []) + ["stop"] + (["thesis"] if lg["thesis"] else [])
            for k in kinds:
                self._next += 1
                out.append(dict(order_id=str(self._next), status="Submitted", filled=0, avg_price=0.0,
                                parent_id=parent, intent=intent, kind=k, qty=lg["n"], leg=i,
                                runner=lg["runner"], price={"take": lg["take"], "stop": lg["stop"],
                                                            "thesis": lg["thesis"]}[k]))
        return out

    def _same_contract(self, a: dict, b: dict) -> bool:
        return (a["symbol"].upper() == b["symbol"].upper() and str(a["expiry"]) == str(b["expiry"])
                and abs(float(a["strike"]) - float(b["strike"])) < 1e-6
                and str(a["right"]).upper()[:1] == str(b["right"]).upper()[:1])

    def _close_option(self, intent: dict):
        mine = [o for orders in self.orders.values() for o in orders
                if o.get("kind") and o["status"] == "Submitted" and self._same_contract(o["intent"], intent)]
        if intent.get("qty"):
            held = int(self.state.option_qty(intent["symbol"].upper(), str(intent["expiry"]), float(intent["strike"]),
                                             str(intent["right"]).upper()[:1]))
            if int(intent["qty"]) < held:           # a part: shrink the resting exits to what stays (largest first)
                over = sum(int(o["qty"]) for o in mine) - (held - int(intent["qty"]))
                for o in sorted(mine, key=lambda o: -int(o["qty"])):
                    if over <= 0:
                        break
                    if int(o["qty"]) <= over:
                        o["status"] = "Cancelled"
                        over -= int(o["qty"])
                    else:
                        o["qty"] = int(o["qty"]) - over
                        over = 0
                return
        for o in mine:
            o["status"] = "Cancelled"

    def protect_option(self, intent: dict, ref: str, qty: int, entry: float) -> list[str]:
        held = self.state.option_qty(intent["symbol"].upper(), str(intent["expiry"]), float(intent["strike"]),
                                     str(intent["right"]).upper()[:1])
        qty = min(int(qty), int(held))
        if qty <= 0:
            return []
        self._close_option(intent)
        kids = self._exit_orders(intent, qty, entry, 0)
        self.orders.setdefault(ref, []).extend(kids)
        return [o["order_id"] for o in kids]

    def option_stop(self, sym, expiry, strike, right, qty, stop, limit, ref) -> list[str]:
        it = dict(symbol=sym.upper(), expiry=str(expiry), strike=float(strike), right=str(right).upper()[:1])
        held = self.state.option_qty(it["symbol"], it["expiry"], it["strike"], it["right"])
        qty = min(int(qty), int(held))
        if qty <= 0:
            raise RuntimeError(f"no bought {sym} {expiry} {float(strike):g}{it['right']} held in this account")
        if limit > stop:
            raise RuntimeError("the limit must be at or under the stop")
        self._close_option(it)
        o = dict(order_id=f"{ref}-ostop", kind="stop", status="Submitted", intent=it, qty=qty, stop=stop, limit=limit)
        self.orders.setdefault(ref, []).append(o)
        return [o["order_id"]]

    def fill_exit(self, ref: str, kind: str, leg: int = 0, price: float | None = None):
        """One resting exit fills at IBKR: its OCA siblings (same leg) are cancelled."""
        for o in self.orders[ref]:
            if o.get("kind") and o.get("leg") == leg and o["status"] == "Submitted":
                if o["kind"] == kind:
                    o["status"], o["filled"], o["avg_price"] = "Filled", o["qty"], price or o["price"] or 0.0
                else:
                    o["status"] = "Cancelled"

    def statuses(self, ref: str) -> list[dict]:
        return [{k: v for k, v in o.items() if k != "intent"} for o in self.orders.get(ref, [])]

    def open_orders(self) -> list[dict]:
        """Working orders. Only bracket stop children are modelled (plus any manual_orders a test adds)."""
        out = [o for o in getattr(self, "manual_orders", []) if o.get("status") != "Cancelled"]
        for ref, orders in self.orders.items():
            for i, o in enumerate(orders):
                it = o["intent"]
                if o.get("kind") and o["status"] == "Submitted":
                    out.append(dict(order_id=o["order_id"], symbol=it["symbol"].upper(), sec_type="OPT",
                                    action="SELL", type={"take": "LMT", "stop": "STP", "thesis": "MKT"}[o["kind"]],
                                    qty=float(o["qty"]), stop=o["price"] if o["kind"] == "stop" else None,
                                    limit=o["price"] if o["kind"] == "take" else None, ref=ref, status="Submitted",
                                    expiry=str(it["expiry"]), strike=float(it["strike"]),
                                    right=str(it["right"]).upper()[:1], conditional=o["kind"] == "thesis"))
                    continue
                if i == 1 and it["type"] == "stock_buy" and o["status"] == "Submitted":
                    out.append(dict(order_id=o["order_id"], symbol=it["symbol"].upper(), sec_type="STK",
                                    action="SELL", type="STP", qty=float(o.get("qty") or it["qty"]),
                                    stop=float(o.get("stop_price") or it.get("server_stop") or it["stop"]),
                                    ref=ref, status="Submitted",
                                    parent=(orders[0]["order_id"] if orders[0]["status"] == "Submitted" else None)))
                if i == 0 and it["type"] == "stock_stop" and o["status"] == "Submitted":    # a standalone stop
                    out.append(dict(order_id=o["order_id"], symbol=it["symbol"].upper(), sec_type="STK",
                                    action="SELL", type="STP LMT", qty=float(o.get("qty") or it["qty"]),
                                    stop=float(o.get("stop_price") or it["stop"]), ref=ref, status="Submitted"))
                if i == 0 and it["type"] == "stock_buy" and o["status"] == "Submitted":      # a working entry
                    out.append(dict(order_id=o["order_id"], symbol=it["symbol"].upper(), sec_type="STK",
                                    action="BUY", type="LMT", qty=float(it["qty"]), ref=ref, status="Submitted"))
        return out

    def fill(self, ref: str, price: float | None = None):
        """Entry fills; a bracket's stop child stays working (as at IBKR)."""
        o = self.orders[ref][0]
        o["status"], o["avg_price"] = "Filled", price or 0.0

    def fill_stop(self, ref: str, price: float | None = None):
        """The protective stop child triggers and fills."""
        o = self.orders[ref][1]
        o["status"], o["avg_price"] = "Filled", price or 0.0
