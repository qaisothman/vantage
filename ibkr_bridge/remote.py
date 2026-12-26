"""Phone approval: mirrors proposals to Supabase and acts on decisions made in the app.

  push      local proposals (last 7 days) -> Supabase bridge_proposals
            (new ones trigger ONE phone push per batch, server-side)
  process   approvals/rejections tapped in the app -> the normal bridge flow:
            approve() still re-runs every risk check against FRESH account data
            and still refuses expired ideas. The tap in the app replaces typing
            'yes'; nothing else is skipped.
  watch     loop: every 20s during US market hours, every minute otherwise. It also starts the timed jobs (jobs.py).

Credentials: remote.json with supabase_url, publishable_key, bridge_secret. The secret
only lets this machine mirror proposals and read decisions. Approving requires the
signed-in owner in the app; the database cannot place orders by itself.
"""
from __future__ import annotations

import json
import os
import time as _time
import urllib.error
import urllib.request
from datetime import datetime, time, timedelta
from pathlib import Path

from .broker import describe
from .config import LONG_TERM_FUNDS, settings_file
from .files import write
from .orderversion import must_match, order_version
from .store import ET, now_utc

CLOSE_TYPES = ("option_close", "put_spread_close", "stock_sell", "stock_cover", "debit_spread_close")


def holding_action(state, ticker) -> dict | None:
    """Action buttons for a push: a REAL alert about a held stock carries {category HOLDING, symbol, qty} —
    iOS shows Sell / Open on the push (press and hold)."""
    sym = str(ticker or "").upper().strip()
    if not sym or sym in ("MARKET", "ORDERS", "STATUS", "SYSTEM", "GENERAL", "ALERTS", "DESK"):
        return None
    try:
        snap = json.loads((Path(state) / "ibkr_live_snapshot.json").read_text())
    except Exception:  # noqa: BLE001
        return None
    qty = sum(float(p.get("qty") or 0) for p in snap.get("all_positions") or []
              if str(p.get("symbol", "")).upper() == sym and p.get("sec_type", "STK") == "STK")
    if qty <= 0:
        return None
    return {"category": "HOLDING", "symbol": sym, "qty": qty}


class RemoteError(RuntimeError):
    pass


class Remote:
    def __init__(self, url: str, publishable_key: str, secret: str, timeout: float = 20):
        self.url, self.key, self.secret, self.timeout = url.rstrip("/"), publishable_key, secret, timeout
        self.state_path = None          # set by load_remote: lets alerts be routed to Claude (agentic.py)

    def _rpc(self, fn: str, body: dict):
        req = urllib.request.Request(
            f"{self.url}/rest/v1/rpc/{fn}", data=json.dumps(body, default=str).encode(), method="POST",
            headers={"apikey": self.key, "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                raw = r.read().decode()
                return json.loads(raw) if raw else None
        except urllib.error.HTTPError as e:
            raise RemoteError(f"{fn}: HTTP {e.code} {e.read().decode()[:300]}") from None
        except urllib.error.URLError as e:
            raise RemoteError(f"{fn}: {e.reason}") from None

    def sync(self, rows: list[dict]) -> dict:
        return self._rpc("bridge_sync", {"p_secret": self.secret, "p_rows": rows})

    def decisions(self) -> list[dict]:
        return self._rpc("bridge_decisions", {"p_secret": self.secret}) or []

    def publish(self, kind: str, doc: dict):
        self._rpc("bridge_publish", {"p_secret": self.secret, "p_kind": kind, "p_doc": doc})

    def ack(self, pid: str, status: str, message: str):
        self._rpc("bridge_ack", {"p_secret": self.secret, "p_id": pid, "p_status": status, "p_message": message})

    # the app's buttons (live.py)
    def requests_pending(self) -> list[dict]:
        return self._rpc("bridge_requests_pending", {"p_secret": self.secret}) or []

    def request_image(self, rid: str) -> str | None:
        """Base64 JPEG the app attached to an Ask (bridge_requests.image)."""
        return self._rpc("bridge_request_image", {"p_secret": self.secret, "p_id": rid})

    def request_done(self, rid: str, status: str, message: str, proposal_id: str | None):
        self._rpc("bridge_request_done", {"p_secret": self.secret, "p_id": rid, "p_status": status,
                                          "p_message": message, "p_proposal_id": proposal_id})

    def alert(self, title: str, body: str, ticker: str = "MARKET", priority: str = "high", kind: str | None = None,
              book: str | None = None, push: bool | None = None, route: bool = True, defer: bool | None = None,
              action: dict | None = None, must: bool = False, hold: bool = False):
        """Push + inbox row. kind: market | guard | orders | brief | kill | system | exits.
        book: 'real' | 'paper' | None (market-wide). Paper rows go to the inbox WITHOUT a push unless push=True: paper
        orders are placed automatically, and the day's brief sums them up. defer=True: context for Claude's next
        check-in, not a Claude run of its own (agentic.deferrable).
        Whether it RINGS is decided in one place (quiet.py); a push it holds back is still an inbox row
        and a line in the day's summary. must=True: the caller already decided it matters (repeats still don't ring)."""
        if route and self.state_path is not None:
            try:                        # events go to Claude first; Claude's push replaces the plain notification
                from . import agentic
                if agentic.should_route(title, body, kind, book, push):
                    ev = dict(title=title, body=body, ticker=ticker, priority=priority, kind=kind, book=book)
                    if defer is not None:
                        ev["defer"] = bool(defer)
                    agentic.enqueue(self.state_path, ev)
                    push = False        # the raw event still lands in the inbox, silently; Claude's push follows
            except Exception:  # noqa: BLE001 — routing must never lose an alert
                pass
        args = {"p_secret": self.secret, "p_title": title, "p_body": body, "p_ticker": ticker, "p_priority": priority}
        if kind:
            args["p_kind"] = kind
        if book:
            args["p_book"] = book
        if push is not None:
            args["p_silent"] = not push
        if action is None and book == "real" and self.state_path is not None:
            action = holding_action(self.state_path, ticker)
        if action:
            args["p_action"] = action
        row = ok = None
        if self.state_path is not None and (push or (push is None and book != "paper")):
            from . import quiet
            ok, row = quiet.check(self.state_path, title, body, ticker, priority, kind, action, must)
            if hold and not must:                  # the caller wants it in the day's summary, not on the phone
                ok = False
            if not ok:
                args["p_silent"] = True
        self._rpc("bridge_alert", args)
        if row is not None:
            quiet.sent(self.state_path, row, bool(ok))        # after the send: a failed one is not "already rang"

    def intel_recent(self) -> list[dict]:
        """Active intel notes (the news brief and what the owner added) from the last 10 days."""
        return self._rpc("intel_recent", {"p_secret": self.secret}) or []

    # Claude on the server (ai.py)
    def review_save(self, pid: str, verdict: str, note: str):
        self._rpc("bridge_review_save", {"p_secret": self.secret, "p_id": pid, "p_verdict": verdict, "p_note": note})

    def intel_add(self, n: dict):
        self._rpc("intel_add", {"p_secret": self.secret, "p_note": n})

    def docs_get(self, kinds: list[str]) -> dict:
        return self._rpc("bridge_docs_get", {"p_secret": self.secret, "p_kinds": kinds}) or {}

    def sleeve_targets_set(self, targets: dict) -> dict:
        return self._rpc("bridge_sleeve_targets_set", {"p_secret": self.secret, "p_targets": targets}) or {}

    def sleeve_targets(self) -> dict | None:
        """The split of the account that the owner saved in the app, as shares of it. None = never set."""
        return self._rpc("bridge_sleeve_targets", {"p_secret": self.secret})


def load_remote(cfg) -> Remote | None:
    """remote.json from $VANTAGE_REMOTE, or the state dir. None = phone approval off."""
    for p in (os.environ.get("VANTAGE_REMOTE"), str(cfg.state_path / "remote.json")):
        if p and os.path.exists(p):
            d = json.load(open(p))
            r = Remote(d["supabase_url"], d["publishable_key"], d["bridge_secret"])
            r.state_path = cfg.state_path
            return r
    return None


def rows_for(store, days: int = 7, now: datetime | None = None) -> list[dict]:
    cutoff = (now or now_utc()) - timedelta(days=days)
    rows = []
    from .desk import is_dropped, is_pending
    for p in store.list(limit=500):
        if datetime.fromisoformat(p["updated_at"]) < cutoff:
            continue
        if is_pending(p) or is_dropped(p):          # on Claude's desk / passed by it (desk.py): not the owner's to act on
            continue
        it = p["intent"]
        try:
            lines = describe(it)
        except (KeyError, ValueError, TypeError):
            lines = []
        rows.append(dict(id=p["id"], created_at=p["created_at"], expires_at=p["expires_at"], status=p["status"],
                         type=it.get("type", "?"), symbol=str(it.get("symbol", "")).upper(), order_lines=lines,
                         rationale=it.get("rationale"), message=p["message"], source=it.get("source"), intent=it,
                         version=order_version(it)))
    return rows


def push(bridge, remote: Remote, now: datetime | None = None) -> dict:
    """Orders -> the app. An order the standing rules are about to place by themselves goes over `quiet`
    (no "1 order to approve" just before "Autopilot placed"); quiet.late_taps rings if it still waits."""
    rows = rows_for(bridge.store, now=now)
    try:
        from . import quiet
        mine, loud = set(), quiet.rang_before(bridge.cfg.state_path)
        told = quiet.told(bridge.cfg.state_path, rows, now)   # the owner already heard of these
        for r in rows:
            if r["status"] == "proposed" and r["id"] not in loud \
                    and (r["id"] in told or quiet.auto_placed(bridge.cfg, bridge.store, r, now or now_utc())):
                r["quiet"] = True
                mine.add(r["id"])
        quiet.mark_orders(bridge.cfg.state_path, rows, mine, now, told)   # remembered BEFORE the sync hides the ring
    except Exception:  # noqa: BLE001 — unsure = every order rings
        for r in rows:
            r.pop("quiet", None)
    return remote.sync(rows)


def _last_closes(state, positions, day):
    """closes(symbol) -> its daily closes, oldest first, for appview.build_account."""
    from .dailybars import closes
    got = closes(state, sorted({p.symbol for p in positions}), day)
    return lambda symbol: [px for _, px in sorted((got.get(symbol) or {}).items())]


PAGES = (("holdings", "holdingplan"), ("activity", "activity"), ("strategies", "strategiesdoc"),
         ("results", "resultscurve"), ("pnl", "pnlbook"))          # document -> the module with its publish()


def publish_docs(bridge, remote: Remote, quote=None, closes=None, now: datetime | None = None,
                 do_sync: bool = False) -> list[str]:
    """Publish the app's read-only documents. One that fails never blocks the others. -> the ones that were published"""
    import importlib

    from . import appview
    from .models import AccountState
    now = now or now_utc()
    state = bridge.cfg.state_path
    snap_path = state / "ibkr_snapshot.json"
    snap = bridge.sync(now) if do_sync or not snap_path.exists() else json.loads(snap_path.read_text())
    st = AccountState.from_dict(snap["account"])
    day = now.astimezone(ET).date()
    if quote is None:
        from .exits import yahoo_quote
        quote = yahoo_quote()
    remote.publish("account", appview.build_account(
        st, bridge.swing_positions(), snap.get("open_orders", []), quote, closes or _last_closes(state, st.positions, day),
        day, bridge.cfg.exits, bridge.cfg.risk.sizing_capital, snap.get("obligations", {}).get("free_cash", st.cash),
        snap.get("generated_at", "")))
    done = ["account"]

    def add(name, publish):
        try:
            publish()
            done.append(name)
        except Exception as e:  # noqa: BLE001
            print(f"{name} skipped: {e}")

    def guard():
        from .guardview import build
        remote.publish("guard", build(bridge, now))

    def controls():
        from .sysctl import publish_controls
        publish_controls(state, remote, bridge.store, bridge.cfg)

    def journal():
        from .journal import run
        run(bridge, remote, now, log=print)

    def option_cap():                         # rings for an option the owner bought in the IBKR app over the cap
        from .optcap import watch
        watch(state, bridge.store, lambda t, b: remote.alert(t, b, kind="orders", book="real", push=True, route=False,
                                                             must=True), now, log=print)

    for name in ("scorecard", "scorecard_live"):
        if (state / f"{name}.json").exists():
            add(name, lambda f=name: remote.publish(
                f, appview.build_scorecard(json.loads((state / f"{f}.json").read_text()))))
    if (state / "brief.json").exists():
        add("brief", lambda: remote.publish("brief", json.loads((state / "brief.json").read_text())))
    add("guard", guard)
    add("controls", controls)
    for name, module in PAGES:
        add(name, lambda m=module: importlib.import_module(f".{m}", __package__).publish(state, bridge.store, remote, now))
    add("journal", journal)
    add("optcap", option_cap)
    return done


CHANGEABLE = ("stock_buy", "stock_sell", "stock_cover", "option_buy", "csp_open", "cc_open", "put_spread_open",
              "option_close",
              "debit_spread_open", "debit_spread_close", "put_spread_close")


MAX_PRICE_MOVE = 0.15            # further away it is another trade: propose it again


def with_changes(intent: dict, qty=None, limit=None) -> dict:
    """The order with the size and price that the owner chose in the app (None = as proposed). A choice that isn't
    allowed is an error, so the order never goes out with other numbers than the ones they confirmed. The full risk
    check in approve() runs on the result."""
    it, notes = dict(intent), []
    cur, old = int(it.get("qty") or 0), float(it.get("limit") or 0)
    q = int(qty) if qty is not None else cur
    lim = round(float(limit), 2) if limit is not None else old
    if (q != cur or lim != old) and it.get("type") not in CHANGEABLE:
        raise ValueError("the size and price of this order can't be changed")
    if q != cur:
        most = max(cur * 3, cur + 2)
        if not 1 <= q <= most:
            raise ValueError(f"the size {q} is not possible here: 1 to {most}")
        it["qty"] = q
        notes.append(f"Size changed by Owner in the app: {cur} -> {q}.")
    if lim != old:
        if abs(lim - old) > MAX_PRICE_MOVE * old:
            raise ValueError(f"the new price {lim:.2f} is more than {MAX_PRICE_MOVE:.0%} away from {old:.2f}")
        if it.get("type") == "stock_buy" and it.get("stop") and lim <= float(it["stop"]):
            raise ValueError(f"the new price {lim:.2f} is at or under the stop {float(it['stop']):.2f}")
        it["limit"] = lim
        notes.append(f"Price changed by Owner in the app: {old:.2f} -> {lim:.2f}.")
    if notes:
        it["rationale"] = " ".join([it.get("rationale") or "", *notes]).strip()
    return it


def approve_as_seen(bridge, local: dict, d: dict, now=None) -> dict:
    """The owner's tap approves one exact order: the version on their screen, with the size and price they chose."""
    pid, was = local["id"], local["intent"]
    if local["status"] != "proposed":                      # already sent: the record must keep what is at IBKR
        return bridge.approve(pid, lambda lines, st: True, now=now, by="Owner")        # says so
    if not d.get("decided_version"):
        raise ValueError("this approval doesn't say which order was on the screen. Open it in Orders and approve it there.")
    must_match(was, d["decided_version"])
    it = with_changes(was, d.get("decided_qty"), d.get("decided_limit"))
    if it != was:
        bridge.store.set_intent(pid, it, now)
        for kind, k in (("resized", "qty"), ("repriced", "limit")):
            if it.get(k) != was.get(k):
                bridge.store.log(pid, kind, {"from": was.get(k), "to": it.get(k)}, now)
        bridge.store.db.commit()
    return bridge.approve(pid, lambda lines, st: True, now=now, by="Owner", version=order_version(it),
                          tap=d.get("decided_at"))


REJECT_CANCELS = ("stock_buy", "option_buy", "debit_spread_open")      # BUY entries (cancel_ref entry_only)


def _cancellable_on_reject(bridge, p) -> bool:
    """A real opening order that is working at IBKR. Exits / stops are never cancelled by a Reject (cancelling a
    protective stop must be the owner's explicit word in chat, never a side effect of a tap on an old card)."""
    it = p.get("intent") or {}
    try:
        live = bridge.is_live(it)
    except Exception:  # noqa: BLE001
        live = it.get("account") == "live"
    return bool(live) and it.get("type") in REJECT_CANCELS


def process(bridge, remote: Remote, now: datetime | None = None) -> list[dict]:
    """Act on every unconsumed decision from the app. Each one is acknowledged exactly once."""
    from . import sending
    now, out = now or now_utc(), []
    try:
        sending.settle(bridge, now)                        # first: is an order from an interrupted pass at IBKR?
    except Exception as e:  # noqa: BLE001 — the taps below still count
        print(f"order lookup skipped: {e!r}")
    for d in remote.decisions():
        pid, decision = d["id"], d["decision"]
        local = bridge.store.get(pid)
        if not local:
            remote.ack(pid, "error", "unknown on the server"); out.append((pid, "error")); continue
        if decision == "approve" and local and local["status"] == "approved":
            continue                                       # being sent, or looked up at IBKR: answered when that is known
        if decision == "approve" and local and (local["status"] in ("submitted", "filled")
                                                or sending.used(bridge.store, pid, d.get("decided_at"))):
            sent = local["status"] in ("submitted", "filled", "cancelled")       # this tap has done its work
            again = " Approve it again to send it." if local["status"] == "proposed" else ""
            remote.ack(pid, local["status"], local["message"] if sent else
                       f"NOT SENT — {local['message'].removeprefix('not sent: ')}.{again}")
            out.append((pid, local["status"]))
            continue
        waiting = decision == "reject" and local["status"] == "approved" and _cancellable_on_reject(bridge, local)
        if not (waiting and bridge.store.events_for(pid, "app_reject")):
            bridge.store.log(pid, f"app_{decision}", {k: d.get(k) for k in ("decided_at", "decided_version")}, now)
            bridge.store.db.commit()
        if decision == "reject":
            if waiting:
                continue        # being sent, or looked up at IBKR: the Reject is answered when that is known (sending.py)
            if local["status"] == "proposed":
                bridge.reject(pid, "rejected in the app", now=now)
            elif local["status"] == "submitted" and _cancellable_on_reject(bridge, local):
                # A standing rule can place the buy seconds before the owner's Reject arrives: a Reject on a
                # WORKING buy cancels it at IBKR.
                from .agentic import cancel_working_buy
                cancel_working_buy(bridge, local, "you rejected it in the app after it had been sent",
                                   "Owner (app reject)", remote, statuses=("submitted",), leave_to_refresh=True, now=now)
            p = bridge.store.get(pid)
            remote.ack(pid, p["status"], p["message"]); out.append((pid, p["status"])); continue
        try:
            p = approve_as_seen(bridge, local, d, now)
            msg = p["message"]
        except sending.Unconfirmed:
            continue                                       # IBKR's answer is missing: the next pass looks the order up
        except (ValueError, RuntimeError) as e:
            p = bridge.store.get(pid)
            msg = f"NOT SENT — {e}"
        remote.ack(pid, p["status"], msg)
        out.append((pid, p["status"]))
    if out:
        push(bridge, remote, now)
    return out


def _fill_prices(state, st) -> int:
    """With one login over several accounts IBKR sometimes returns real positions without a market price (average
    cost instead). The IBKR price stream (stream.py) has the live price of every held stock: use it for those
    rows. -> rows filled."""
    try:
        from .stopchase import stream_quotes
        q = stream_quotes(Path(state))
    except Exception:  # noqa: BLE001
        return 0
    n = 0
    for p in getattr(st, "positions", None) or []:
        if p.sec_type != "STK" or (p.market_price and abs(float(p.market_price) - float(p.avg_cost or 0)) > 1e-6):
            continue
        last = float((q.get(str(p.symbol).upper()) or {}).get("last") or 0)
        if last > 0:
            p.market_price = last
            n += 1
    return n


def _prev_snapshot_orders(state_path) -> list[dict]:
    try:
        return json.loads((Path(state_path) / "ibkr_live_snapshot.json").read_text()).get("open_orders") or []
    except Exception:  # noqa: BLE001
        return []


def _prev_orders_at(state_path):
    try:
        d = json.loads((Path(state_path) / "ibkr_live_snapshot.json").read_text())
        return d.get("orders_at") or d.get("at")
    except Exception:  # noqa: BLE001
        return None


def _safe_orders(b) -> list[dict] | None:
    """None = the read FAILED. A failed read must not be saved as "no orders": every holding would look unprotected
    and the fixer could replace a real stop with the bought-with level."""
    try:
        return b.open_orders()
    except Exception:  # noqa: BLE001
        return None


STOP_TYPES = ("STP", "STP LMT", "TRAIL", "TRAIL LIMIT")


def order_problems(positions, orders: list[dict], store=None, account: str | None = None,
                   long_term: tuple = LONG_TERM_FUNDS) -> list[dict]:
    """Pure-ish audit of what is REALLY working at IBKR vs what is held. -> [{key, symbol, what}]:
      over      a SELL stop for more shares than held (it would open a short)
      naked     a working stock BUY with no protective stop attached (fills unprotected)
      below     a working BUY under the stop of the shares already held (stop sells, then the buy fills lower)"""
    held = {}
    for p in positions:
        if p.sec_type == "STK" and p.qty > 0:
            held[p.symbol] = held.get(p.symbol, 0.0) + p.qty
    buys = [o for o in orders if o.get("sec_type") == "STK" and o.get("action") == "BUY"]
    buy_ids = {o.get("order_id") for o in buys}
    stops = [o for o in orders if o.get("sec_type") == "STK" and o.get("action") == "SELL" and o.get("type") in STOP_TYPES]
    out = []
    for sym, q in held.items():
        mine = [o for o in stops if o.get("symbol") == sym and not (o.get("parent") and o["parent"] in buy_ids)]
        cov = sum(float(o.get("qty") or 0) for o in mine)
        if cov > q + 1e-9:
            out.append(dict(key=f"over:{sym}", symbol=sym,
                            what=f"{sym}: stop(s) for {cov:g} shares but only {q:g} held — if it triggers it opens a "
                                 f"SHORT of {cov - q:g}"))
        top = max((float(o.get("stop") or 0) for o in mine), default=0)
        for b in buys:
            if b.get("symbol") == sym and top and float(b.get("limit") or 0) < top:
                out.append(dict(key=f"below:{sym}:{b.get('ref')}", symbol=sym,
                                what=f"{sym}: a buy of {b.get('qty'):g} @ {b.get('limit')} sits UNDER the stop {top:g} on "
                                     f"the {q:g} shares held — the stop would sell, then the buy fills lower"))
    gone, byhand = {}, set()                           # stops on a stock no longer held
    for o in stops:
        sym = o.get("symbol")
        if sym in held or (o.get("parent") and o["parent"] in buy_ids):
            continue
        gone[sym] = gone.get(sym, 0.0) + float(o.get("qty") or 0)
        if not o.get("ref"):
            byhand.add(sym)
    for sym, cov in gone.items():
        out.append(dict(key=f"nostock:{account or ''}:{sym}", symbol=sym,
                        what=f"{sym}: stop(s) for {cov:g} shares but none are held — if it triggers it opens a SHORT "
                             f"of {cov:g} " + ("(placed by hand: cancel it in IBKR)" if sym in byhand else
                                               "(the positions fixer tries to cancel it; if it can't you get an alert)")))
    for b in buys:
        if b.get("type") not in ("LMT", "MKT"):
            continue
        child = [o for o in stops if o.get("parent") == b.get("order_id")]
        if child:
            continue
        if str(b.get("symbol") or "").upper() in long_term:
            continue                                       # held for the long term: no stop needed
        out.append(dict(key=f"naked:{b.get('ref') or b.get('order_id')}", symbol=b.get("symbol"),
                        what=f"{b.get('symbol')}: working BUY {b.get('qty'):g} @ {b.get('limit')} has NO stop attached — "
                             f"it would fill unprotected"))
    if account:
        out += vanished(orders, store, account)
    return out


def vanished(orders: list[dict], store, account: str | None = None, min_age_min: float = 15) -> list[dict]:
    """Live buys the store says are WORKING but IBKR doesn't list anymore: IBKR can cancel an order without a reason
    while the store still says 'submitted'."""
    if store is None:
        return []
    from datetime import datetime, timezone
    refs = {o.get("ref") for o in orders if o.get("ref")}
    now = datetime.now(timezone.utc)
    out = []
    for p in store.list(statuses=("submitted",), limit=300):
        it = p["intent"]
        if it.get("account") != "live" or it.get("type") != "stock_buy" or p["id"] in refs:
            continue
        if (it.get("ibkr_account") or "") != account:
            continue
        try:
            t = datetime.fromisoformat(str(p.get("submitted_at") or p["updated_at"]))
            if t.tzinfo is None:
                t = t.replace(tzinfo=timezone.utc)
            if (now - t).total_seconds() < min_age_min * 60:
                continue
        except Exception:  # noqa: BLE001
            continue
        if store.events_for(p["id"], "fill"):
            continue
        out.append(dict(key=f"gone:{p['id']}", symbol=it.get("symbol"),
                        what=f"{it.get('symbol')}: the BUY {it.get('qty')} @ {it.get('limit')} ({p['id']}) is no longer "
                             f"working at IBKR (cancelled there) — re-place it or drop it"))
    return out


def _order_audit(bridge, remote, acct: str, role: str, st, orders: list[dict], log=print):
    """Every live_holdings pass: write .state/order_audit.json (System check shows it) and send each NEW problem
    once a day to Claude's dispatcher (kind guard -> it fixes what is its to fix: fit/cancel stops, withdraw)."""
    from datetime import datetime as _dt
    probs = order_problems(st.positions, orders, getattr(bridge, "store", None), account=acct,
                           long_term=tuple(bridge.cfg.live.long_term_funds))
    p = bridge.cfg.state_path / "order_audit.json"
    old = json.loads(p.read_text()) if p.exists() else {}
    day = _dt.now().strftime("%Y-%m-%d")
    seen = set(old.get("seen", [])) if old.get("day") == day else set()
    rows = old.get("accounts", {}) if isinstance(old.get("accounts"), dict) else {}
    rows[acct] = probs
    for pr in probs:
        if pr["key"] in seen:
            continue
        seen.add(pr["key"])
        log(f"ORDER AUDIT: {pr['what']}")
        if remote is not None:
            try:
                remote.alert(f"Order problem: {pr['symbol']}", pr["what"], str(pr["symbol"]), "high", "guard",
                             book="real")
            except Exception:  # noqa: BLE001
                pass
    p.write_text(json.dumps(dict(day=day, seen=sorted(seen), accounts=rows,
                                 at=_dt.now().astimezone().isoformat(timespec="seconds")), default=str))


def _working_buy_ids(orders: list[dict]) -> set:
    return {o.get("order_id") for o in orders if o.get("action") == "BUY" and o.get("order_id")}


def _orphan_stops(bridge, remote, acct: str, role: str, st, orders: list[dict], log=print):
    """A resting SELL stop for more shares than the account holds (e.g. after the owner moved the shares to another
    account in the IBKR portal) would OPEN A SHORT if it triggers. Push once per order; never cancels by itself.
    Stops that are children of a buy that hasn't filled yet are fine."""
    from .accounts import LABEL
    bad = [o for o in orders if o.get("sec_type") == "STK" and o.get("action") == "SELL"
           and o.get("type") in STOP_TYPES
           and float(o.get("qty") or 0) > st.stock_qty(str(o.get("symbol"))) + 1e-9
           and (not o.get("parent")                     # a FILLED buy's stop on 0 shares counts too
                or (o["parent"] not in _working_buy_ids(orders) and st.stock_qty(str(o.get("symbol"))) <= 1e-9))]
    if not bad:
        return
    p = bridge.cfg.state_path / "orphan_stops.json"
    seen = set(json.loads(p.read_text())) if p.exists() else set()
    for o in bad:
        key = f"{acct}:{o.get('perm_id')}"
        if key in seen:
            continue
        seen.add(key)
        held = st.stock_qty(str(o["symbol"]))
        msg = (f"{LABEL.get(role, role)} account has a SELL stop for {o['qty']:g} {o['symbol']} @ {o.get('stop')} "
               f"but holds {held:g}. If it triggers it opens a SHORT. "
               + ("The positions fixer tries to cancel this leftover stop after a fresh check; if it can't, a "
                  "second alert says so." if held <= 1e-9 and o.get("ref") else
                  "Cancel it in IBKR (shares moved to another account?) and re-protect the shares where they are now."))
        log(f"ORPHAN STOP: {msg}")
        if remote is not None:
            try:
                remote.alert(f"Cancel the {o['symbol']} stop in {LABEL.get(role, role)}", msg, str(o["symbol"]),
                             "high", "guard", book="real")
            except Exception:  # noqa: BLE001
                pass
    p.write_text(json.dumps(sorted(seen)[-200:]))


def short_positions(positions) -> list[tuple[str, float]]:
    """Stock/ETF positions below zero. (pure) The system never shorts, so every one is a mistake."""
    return [(p.symbol, p.qty) for p in positions if p.sec_type == "STK" and p.qty < -1e-9]


STALE_COVER = 0.01          # a waiting cover this far under the ask is re-priced
STALE_COVER_MIN = 15        # ... once it has waited this long (minutes), so the price isn't chased every pass


def prepare_cover(bridge, acct: str, sym: str, short_qty: float, log=print, only_refresh: bool = False) -> bool:
    """Put a BUY TO COVER for the whole short in Orders — it waits for the owner's tap (never auto-placed: not a
    standing-rule close). Skips when one is already waiting/working. -> True when a cover is waiting."""
    q = int(abs(short_qty))
    if q <= 0:
        return False
    waiting = [p for p in bridge.store.list(statuses=("proposed",), limit=300)
               if p["intent"].get("type") == "stock_cover" and str(p["intent"].get("symbol", "")).upper() == sym]
    if only_refresh and not waiting:
        return False                                   # nothing waiting (the owner skipped it, or it is at IBKR): leave it
    try:
        from . import ai as _ai
        qt = _ai.quotes([sym]).get(sym) or {}
    except Exception:  # noqa: BLE001
        qt = {}
    ref = float(qt.get("ask") or qt.get("last") or 0)
    covers = [p for p in bridge.store.list(statuses=("proposed", "approved", "submitted"), limit=300)
              if p["intent"].get("type") == "stock_cover" and str(p["intent"].get("symbol", "")).upper() == sym]
    stale = None
    from datetime import timezone
    if covers:
        # A cover that waits for approval under the current ask can never fill. A WAITING cover more than
        # STALE_COVER under the ask and older than STALE_COVER_MIN is replaced at the ask — never while another
        # cover is already going out (two would fill and leave the account long), and the old one is withdrawn
        # only once the new one is waiting (a failed propose must not leave the short with none).
        if any(p["status"] != "proposed" for p in covers) or len(covers) > 1 or ref <= 0:
            return True
        c = covers[0]
        try:
            age = (datetime.now(timezone.utc) - datetime.fromisoformat(str(c["created_at"]))).total_seconds()
        except Exception:  # noqa: BLE001
            age = 0.0
        if float(c["intent"].get("limit") or 0) >= ref * (1 - STALE_COVER) or age < STALE_COVER_MIN * 60:
            return True
        stale = c
    if ref <= 0:
        return False
    it = dict(type="stock_cover", symbol=sym, qty=q, limit=round(ref * 1.003, 2), account="live", purpose="sleeve",
              ibkr_account=acct, tif="DAY",
              rationale=(f"BUY TO COVER: the account is short {q} {sym} (a sell was bigger than the shares held). "
                         f"This buys back exactly {q} and leaves 0 — limit {ref * 1.003:.2f} (ask +0.3%), "
                         "works pre/after market."),
              meta={"strategy": "protect", "cover": True})
    try:
        p = bridge.propose(it)
        log(f"cover prepared: {p.get('id')} {p.get('status')} {p.get('message') or ''}")
    except Exception as e:  # noqa: BLE001
        log(f"cover not prepared for {sym}: {e}")
        return stale is not None                       # the old cover still waits
    if p.get("status") != "proposed":
        return stale is not None
    if stale is not None:
        cur = bridge.store.get(stale["id"])
        if cur and cur["status"] == "proposed":
            bridge.store.set_status(stale["id"], "rejected", f"re-priced: limit {stale['intent'].get('limit')} was "
                                    f"under the ask {ref:.2f} and could not fill — replaced by {p.get('id')}")
    return True


def _short_alarm(bridge, remote, acct: str, role: str, st, log=print):
    """Any short stock position in a real account rings at once (once per symbol+size per day). A manual sell of more
    shares than held leaves the account short."""
    from .accounts import LABEL
    shorts = short_positions(st.positions)
    if not shorts:
        return
    from datetime import datetime as _dt
    p = bridge.cfg.state_path / "short_alarm.json"
    seen = set(json.loads(p.read_text())) if p.exists() else set()
    day = _dt.now().strftime("%Y-%m-%d")
    for sym, q in shorts:
        key = f"{day}:{acct}:{sym}:{q:g}"
        if key in seen:
            prepare_cover(bridge, acct, sym, q, log, only_refresh=True)    # keeps a waiting cover's price fillable
            continue
        seen.add(key)
        ready = prepare_cover(bridge, acct, sym, q, log)
        msg = (f"{LABEL.get(role, role)} account is SHORT {abs(q):g} {sym}. The system never shorts — this came from "
               f"a sell for more shares than were held (or a stop that was too big). A short has no ceiling on its "
               f"loss. " + (f"A BUY TO COVER {abs(q):g} {sym} is ready in Orders — one tap flattens it." if ready else
                            f"To flatten: BUY {abs(q):g} {sym} (limit near the ask; works pre/after market)."))
        log(f"SHORT POSITION: {msg}")
        if remote is not None:
            try:
                remote.alert(f"You are SHORT {abs(q):g} {sym}", msg, sym, "high", "guard", book="real", route=False)
            except Exception:  # noqa: BLE001
                pass
    p.write_text(json.dumps(sorted(seen)[-200:]))


def _account_card(acct: str, role: str, st, min_funded: float) -> dict:
    from .accounts import LABEL, mask

    def row(p):
        mult = 100 if p.sec_type == "OPT" else 1
        return dict(symbol=p.symbol, secType=p.sec_type, qty=p.qty, price=p.market_price,
                    value=round(p.qty * p.market_price * mult, 2), cost=round(p.qty * p.avg_cost * mult, 2),
                    desc=f"{p.symbol} {p.expiry} {p.strike:g}{p.right}" if p.sec_type == "OPT" else p.symbol)
    funded = st.net_liq >= min_funded
    return dict(id=mask(acct), role=role, label=LABEL[role], netLiq=round(st.net_liq, 2), cash=round(st.cash, 2),
                positions=[row(p) for p in st.positions], funded=funded,
                note=None if funded or role == "active" else
                f"Not funded yet: its trades go to the Active account until it holds ${min_funded:,.0f}.")


def _publish_real_account(bridge, remote, cards: list[dict], all_pos: list[dict]):
    """All real accounts together, in the shape of the paper 'account' document, so that a page can show either."""
    from dataclasses import fields

    from . import appview
    from .exits import yahoo_quote
    from .models import AccountState, Position
    now, state = now_utc(), bridge.cfg.state_path
    known = {f.name for f in fields(Position)}
    pos = [Position(**{k: v for k, v in p.items() if k in known}) for p in all_pos]
    cash = sum(c.get("cash") or 0 for c in cards)
    real = AccountState("REAL", sum(c.get("netLiq") or 0 for c in cards), cash, cash, pos, now.isoformat())
    day = now.astimezone(ET).date()
    doc = appview.build_account(real, bridge.swing_positions(live=True), [], yahoo_quote(), _last_closes(state, pos, day),
                                day, bridge.cfg.exits, None, real.cash, now.isoformat(timespec="minutes"))
    doc.update(accountId=" + ".join(c["id"] for c in cards), isPaper=False)
    remote.publish("account_live", doc)


def _follow_theses(bridge, log):
    """The theses follow what is really held (mind.py)."""
    from . import mind
    from .agentic import enqueue
    state = bridge.cfg.state_path
    res = mind.sync(state, bridge.store, enqueue=lambda ev: enqueue(state, ev))
    mind.watch(state, lambda ev: enqueue(state, ev))
    for k in res.get("closed") or []:
        log(f"mind: {k} closed")
    if res.get("error"):
        log(f"mind sync: {res['error']}")


def live_holdings(bridge, log=print, remote=None) -> list[dict] | None:
    """Reads every real account: checks its orders, updates the loss brake (it follows the Active account), writes the
    snapshot that the guard and Claude read, and publishes the app's account pages. -> one card per account; None when
    live trading is off or the Active account can't be read."""
    if bridge.live_factory is None:
        return None
    from . import brake, heat
    from .accounts import LABEL, mask
    state, live = bridge.cfg.state_path, bridge.cfg.live
    active = str(live.account)
    cards, all_pos, all_orders, unread = [], [], [], []
    brake_now, active_dict = {}, None
    before = _prev_snapshot_orders(state)
    read_at = now_utc().isoformat(timespec="seconds")            # the positions are as of now, not as of the write below
    for acct, role in bridge.live_accounts().items():
        acct_read_at = now_utc().isoformat(timespec="seconds")
        try:
            st, orders = bridge._with_broker(True, lambda b: (b.account_state(), _safe_orders(b)), live=True, account=acct)
            _fill_prices(state, st)
            if orders is None:                                    # unknown is not "none": keep the last known ones
                unread.append(acct)
                log(f"live {acct}: IBKR's open orders could not be read — keeping the last known ones (unknown)")
                all_orders += [o for o in before if o.get("account") == acct]
            else:
                _orphan_stops(bridge, remote, acct, role, st, orders, log)
                _order_audit(bridge, remote, acct, role, st, orders, log)
                all_orders += [{**o, "account": acct} for o in orders]
            _short_alarm(bridge, remote, acct, role, st, log)
        except Exception as e:  # noqa: BLE001
            log(f"live account {mask(acct)} not readable: {e}")
            if acct == active:
                return None
            cards.append(dict(id=mask(acct), role=role, label=LABEL[role], error=str(e)[:120]))
            continue
        if acct == active:
            active_dict = st.to_dict()
            brake_now = brake.update(state, st.net_liq, float(live.brake_drawdown), now_utc())
            if brake_now.get("on"):
                log(f"LIVE BRAKE ON: {brake_now.get('why')}")
        all_pos += [{**p, "account": acct, "role": role, "read_at": acct_read_at} for p in st.to_dict()["positions"]]
        cards.append(_account_card(acct, role, st, float(live.min_funded)))
    now = now_utc().isoformat(timespec="seconds")
    write(state / "ibkr_live_snapshot.json", json.dumps(          # account = the Active one, all_positions = every one
        {"account": active_dict, "all_positions": all_pos, "accounts": cards, "open_orders": all_orders,
         "orders_ok": not unread, "orders_failed": unread, "orders_at": _prev_orders_at(state) if unread else now,
         "read_at": read_at, "at": now}, default=str))

    def publish_cards():
        first = next((c for c in cards if c["role"] == "active"), {})
        remote.publish("live_account", dict(
            accountId=first.get("id"), netLiq=first.get("netLiq"), cash=first.get("cash"),
            positions=first.get("positions", []), asOf=now_utc().isoformat(timespec="minutes"),
            mode="full" if live.sleeve_enabled else "shield",
            brake=bool(brake_now.get("on")), high=brake_now.get("peak"),
            accounts=cards, totalNetLiq=round(sum(c.get("netLiq") or 0 for c in cards), 2)))

    steps = [("theses", lambda: _follow_theses(bridge, log)),
             ("risk at the stops", lambda: heat.publish(state, bridge.store, remote, log))]
    if remote is not None:
        steps += [("account_live", lambda: _publish_real_account(bridge, remote, cards, all_pos)),
                  ("live_account", publish_cards)]
    for name, step in steps:
        try:
            step()
        except Exception as e:  # noqa: BLE001
            log(f"{name} skipped: {e!r}")
    return cards


def _tday(et) -> bool:
    """A US trading day (mcal.py: weekends, NYSE holidays and IBKR's own hours)."""
    from .mcal import is_trading_day
    return is_trading_day(et)


def market_hours(now: datetime) -> bool:
    from .mcal import close_time
    et = now.astimezone(ET)
    c = close_time(et.date())
    if c is None:
        return False
    end = (datetime.combine(et.date(), c) + timedelta(minutes=5)).time()
    return time(9, 25) <= et.time() <= end


def moved_to_server(state_path) -> bool:
    """True on this computer once the server took over (file <state>/RUNS_ON_SERVER; the server itself
    sets VANTAGE_SERVER=1 and never has that file). Two watchers would double-handle every decision."""
    return (Path(state_path) / "RUNS_ON_SERVER").exists() and not os.environ.get("VANTAGE_SERVER")


REFRESH_S = 300                 # fills, stops that filled and the account, while a session is open
REFRESH_PENDING_S = 60          # ... when a bought option still waits for its exit at IBKR
REFRESH_IDLE_S = 7200           # ... outside every session
RETRY_S = 300                   # after a failed order pass: IB Gateway is probably down
SPLIT_S = 60                    # how often to look for a new account split from the app
EOD = (time(16, 10), time(18, 0))


def extended_hours(now: datetime) -> bool:
    """04:00-20:15 New York on trading days. The last quarter of an hour sees the DAY orders that expired at 20:00."""
    et = now.astimezone(ET)
    return _tday(et) and time(4, 0) <= et.time() <= time(20, 15)


def _runs_by_itself(bridge, p: dict) -> bool:
    """A paper order (the test bench), or a real one that a standing rule covers."""
    if not bridge.is_live(p["intent"]):
        return bridge.cfg.paper_autopilot
    from .standing import rule_for
    return rule_for(bridge.cfg, bridge.store, p) is not None


def _positions_event(state) -> float:
    """When the price stream last saw a position change at IBKR (stream.watch_positions). 0 = never."""
    try:
        return float(json.loads((Path(state) / "stream" / "positions_changed.json").read_text()).get("ts") or 0)
    except Exception:  # noqa: BLE001
        return 0.0


def _publish_guard(bridge, remote, now):
    from .guardview import build
    remote.publish("guard", build(bridge, now))


def _publish_sleeves(bridge, remote, log):
    from .sleeves import publish
    publish(bridge.cfg.state_path, bridge.store, remote, log)


def end_of_day(bridge, remote, now: datetime, log=print):
    """After the close: the final fills, then every trade graded, the strategies' report card and the brief."""
    from . import brief, report, scorecard
    from .exits import yahoo_quote
    day, state = now.astimezone(ET).date(), bridge.cfg.state_path
    bridge.refresh(now)
    close_on, last = scorecard.yahoo_prices()
    sc = scorecard.run(bridge.store, state, close_on, yahoo_quote(), last, day, live=bridge.live_factory is not None)
    try:
        report.run(state, sc["trades"], sc.get("live_trades"), day, remote, log)
    except Exception as e:  # noqa: BLE001
        log(f"evidence skipped: {e}")
    try:
        doc = brief.build(bridge, sc["trades"], sc.get("live_trades"), now)
        brief.send(remote, doc, state)
        log(f"brief: {doc['headline']}")
    except Exception as e:  # noqa: BLE001
        log(f"brief skipped: {e}")
    publish_docs(bridge, remote, now=now, do_sync=True)
    log("end-of-day scorecard published")


class Watcher:
    """One pass every 20 s in market hours, every minute otherwise.

    The protect process does everything that protects money, with a faster tick. A pass does that work itself only when
    it can take the protect lock, which means that the protect process is down."""

    def __init__(self, bridge, remote: Remote, log=print):
        from .jobs import Jobs
        self.bridge, self.remote, self._raw_log = bridge, remote, log
        self.state = bridge.cfg.state_path
        self.jobs = Jobs(bridge.cfg, bridge.store, live=bridge.live_factory is not None, log=self.log)
        self.orders_sig = None
        self.refreshed = self.guarded = self.split_checked = self.autopilot_retry = 0.0
        self.position_event = _positions_event(self.state)
        self.split = None
        self.eod_done = None
        self.started = self.fingerprint()
        bridge.notify = self.ring

    def fingerprint(self) -> tuple:
        here = Path(__file__).parent
        files = [*here.glob("*.py"), *here.glob("strategy/*.py"), settings_file(), self.state / "overrides.json"]
        return tuple((str(f), f.stat().st_mtime if f.exists() else 0) for f in files)

    def log(self, m, *a, **k):
        """Trouble lines also land where Claude can read them."""
        self._raw_log(f"{now_utc().astimezone(ET):%H:%M:%S} {m}", *a, **k)
        try:
            from .sysctl import note_error
            note_error(self.state, m)
        except Exception:  # noqa: BLE001
            pass

    def ring(self, title, body, ticker):
        """Real orders that go out by themselves ring."""
        try:
            self.remote.alert(title, body, ticker, "high", kind="orders", book="real", push=True)
        except Exception as e:  # noqa: BLE001
            self.log(f"autopilot push failed: {e}")

    # ---- the parts of a pass
    def autopilot(self, now):
        if self.autopilot_retry > _time.time():
            return
        if not any(_runs_by_itself(self.bridge, p) for p in self.bridge.store.list(statuses=("proposed",))):
            return
        try:
            placed = self.bridge.autopilot(now)
        except Exception as e:  # noqa: BLE001
            self.autopilot_retry = _time.time() + RETRY_S
            return self.log(f"autopilot waiting for IB Gateway: {e}")
        for p in placed:
            self.log(f"autopilot {p['id']} -> {p['status']}")
        if placed:
            push(self.bridge, self.remote, now)

    def digest(self, now):
        from .quiet import maybe_digest
        maybe_digest(self.bridge, self.remote, now, log=self.log)

    def ship(self, now):
        """Copies off this machine: the record of real orders, Claude's decisions."""
        from . import audit, decisions
        audit.ship(self.bridge.store, self.remote, self.state, log=self.log)
        decisions.ship(self.state, self.remote)

    def quotes(self, now):
        """The app's live prices when the price stream is down."""
        from .liveview import fallback_publish
        fallback_publish(self.state, self.remote)

    def requests(self, now):
        from .live import URGENT_KINDS, process_requests
        made = process_requests(self.bridge, self.remote, now=now, skip=URGENT_KINDS)
        for rid, what in made:
            self.log(f"app request {str(rid)[:8]} -> {what}")
        if made:
            push(self.bridge, self.remote, now)
            _publish_guard(self.bridge, self.remote, now)

    def refresh(self, now):
        """The accounts and the app's pages. Also before the open and after the close: a stop can fill there, and an old
        snapshot would still show the shares."""
        session = market_hours(now) or extended_hours(now)
        every = (REFRESH_IDLE_S if not session else
                 REFRESH_PENDING_S if market_hours(now) and self.bridge.protect_pending() else REFRESH_S)
        event = _positions_event(self.state)
        moved = event > self.position_event
        self.position_event = max(event, self.position_event)
        if moved:
            self.log("position change at IBKR -> refreshing now")
        if not moved and _time.time() - self.refreshed <= every:
            return
        self.refreshed, read = _time.time(), False
        try:
            self.bridge.refresh(now)
            live_holdings(self.bridge, self.log, self.remote)
            _publish_sleeves(self.bridge, self.remote, self.log)
            read = True
        except Exception as e:  # noqa: BLE001 — Gateway down: the pages still show the last snapshot
            self.log(f"reading the accounts skipped: {e}")
        publish_docs(self.bridge, self.remote, now=now, do_sync=read and market_hours(now))

    def account_split(self, now):
        """The owner changed the split in the app: the page follows within a minute."""
        if _time.time() - self.split_checked <= SPLIT_S:
            return
        self.split_checked = _time.time()
        split = self.remote.sleeve_targets()
        if split != self.split:
            self.split = split
            _publish_sleeves(self.bridge, self.remote, self.log)

    def close_of_day(self, now):
        et = now.astimezone(ET)
        if _tday(et) and EOD[0] <= et.time() <= EOD[1] and self.eod_done != et.date():
            self.eod_done = et.date()
            end_of_day(self.bridge, self.remote, now, self.log)

    def earnings_tonight(self, now):
        """One push for reports before the next open."""
        et = now.astimezone(ET)
        sent = self.state / "earnwatch" / f"sent-{et.date().isoformat()}.json"
        if _tday(et) and time(13, 10) <= et.time() <= time(15, 30) and not sent.exists():
            from .earnwatch import run
            run(self.state, self.remote, now, self.log)

    def orders(self, now):
        """Orders -> the app, only when something changed."""
        rows = rows_for(self.bridge.store, now=now)
        sig = [(r["id"], r["status"], r["message"], r["expires_at"]) for r in rows]
        if sig != self.orders_sig:
            self.remote.sync(rows)
            self.orders_sig = sig

    def protect(self, now) -> dict:
        """The protect process's work, while it is down."""
        from . import protect
        protect.taps_pass(self.bridge, self.remote, now, self.log)
        guard = self.bridge.cfg.guard
        if guard.enabled and market_hours(now) and _time.time() - self.guarded >= guard.interval_sec:
            self.guarded = _time.time()
            protect.guard_pass(self.bridge, self.remote, now, self.log)
        return protect.fast_pass(self.bridge, self.remote, now, self.log)

    # ---- the loop
    def tick(self, now) -> None:
        try:                                   # jobhealth.py restarts a watcher whose heartbeat is old
            (self.state / "watch_heartbeat").write_text(now.isoformat(timespec="seconds"))
        except OSError:
            pass
        from .protect import claim, release
        own = claim(self.state, wait=0)
        parts = [("autopilot", self.autopilot)]
        if own:
            parts.append(("protection", self.protect))
        parts += [("day's summary", self.digest), ("jobs", lambda t: self.jobs.tick(t, self.bridge)),
                  ("copies off the server", self.ship), ("live prices", self.quotes), ("app requests", self.requests),
                  ("refresh", self.refresh), ("account split", self.account_split), ("end of day", self.close_of_day),
                  ("earnings watch", self.earnings_tonight), ("orders to the app", self.orders)]
        try:
            for name, part in parts:
                try:
                    part(now)
                except Exception as e:  # noqa: BLE001 — one part that fails never stops the others
                    self.log(f"{name} skipped: {e!r}")
        finally:
            release(own)

    def pause_s(self, now) -> int:
        """A stressed night is watched as closely as the day."""
        from .stopchase import session
        from .tempo import current
        hot = market_hours(now) or session(now) is not None
        hot = hot or (current(self.state).get("level") or "calm") in ("stressed", "storm")
        return 20 if hot else 60

    def run(self):
        from .wake import sleep
        while True:
            if moved_to_server(self.state):
                return self.log("the cloud server took over — stopping here")
            if self.fingerprint() != self.started:
                return self.log("code or settings changed — restarting to pick it up")
            now = now_utc()
            self.tick(now)
            sleep(self.remote, self.pause_s(now), log=self.log)      # a tap in the app ends the sleep


def watch(bridge, remote: Remote, log=print):
    """The watcher process. It ends when its code changes, and is started again on the new code."""
    if moved_to_server(bridge.cfg.state_path):
        log("the cloud server runs Vantage — this machine stays idle")
        while moved_to_server(bridge.cfg.state_path):
            _time.sleep(300)
        return
    Watcher(bridge, remote, log).run()
