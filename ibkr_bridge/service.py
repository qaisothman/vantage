"""
The bridge workflow, independent of how it's driven (CLI today, app later).

  propose  -> risk-checked, stored. Nothing is sent.
  approve  -> re-checked against FRESH account data, shown to you, sent only
              after explicit confirmation, and only to a paper account.
  refresh  -> pulls order status back and closes the loop (filled/cancelled).
"""
from __future__ import annotations

import json
from pathlib import Path
from datetime import datetime, timedelta, timezone
from typing import Callable

from . import risk
from .broker import describe
from .models import put_obligations
from .orderversion import must_match, order_version
from .store import ET, Store, now_utc

DONE_BAD = {"Cancelled", "ApiCancelled", "Inactive"}


def _age_min(ts, now: datetime) -> float:
    """Minutes since a stored timestamp (ISO, with or without tz / 'T'); 0 if unreadable."""
    try:
        d = datetime.fromisoformat(str(ts).replace(" ", "T").replace("Z", "+00:00"))
        if d.tzinfo is None:
            d = d.replace(tzinfo=timezone.utc)
        return (now - d).total_seconds() / 60
    except Exception:  # noqa: BLE001
        return 0.0


CANCEL_SETTLE_MIN = 15          # the journal records IBKR executions every ~5 min
CANCEL_HELD_SETTLE_MIN = 24 * 60    # the symbol is held from other orders: a day of journal runs is the proof


def _journal_bought(state, ref) -> tuple[float, float | None]:
    """Shares / contracts BOUGHT under this order ref according to the recorded IBKR executions (journal fills)
    -> (qty, average price)."""
    import json as _json
    try:
        j = _json.loads((Path(state) / "journal" / "fills.json").read_text())
    except (OSError, ValueError):
        return 0.0, None
    rows = j.values() if isinstance(j, dict) else (j or [])
    q = cost = 0.0
    for f in rows:
        if (str(f.get("ref") or "") == str(ref) and str(f.get("side") or "").upper().startswith("B")
                and str(f.get("sec") or "").upper() != "BAG"):          # a combo fill = BAG row + its long leg
            try:
                n, px = float(f.get("qty") or 0), float(f.get("px") or 0)
            except (TypeError, ValueError):
                continue
            q += n
            cost += n * px
    return q, (cost / q if q else None)


def _has_position(b, intent: dict) -> bool:
    """Does the account hold what this opening order would have bought/sold?"""
    sym, t = str(intent.get("symbol", "")).upper(), intent.get("type")
    if intent.get("ibkr_account") and getattr(b, "account", intent["ibkr_account"]) != intent["ibkr_account"]:
        return True       # another real account: can't tell from this connection, a human should look
    try:
        st = b.account_state()
    except Exception:  # noqa: BLE001 — can't tell: assume it might have filled
        return True
    if t in ("stock_buy", "stock_stop"):
        return st.stock_qty(sym) > 0
    if t in ("csp_open", "put_spread_open", "cc_open"):
        strike = float(intent.get("short_strike") or intent.get("strike") or 0)
        right = "C" if t == "cc_open" else "P"
        return st.option_qty(sym, str(intent.get("expiry")), strike, right) < 0
    return True   # closes/sells: never auto-resolve, a human should look


EMERGENCY_STOPS = ("stop_gap", "ext_emergency")   # a stop that fired and can't fill (stopchase / extstop)
EMERGENCY_STALE_S = 120


def judged(intent: dict, what: str, check) -> str | None:
    """One check. When the check itself fails, a new trade is refused; a sale, a close or a stop goes on."""
    from .control import OPENING
    from .overlimit import unknown
    try:
        return check()
    except Exception as e:  # noqa: BLE001
        return unknown(what, e) if intent.get("type") in OPENING else None


class Bridge:
    def __init__(self, cfg, store: Store, broker_factory: Callable[[bool], object],
                 live_factory: Callable[[bool], object] | None = None):
        """live_factory connects to the REAL account; None unless live trading is enabled in ibkr.json."""
        self.cfg, self.store, self.broker_factory, self.live_factory = cfg, store, broker_factory, live_factory

    @staticmethod
    def is_live(intent: dict) -> bool:
        return intent.get("account") == "live"

    def _with_broker(self, readonly: bool, fn, live: bool = False, account: str | None = None):
        """account: which real account (accounts.py); None = the active one."""
        if live:
            if self.live_factory is None:
                raise ValueError("live trading is off (live.enabled in ibkr.json)")
            b = (self.live_factory(readonly, account) if account and account != str(self.cfg.live.account)
                 else self.live_factory(readonly))
        else:
            b = self.broker_factory(readonly)
        try:
            return fn(b)
        except Exception as e:  # noqa: BLE001
            if "NO STOP at IBKR" in str(e):
                self._no_stop_alarm(str(e), live)
            raise
        finally:
            b.close()

    def _no_stop_alarm(self, err: str, live: bool):
        """An order swap took a stop down, IBKR refused the new order AND the old stop couldn't be put back
        (broker._restore). Ring at once — the executor's fixer would only find it on its next passes."""
        notify = getattr(self, "notify", None)
        if not notify or not live:
            return
        try:
            notify("A holding has NO STOP at IBKR", err[-600:], "")
        except Exception:  # noqa: BLE001
            pass

    @staticmethod
    def _session_day(t: datetime):
        """The trading session a moment belongs to: 20:00 ET and later counts as the next day (the overnight
        session), so a Sunday-night buy is in the new week."""
        from datetime import timedelta as _td
        return (t.astimezone(ET) + _td(hours=4)).date()

    def _live_new_week(self, now: datetime) -> int:
        return len(self._live_new_week_syms(now))

    def _live_new_week_syms(self, now: datetime) -> set:
        """NEW real-money positions the SYSTEM opened this New York week (Mon-Fri) = distinct symbols. Counted: every
        system opening (the swing desk, Claude's own buys, buy-backs). Not counted: the owner's own asks, hedges,
        exits."""
        from datetime import timedelta as _td
        from .owner import owner_ask
        d = self._session_day(now)
        start = d - _td(days=d.weekday())
        before: dict = {}
        try:                                   # shares held before the week started (real fills)
            from .handsoff import _fills
            for f in _fills(self.cfg.state_path):
                if f.get("book") != "real" or str(f.get("sec") or "").upper() != "STK":
                    continue
                if self._session_day(datetime.fromisoformat(str(f["t"]).replace("Z", "+00:00"))) >= start:
                    continue
                s_ = str(f.get("sym") or "").upper()
                q_ = float(f.get("qty") or 0)
                before[s_] = before.get(s_, 0.0) + (q_ if str(f.get("side") or "").upper().startswith("B") else -q_)
        except Exception:  # noqa: BLE001
            before = {}
        out = set()
        for p in self.store.list(statuses=("approved", "submitted", "filled"), limit=800):
            it = p["intent"]
            m = it.get("meta") or {}
            if not self.is_live(it) or not p.get("submitted_at"):
                continue
            if it.get("type") not in ("stock_buy", "option_buy", "debit_spread_open", "csp_open", "put_spread_open"):
                continue
            if owner_ask(m) or m.get("hedge") or m.get("strategy") == "hedge":
                continue
            s_ = str(it.get("symbol", "")).upper()
            if it.get("type") == "stock_buy" and before.get(s_, 0.0) >= 1:
                continue                           # an add to shares held before Monday is not a NEW position
            if start <= self._session_day(datetime.fromisoformat(p["submitted_at"])) <= d:
                out.add(s_)
        return out

    # ------------------------------------------------------------- real accounts
    def live_accounts(self) -> dict[str, str]:
        from .accounts import known
        return known(self.cfg.live)

    def live_net_liq(self, account: str) -> float | None:
        try:
            return self._with_broker(True, lambda b: b.account_state().net_liq, live=True, account=account)
        except Exception:  # noqa: BLE001 — unreachable / not logged in: treat as unfunded
            return None

    def _holder(self, intent: dict) -> str | None:
        from .accounts import holds
        for acct in self.live_accounts():
            try:
                st = self._with_broker(True, lambda b: b.account_state(), live=True, account=acct)
            except Exception:  # noqa: BLE001
                continue
            if holds(st, intent):
                return acct
        return None

    def route(self, intent: dict) -> dict:
        """Pin a live intent to one real account (accounts.route); paper intents unchanged."""
        if not self.is_live(intent) or self.live_factory is None:
            return intent
        from .accounts import route, load_caps
        from .accounts import LABEL, known, mask
        load_caps(self.cfg.state_path)               # permissions learned from IBKR (accounts.probe)
        acct, note = route(self.cfg.live, intent, self.live_net_liq, self._holder)
        out = {**intent, "ibkr_account": acct,
               "ibkr_label": f"{LABEL[known(self.cfg.live).get(acct, 'active')]} {mask(acct)}"}
        if note:
            out["meta"] = {**(intent.get("meta") or {}), "route_note": note}
        return out

    def _check(self, intent: dict, st, now: datetime) -> list[str]:
        from . import control
        v = self._check_rules(intent, st, now)
        if intent.get("type") in ("stock_sell", "stock_cover", "stock_stop", "option_close", "put_spread_close",
                                  "debit_spread_close"):
            # getting OUT is never blocked by order counts or symbol lists — only by "do you hold it"
            v = [x for x in v if not x.startswith(("daily order limit", f"{intent.get('symbol')} is not in allowed"))]
        from . import accounts, corrisk, mind, regime, report, sysctl
        state = self.cfg.state_path
        live = self.is_live(intent)
        run = lambda what, check: judged(intent, what, check)
        why = (run("whether new trades are paused", lambda: control.violation(state, intent))
               # Claude's / the owner's switches (sysctl.py): a part of the machine turned OFF
               or run("what is switched off", lambda: sysctl.violation(state, intent)))
        held = run("the market status", lambda: regime.violation(state, intent))
        cut = run("the report card", lambda: report.cut_reason(state, intent))
        lower = None
        if self.is_live(intent) and intent.get("type") == "stock_stop" \
                and not (intent.get("meta") or {}).get("owner_word"):      # a level the owner asked for: their tap sends it
            sym = str(intent.get("symbol", "")).upper()
            for p in self.store.list(statuses=("submitted",), limit=300):   # stops working at IBKR
                it = p["intent"]
                if it.get("account") == "live" and it.get("type") == "stock_stop" and \
                        str(it.get("symbol", "")).upper() == sym and it != intent and \
                        float(it.get("stop") or 0) > float(intent.get("stop") or 0) + 0.005:
                    lower = (f"would LOWER {sym}'s working stop {float(it['stop']):.2f} to "
                             f"{float(intent['stop']):.2f} — stops only move up")
                    break
        roomy = None
        if self.is_live(intent) and intent.get("type") == "stock_stop" and not lower:
            m_ = intent.get("meta") or {}
            if not m_.get("owner_word"):
                roomy = self._room_violation(intent, now)
        hands = None
        if self.is_live(intent):
            try:                          # hands-off holdings (handsoff.py) — no rule/Claude exits or stop moves
                from .handsoff import violation as _hands
                hands = _hands(self.cfg.state_path, intent, self.store)
            except Exception:  # noqa: BLE001
                hands = None
        overlap = None
        if self.is_live(intent) and intent.get("type") in ("stock_sell", "option_close", "stock_cover",
                                                            "put_spread_close", "debit_spread_close"):
            if not ((intent.get("meta") or {}).get("rule") in EMERGENCY_STOPS and (
                    intent.get("cancel_stops") or intent.get("cancel_stops_of"))):
                overlap = self._exit_overlap(intent, st, now)      # (a fired stop's sale is capped at IBKR's own numbers)
        bet = None
        if self.is_live(intent) and intent.get("type") in ("stock_buy", "option_buy", "csp_open", "put_spread_open"):
            bet = run("the one-bet rule", lambda: corrisk.violation(intent, state, self.store, now, account=st))
        story = None
        if live:
            # the position's thesis (mind.py) — do-not-add, hold through, re-opening a name closed as invalidated (soft)
            story = run("the thesis", lambda: mind.conflict(state, intent, now))
        capped = None
        if self.is_live(intent):                        # HARD — the owner's tap doesn't waive it
            try:
                from .optcap import violation as _optcap_v
                capped = _optcap_v(self.cfg.state_path, self.store, intent, now)
            except Exception as e:  # noqa: BLE001 — unknown is not "fine"
                capped = f"option bet: the option-bet cap couldn't be read ({e})" if intent.get("type") in (
                    "option_buy", "debit_spread_open") else None
        return (([why] if why else []) + ([held] if held else []) + ([cut] if cut else []) + ([bet] if bet else [])
                + ([capped] if capped else [])
                + ([lower] if lower else []) + ([roomy] if roomy else []) + ([hands] if hands else [])
                + ([overlap] if overlap else []) + ([story] if story else []) + v)

    def _room_violation(self, intent: dict, now: datetime) -> str | None:
        """A stop proposal that RAISES the stop already protecting the shares at IBKR must leave the position room
        (room.py). A first stop for unprotected shares is never limited. The owner's tap waives it ('room:' is
        soft)."""
        try:
            from pathlib import Path
            from .stopmove import stop_orders
            from .room import check_raise
            sym = str(intent.get("symbol", "")).upper()
            snap = json.loads((Path(self.cfg.state_path) / "ibkr_live_snapshot.json").read_text())
            held = {str(p.get("symbol", "")).upper() for p in snap.get("all_positions") or []
                    if str(p.get("sec_type") or "STK") == "STK" and float(p.get("qty") or 0) > 0}
            stops = stop_orders(snap.get("open_orders") or [], sym, held)
            if not stops:
                return None
            cur = max(float(o["stop"]) for o in stops)
            new = float(intent.get("stop") or 0)
            if new <= cur + 0.005:
                return None
            ok, note = check_raise(self.cfg.state_path, sym, new, cur, now=now)
            if ok is not None and ok >= new - 0.005:
                return None
            why = note.split(" — ", 1)[-1] if note.startswith("capped") else note
            return (f"{why} — the most an automatic raise may set now is {ok:.2f}" if ok is not None else why)
        except Exception:  # noqa: BLE001 — never block protection on a read problem
            return None

    def _stream_last(self, sym: str, max_age_s: int = 60) -> float | None:
        """The last price from the IBKR stream, only when the stream file is fresh. (Not the account state's
        market_price: with no portfolio row from IBKR that field holds the AVERAGE COST.)"""
        try:
            import json as _json
            import time as _t
            from pathlib import Path as _P
            q = _json.loads((_P(self.cfg.state_path) / "stream" / "quotes.json").read_text())
            if _t.time() - float(q.get("ts") or 0) > max_age_s:
                return None
            row = (q.get("quotes") or {}).get(sym) or {}
            return float(row["last"]) if row.get("src") == "ibkr" and row.get("last") else None
        except Exception:  # noqa: BLE001
            return None

    def _stop_vs_broker(self, b, intent: dict, st) -> list[str]:
        """"Stops only move up", checked against the broker. The STORE's stock_stop rows are not enough: they miss a stop
        attached to a buy, or one the store has lost track of, and a lower stop could then be placed (placing cancels
        the old one). At approval, on the same connection that will place it: compare with the stops really resting for
        the held shares, and with the price."""
        m = intent.get("meta") or {}
        if m.get("owner_word"):
            return []
        sym = str(intent.get("symbol", "")).upper()
        new = float(intent.get("stop") or 0)
        try:
            oo = b.open_orders()
        except Exception as e:  # noqa: BLE001
            return [f"couldn't read {sym}'s resting stops at IBKR ({str(e)[:60]}) — a stop is never replaced blind"]
        from .stopmove import stop_orders
        out = []
        top = max((float(o["stop"]) for o in stop_orders(oo, sym, {sym})), default=None)
        if top is not None and top > new + 0.005:
            out.append(f"would LOWER {sym}'s working stop {top:.2f} to {new:.2f} — stops only move up")
        if m.get("rule") in ("executor_restore", "own_disaster"):
            busy = sum(float(o.get("qty") or 0) for o in oo if o.get("action") == "SELL" and o.get("sec_type", "STK") == "STK"
                       and str(o.get("symbol", "")).upper() == sym and not str(o.get("type", "")).startswith(("STP", "TRAIL")))
            if busy:
                out.append(f"{busy:g} {sym} are being sold right now — a stop on top could sell them twice")
        px = self._stream_last(sym)
        if px and new >= px:
            out.append(f"stop {new:.2f} is at or above {sym}'s price {px:.2f} — it would sell at once")
        return out

    def _exit_overlap(self, intent: dict, st, now: datetime | None = None) -> str | None:
        """One owner per position: ~10 rules can sell the same position (crash, gapguard, the
        desk, guard, Claude…). Each sell alone is <= held, but two working at once would sell more than
        held = a SHORT. Count the other real sells for the same stock / contract already approved or working at IBKR."""
        t = intent.get("type")
        sym = str(intent.get("symbol", "")).upper()
        combo = t in ("put_spread_close", "debit_spread_close")

        def key(it):
            if combo:                         # two combo closes of one spread would open the reverse spread
                return (str(it.get("symbol", "")).upper(), str(it.get("expiry") or ""), float(it.get("short_strike") or 0),
                        float(it.get("long_strike") or 0), str(it.get("right") or "P").upper()[:1])
            return (str(it.get("symbol", "")).upper(), str(it.get("expiry") or ""), float(it.get("strike") or 0),
                    str(it.get("right") or "").upper()[:1])
        mine = key(intent)
        others = 0
        for p in self.store.list(statuses=("approved", "submitted"), limit=400):
            it = p["intent"]
            if it is intent or it.get("account") != "live" or it.get("type") != t or key(it) != mine:
                continue
            if it.get("ibkr_account") and intent.get("ibkr_account") and it["ibkr_account"] != intent["ibkr_account"]:
                continue
            if t == "stock_sell" and _age_min(p.get("submitted_at") or p.get("created_at"), now or now_utc()) > 20 * 60:
                continue                          # every stock sale is a DAY order: this one is over, never settled
            others += int(it.get("qty") or 0)     # (an identical intent is ANOTHER order: two "Sell now" taps)
        if not others:
            return None
        if t == "stock_sell":
            held = st.stock_qty(sym)
        elif t == "stock_cover":              # two covers working at once would leave the account LONG
            held = max(-st.stock_qty(sym), 0.0)
        elif combo:                           # a spread is held as many times as its smaller leg
            r_ = "P" if t == "put_spread_close" else str(intent.get("right") or "").upper()[:1]
            exp_ = str(intent["expiry"])
            held = min(abs(st.option_qty(sym, exp_, float(intent["short_strike"]), r_)),
                       abs(st.option_qty(sym, exp_, float(intent["long_strike"]), r_)))
        else:
            held = abs(st.option_qty(sym, str(intent["expiry"]), float(intent["strike"]),
                                     str(intent["right"]).upper()[:1]))
        if int(intent.get("qty") or 0) + others > held and t == "stock_cover":
            return (f"another cover for {sym} is already working at IBKR ({others} of the {held:g} short) — both "
                    f"together would buy more than is short (the account would end up long); this one waits")
        if int(intent.get("qty") or 0) + others > held:
            return (f"another exit for {sym} is already working at IBKR ({others} of {held:g} held) — both together "
                    f"would sell more than held (a short); this one waits until that one fills or is cancelled")
        return None

    def _check_rules(self, intent: dict, st, now: datetime) -> list[str]:
        from . import brake
        from .scorecard import strategy_of
        if self.is_live(intent):
            from .sysctl import live_cfg as _sys_live
            week = self._live_new_week_syms(now)
            return risk.check_live(intent, st, _sys_live(self.cfg.state_path, self.cfg.live), strategy_of(intent),
                                   len(week), now.astimezone(ET).date(), week_syms=week,
                                   pending=self._pending(live=True, account=st.account_id),
                                   brake_on=brake.on(self.cfg.state_path))
        return risk.check(intent, st, self.cfg.risk, self.store.orders_today(now), now.astimezone(ET).date(),
                          pending=self._pending())

    # ------------------------------------------------------------- sync
    def sync(self, now: datetime | None = None) -> dict:
        now = now or now_utc()
        self.store.expire_stale(now)
        st, orders = self._with_broker(True, lambda b: (b.account_state(), b.open_orders()))
        csp, spreads = put_obligations(st)
        snap = {
            "generated_at": now.isoformat(),
            "account": st.to_dict(),
            "obligations": {"cash_secured_puts": csp, "put_spread_max_loss": spreads,
                            "free_cash": st.cash - csp - spreads},
            "open_proposals": self.store.list(statuses=("proposed", "approved", "submitted")),
            "open_orders": orders,
            "swing_positions": self.swing_positions(),
        }
        path = self.cfg.state_path / "ibkr_snapshot.json"
        path.write_text(json.dumps(snap, indent=2, default=str))
        snap["path"] = str(path)
        return snap

    # ---------------------------------------------------------- propose
    def propose(self, intent: dict, now: datetime | None = None) -> dict:
        from .optprotect import attach
        from . import regime
        now = now or now_utc()
        intent = attach({**intent, "symbol": str(intent.get("symbol", "")).upper()})
        if intent.get("type") == "stock_buy" and "stop" not in (intent.get("meta") or {}) and intent.get("stop"):
            from .stops import from_intent as _stop_meta          # every stock buy shows its stop basis (Orders)
            sm = _stop_meta(intent)
            if sm:
                intent = {**intent, "meta": {**(intent.get("meta") or {}), "stop": sm}}
        if "sector" not in (intent.get("meta") or {}) and intent.get("symbol"):
            from .sectors import sector_of
            intent = {**intent, "meta": {**(intent.get("meta") or {}), "sector": sector_of(intent["symbol"], self.cfg.state_path)}}
        light = regime.current(self.cfg.state_path)
        if light and "regime" not in (intent.get("meta") or {}):     # graded later: does the light help?
            intent = {**intent, "meta": {**(intent.get("meta") or {}), "regime": light}}
        live = self.is_live(intent)
        # yourcall.py: a buy only the owner's tap can send keeps its size — the size rules below become
        # warnings written on it, and the owner decides
        from . import yourcall
        if live and yourcall.is_buy(intent) and not yourcall.automatic(intent, self.cfg.state_path):
            intent = yourcall.tap_only(intent)          # every new buy is the owner's call (yourcall.py)
        mine = live and yourcall.owner_only(intent)
        notes: list[str] = []

        def sized(label, before, after):
            if not mine:
                return after
            n_ = yourcall.size_note(label, before, after)
            if n_:
                notes.append(n_)
            return before

        too_much = None
        if live:                                        # too much of one bet? shrink to fit or refuse (corrisk.py)
            try:
                from . import corrisk
                snap_ = json.loads((self.cfg.state_path / "ibkr_live_snapshot.json").read_text())
                i2, too_much = corrisk.adjust(intent, self.cfg.state_path, snap_, self.store, now)
                intent = sized("the one-bet rule (names that move together)", intent, i2)
            except Exception:  # noqa: BLE001
                pass
        if live:                                        # all trades together if every stop hits (heat.py) —
            try:                                        # information on the order card only (no budget)
                from . import heat
                intent = heat.annotate(intent, self.cfg.state_path, self.store, now)
            except Exception:  # noqa: BLE001
                pass
        if live:                                        # the most one option bet and one week of them may
            try:                                        # lose — shrink to fit (optcap.py)
                from .optcap import adjust as _optcap
                i2, _ = _optcap(self.cfg.state_path, self.store, intent, now)
                intent = sized("the option-bet cap", intent, i2)
            except Exception:  # noqa: BLE001 — _check still refuses an oversized bet
                pass
        if live:                                        # type + score + why for the order card (scoring.py)
            try:
                from .scoring import attach as _score
                intent = _score(intent, self.cfg.state_path)
            except Exception:  # noqa: BLE001
                pass
        if live and self.live_factory is None:
            return self.store.add(intent, ["live trading is off (live.enabled in ibkr.json)"], now)
        if live:
            try:
                intent = self.route(intent)
            except ValueError as e:
                return self.store.add(intent, [str(e)], now)
        acct = intent.get("ibkr_account")
        st = self._with_broker(True, lambda b: b.account_state(), live=live, account=acct)
        v = self._check(intent, st, now)
        if live and intent.get("type") == "stock_buy":
            try:                          # fees and spread eat too much of the risk -> skipped (costgate.py)
                from .costgate import check as _cost
                intent, dear = _cost(self.cfg.state_path, intent, now)
                if dear:
                    v = v + [dear]
            except Exception as e:  # noqa: BLE001
                from .overlimit import unknown
                v = v + [unknown("what the trade costs", e)]
        if too_much and not any(x.startswith("too much of one bet") for x in v):
            v = [too_much] + v
        if mine:                                        # only the owner's tap sends it: the rules are warnings on it
            try:
                from . import overlimit as _ol
                caps_ = _ol.hard_caps(intent, st)    # the hard ceilings, said on the order too
            except Exception as e:  # noqa: BLE001
                caps_ = [_ol.unknown("the hard size ceilings", e)]
            hard_, warn_ = yourcall.split_for(v + [c_ for c_ in caps_ if c_ not in v], intent)
            warn_ = warn_ + [n_ for n_ in notes if n_ not in warn_]
            if warn_:
                intent = yourcall.mark(intent, warn_)
            v = hard_
        elif live:                                      # good idea, only over a SOFT limit -> waits for the owner's tap
            try:
                from . import overlimit
                intent, v = overlimit.apply(intent, v, st, self.store, now)
            except Exception:  # noqa: BLE001 — never break a proposal
                pass
        parked = False
        if live and not v and intent.get("type") == "stock_sell":
            try:                                        # the long-term funds: a sale by a rule or by Claude
                from .owners import guard as _owner     # waits for the owner's tap
                g = _owner(self.cfg.state_path, self.store, intent)
                if g is not None:
                    intent, parked = g, True
            except Exception:  # noqa: BLE001
                pass
        if live and not v and intent.get("type") == "stock_sell" and not parked:
            try:                                        # the room rule first (no side effects) …
                from .executor import room_violation
                v = room_violation(self, intent, now) or v
            except Exception:  # noqa: BLE001
                pass
        if live and not v and intent.get("type") == "stock_sell" and not parked:
            try:                                        # … then one exit per holding (withdraws lower waiting sells
                from .executor import arbitrate         # only for a sale that really goes in)
                v = arbitrate(self, intent, now) or v
            except Exception:  # noqa: BLE001 — never block an exit by crashing
                pass
        if live and not v:
            try:                                        # fail early if IBKR can't identify the listing
                self._with_broker(True, lambda b: b.core_contract(intent), live=True, account=acct)
            except Exception as e:  # noqa: BLE001
                v = [str(e)]
        if live and not v:
            try:                                        # a strategy's idea: Claude's desk decides with the whole book
                from . import desk
                from .sysctl import module_on as _desk_on
                if desk.gate(intent) and _desk_on(self.cfg.state_path, "desk"):
                    intent = desk.mark(intent, now)
            except Exception:  # noqa: BLE001 — never break a proposal
                pass
        p = self.store.add(intent, v, now)
        if live:
            try:                                        # a planned thesis is born with the order (mind.py)
                from .mind import on_propose
                on_propose(self.cfg.state_path, p, now)
            except Exception:  # noqa: BLE001 — never break a proposal
                pass
        return p

    def protect_pending(self) -> bool:
        """A protected option buy is working, or filled without its exits yet -> refresh often."""
        from .optprotect import protected
        if any(protected(p["intent"]) for p in self.store.list(statuses=("submitted",))):
            return True
        return any(protected(p["intent"]) and not self.store.events_for(p["id"], "protected")
                   and not self.store.events_for(p["id"], "exits_done")
                   for p in self.store.list(statuses=("filled",), limit=300))

    # ------------------------------------------------------------ option exit protection
    def protect_held(self, live: bool = False, dry: bool = False, now: datetime | None = None) -> list[str]:
        """Put resting exits (optprotect) on bought options the bridge already holds without them."""
        from .optprotect import attach
        from .scorecard import _fill
        now = now or now_utc()
        cands = [p for p in self.store.list(statuses=("filled",), limit=10_000)
                 if p["intent"].get("type") == "option_buy" and self.is_live(p["intent"]) == live
                 and not p["intent"].get("protect") and not (p["intent"].get("meta") or {}).get("hedge")]
        key = lambda it: (it["symbol"].upper(), str(it["expiry"]), float(it["strike"]), str(it["right"]).upper()[:1])
        by: dict = {}
        for p in cands:
            by.setdefault(key(p["intent"]), []).append(p)
        states = {}
        out = []
        for k, ps in by.items():
            acct = ps[0]["intent"].get("ibkr_account") if live else None
            if acct not in states:
                states[acct] = self._with_broker(True, lambda b: b.account_state(), live=live, account=acct)
            st = states[acct]
            held = int(st.option_qty(*k))
            label = f"{k[0]} {k[1]} {k[2]:g}{k[3]}"
            if held <= 0:
                continue
            if len(ps) > 1:
                out.append(f"{label}: {len(ps)} separate buys on one contract — skipped, protect it by hand")
                continue
            p = ps[0]
            it = attach(p["intent"])
            px, _, _ = _fill(self.store, p)
            n = min(held, int(it["qty"]))
            if dry:
                out.append(f"{label}: would protect {n}x from {px:.2f}")
                continue
            try:
                self._with_broker(False, lambda b: b.protect_option(it, p["id"], n, px), live=live,
                                  account=it.get("ibkr_account"))
                self.store.set_intent(p["id"], it, now)
                self.store.log(p["id"], "protected", {"qty": n, "entry": px}, now)
                self.store.db.commit()
                out.append(f"{label}: {n}x protected (cost {px:.2f})")
            except Exception as e:  # noqa: BLE001
                out.append(f"{label}: failed — {e}")
        return out

    # ------------------------------------------------------------ exits
    def swing_positions(self, live: bool = False) -> dict[str, int]:
        """Shares the system bought and still holds, by symbol (paper or real)."""
        held: dict[str, int] = {}
        for p in self.store.list(statuses=("filled",), limit=10_000):
            it = p["intent"]
            if self.is_live(it) != live or it.get("type") not in ("stock_buy", "stock_sell"):
                continue
            if it["type"] == "stock_buy" and self.store.events_for(p["id"], "stop_filled"):
                continue                         # stopped out at IBKR — no longer held
            sym, q = str(it.get("symbol", "")).upper(), int(it.get("qty") or 0)
            held[sym] = held.get(sym, 0) + (q if it["type"] == "stock_buy" else -q)
        return {k: v for k, v in held.items() if v > 0}

    def exits(self, quote, now: datetime | None = None) -> dict:
        from .exits import plan_exits
        now = now or now_utc()
        self.store.expire_stale(now)
        st, orders = self._with_broker(True, lambda b: (b.account_state(), b.open_orders()))
        existing = [p["intent"] for p in self.store.list(statuses=("proposed", "approved", "submitted"))]
        intents, notes = plan_exits(st, orders, existing, quote, now.astimezone(ET).date(), self.cfg.exits)
        made = [self.propose({**i, "source": "exit_manager"}, now=now) for i in intents]
        if self.live_factory is not None and self.cfg.live.sleeve_enabled:
            try:
                made += self._live_exits(quote, now, notes)
            except Exception as e:  # noqa: BLE001 — paper exits still count; say why live didn't run
                notes.append(f"live sleeve exits skipped: {e}")
        day = now.astimezone(ET).date()
        md = [f"# Exits — {day}", ""]
        md += [f"- **CLOSE** [{p['id']}] {p['intent']['rationale']}"
               + (f" — REJECTED: {p['message']}" if p["status"] == "rejected" else "") for p in made]
        md += [f"- {n}" for n in notes] or ["- nothing open to manage"]
        path = self.cfg.state_path / f"exits-{day}.md"
        path.write_text("\n".join(md) + "\n")
        return {"proposals": made, "notes": notes, "path": str(path)}

    def _live_exits(self, quote, now: datetime, notes: list) -> list[dict]:
        """Exit rules for positions the live SLEEVE opened (never for anything else in the real accounts),
        account by account."""
        from .exits import plan_exits
        from .models import AccountState
        active = str(self.cfg.live.account)
        made = []
        for acct in self.live_accounts():
            try:
                st, orders = self._with_broker(True, lambda b: (b.account_state(), b.open_orders()),
                                               live=True, account=acct)
            except Exception as e:  # noqa: BLE001
                notes.append(f"LIVE {acct[-3:]}: not readable ({e})")
                continue
            mine_opts = set()
            owner_any: set = set()                  # contracts (sym, expiry, strike, right) the owner ever opened
            sys_net: dict = {}                    # contracts the SYSTEM opened, net of the system's closes
            from .handsoff import _owner_entry
            for p in self.store.list(statuses=("filled",), limit=10_000):
                it = p["intent"]
                if not (it.get("account") == "live" and it.get("purpose") == "sleeve"):
                    continue
                if (it.get("ibkr_account") or active) != acct:
                    continue
                sym = it.get("symbol", "").upper()
                try:
                    t_, q_, e_ = it.get("type"), int(it.get("qty") or 0), str(it.get("expiry"))
                    r_ = str(it.get("right") or "").upper()[:1]
                    if t_ in ("put_spread_open", "put_spread_close"):
                        lg_ = [(float(it["short_strike"]), "P"), (float(it["long_strike"]), "P")]
                    elif t_ in ("debit_spread_open", "debit_spread_close"):
                        lg_ = [(float(it["short_strike"]), r_), (float(it["long_strike"]), r_)]
                    elif t_ in ("csp_open", "cc_open", "option_buy", "option_close"):
                        lg_ = [(float(it["strike"]), "P" if t_ == "csp_open" else "C" if t_ == "cc_open" else r_)]
                    else:
                        lg_ = []
                    for k_, rr_ in lg_:
                        ck_ = (sym, e_, k_, rr_)
                        if t_.endswith("_close"):
                            sys_net[ck_] = sys_net.get(ck_, 0) - q_
                        elif _owner_entry(it):
                            owner_any.add(ck_)
                        else:
                            sys_net[ck_] = sys_net.get(ck_, 0) + q_
                except (KeyError, TypeError, ValueError):
                    pass
                if it.get("type") == "put_spread_open":
                    mine_opts |= {(sym, str(it["expiry"]), float(it["short_strike"])),
                                  (sym, str(it["expiry"]), float(it["long_strike"]))}
                elif it.get("type") in ("csp_open", "cc_open", "option_buy"):
                    mine_opts.add((sym, str(it["expiry"]), float(it["strike"])))
                elif it.get("type") == "debit_spread_open":
                    mine_opts |= {(sym, str(it["expiry"]), float(it["short_strike"])),
                                  (sym, str(it["expiry"]), float(it["long_strike"]))}
            try:                                 # a contract the owner also bought in the IBKR app (no order
                _fj = json.loads((Path(self.cfg.state_path) / "journal" / "fills.json").read_text())  # of ours) is never
                for f_ in (_fj.values() if isinstance(_fj, dict) else _fj or []):   # stamped — the system's exits that
                    if (str(f_.get("sec") or "").upper() == "OPT" and f_.get("book") == "real"  # filled at IBKR aren't
                            and not f_.get("ref") and str(f_.get("side") or "").upper() == "BOT"  # in the store
                            and float(f_.get("px") or 0) > 0 and str(f_.get("acct") or "") == acct
                            and f_.get("exp") and f_.get("k")):
                        owner_any.add((str(f_.get("sym") or "").upper(), str(f_["exp"])[:8], float(f_["k"]),
                                     str(f_.get("right") or "").upper()[:1]))
            except Exception:  # noqa: BLE001 — no fills file: the store's view alone
                pass
            positions = [q for q in st.positions
                         if q.sec_type == "STK"                  # covers a sold call
                         or (q.sec_type == "OPT" and (q.symbol, str(q.expiry), float(q.strike or 0)) in mine_opts)]
            if not any(q.sec_type == "OPT" for q in positions):
                continue
            sleeve_state = AccountState(st.account_id, st.net_liq, st.cash, st.available_funds, positions, st.ts)
            existing = [p["intent"] for p in self.store.list(statuses=("proposed", "approved", "submitted"))
                        if self.is_live(p["intent"])]
            try:                                 # a bought leg stays with the shares its spread's
                from .assignrisk import kept as _kept  # assigned sold leg left (assignrisk.py)
                kept4 = {k[1:] for k in _kept(self.cfg.state_path, self.store, active, now) if k[0] == acct}
            except Exception:  # noqa: BLE001
                kept4 = set()
            intents, live_notes = plan_exits(sleeve_state, orders, existing, quote,
                                             now.astimezone(ET).date(), self.cfg.exits, kept=kept4)
            notes += [f"LIVE {acct[-3:]}: {n}" for n in live_notes]
            for i in intents:
                if i.get("type") in ("option_close", "put_spread_close", "debit_spread_close"):
                    # "hands off my positions" judges ownership by symbol, so it can take a system spread for
                    # the owner's and refuse
                    # its exit. A close is the system's plan (only a per-symbol hands-off stops it) when every
                    # contract in it is one
                    # the owner never opened through the system and the account holds no more of it than the
                    # system's own opens left
                    # — else hands-off decides.
                    sym_, exp_ = str(i.get("symbol", "")).upper(), str(i.get("expiry"))
                    try:
                        if i["type"] == "option_close":
                            legs_ = [(sym_, exp_, float(i["strike"]), str(i.get("right") or "").upper()[:1])]
                        else:
                            rr_ = "P" if i["type"] == "put_spread_close" else str(i.get("right") or "").upper()[:1]
                            legs_ = [(sym_, exp_, float(i["short_strike"]), rr_), (sym_, exp_, float(i["long_strike"]), rr_)]
                    except (KeyError, TypeError, ValueError):
                        legs_ = []
                    if legs_ and all(l_ not in owner_any and sys_net.get(l_, 0) > 0
                                     and abs(st.option_qty(*l_)) <= sys_net[l_] for l_ in legs_):
                        i = {**i, "meta": {**(i.get("meta") or {}), "system_plan": True}}
                made.append(self.propose({**i, "account": "live", "purpose": "sleeve", "ibkr_account": acct,
                                          "source": "exit_manager:live"}, now=now))
        return made

    # ------------------------------------------------- real-money autopilot pushes
    def _auto_by(self, pid: str) -> str | None:
        """'standing approval (<rule>)' when a REAL order was approved without the owner's tap."""
        for e in self.store.events_for(pid, "approved"):
            d = str(e.get("detail") or "")
            if "standing approval" in d:
                return d.replace("confirmed by ", "")
        return None

    def _permission_alarm(self, p: dict, err: str):
        """IBKR refused a REAL order for missing trading permissions (error 460 / 201 'permission'): ring once per
        symbol per day, so the refusal is not silent."""
        notify = getattr(self, "notify", None)
        low = err.lower()
        if not notify or not self.is_live(p["intent"]) or not ("460" in low or "permission" in low):
            return
        it = p["intent"]
        sym = str(it.get("symbol", "")).upper()
        key = f"{datetime.now(ET).date()}:{sym}"
        f = self.cfg.state_path / "permission_alarms.json"
        try:
            seen = json.loads(f.read_text()) if f.exists() else []
        except Exception:  # noqa: BLE001
            seen = []
        if key in seen:
            return
        f.write_text(json.dumps((seen + [key])[-50:]))
        try:
            notify(f"IBKR won't let the account trade {sym}",
                   f"{sym} ({it.get('exchange') or 'SMART'}) was refused: no trading permission on "
                   f"{it.get('ibkr_label') or it.get('ibkr_account') or 'the account'}. Add it in IBKR Client Portal → "
                   f"Settings → Trading Permissions, or tell me to use a US-listed fund instead.\n{err[:200]}", sym)
        except Exception:  # noqa: BLE001
            pass

    def _notify_auto(self, p: dict, what: str, price=None):
        """Push one line to the owner whenever the real-money autopilot places an order or one of its orders fills.
        Never raises."""
        notify = getattr(self, "notify", None)
        if not notify or not self.is_live(p["intent"]):
            return
        by = self._auto_by(p["id"])
        if not by:
            return
        try:
            from .broker import describe
            it = p["intent"]
            line = next((l.strip() for l in describe(it) if not l.startswith("LIVE ACCOUNT") and not l.startswith("  (")),
                        f"{it.get('type')} {it.get('symbol')}")
            sym = str(it.get("symbol", "")).upper()
            if what == "filled":
                px = f" @ {float(price):.2f}" if price else ""
                title = f"Autopilot filled: {sym}{px}"
            else:
                title = f"Autopilot placed: {sym}"
            why = (it.get("rationale") or "").strip()
            body = f"{line}\nApproved by: {by}" + (f"\n{why[:400]}" if why and what != "filled" else "")
            notify(title, body, sym)
        except Exception:  # noqa: BLE001
            pass

    # ------------------------------------------------- paper autopilot / live twins
    def autopilot(self, now: datetime | None = None, only: str | None = None) -> list[dict]:
        """Paper is the test bench: place every paper proposal automatically (same risk re-check).
        Never touches live proposals — those always wait for the owner's tap."""
        if not self.cfg.paper_autopilot and self.live_factory is None:
            return []
        now = now or now_utc()
        out = []
        for p in self.store.list(statuses=("proposed",)) if only is None else [
                x for x in [self.store.get(only)] if x and x["status"] == "proposed"]:   # one emergency, nothing else
            if datetime.fromisoformat(p["expires_at"]) <= now:
                continue
            if self.store.events_for(p["id"], "sending"):
                continue                                 # its sending was interrupted: only a new tap sends it
            if only is None and (p["intent"].get("meta") or {}).get("rule") in EMERGENCY_STOPS and \
                    (now - datetime.fromisoformat(p["created_at"])).total_seconds() > EMERGENCY_STALE_S:
                continue                                 # priced for a past moment: only the owner's tap sends it
            if (p["intent"].get("meta") or {}).get("needs_tap"):
                continue                                 # marked for the owner's tap: on paper too
            if (p["intent"].get("meta") or {}).get("tap_only"):
                from .yourcall import ladder_decided
                if not ladder_decided(self.store, p):
                    continue                             # every new buy is the owner's call
            if self.is_live(p["intent"]):
                from . import control
                from .standing import is_buyback
                if is_buyback(p["intent"]):
                    continue                             # real buy-backs always wait for the owner's tap
                kill = control.is_kill(self.cfg.state_path, p["intent"]) and p["intent"].get("type") in (
                    "stock_sell", "option_close", "put_spread_close")
                # tapping "close everything" approved those closes
                rule = None
                if not kill:
                    from . import standing
                    rule, why_not = standing.check(self.cfg, self.store, p, now)
                    if not rule or why_not:
                        continue                         # waits for the owner's tap
                checked = ""
                if not kill:
                    # Every automatic decision goes through Claude, not rules alone.
                    # New-money buys already passed Claude's full review (standing.sure_gate); everything else —
                    # stops, exits, the other bids of an order, emergencies — is judged here. Claude's "no" = it
                    # waits for the owner's tap.
                    from .standing import OPENINGS
                    reviewed = bool(rule) and p["intent"].get("type") in OPENINGS and rule not in (
                        "ladders", "exits")         # exits-rule hedges get Claude's check below
                    if (p["intent"].get("meta") or {}).get("claude_decided"):
                        m_ = p["intent"].get("meta") or {}          # name the real source of the decision
                        src = ("crash protocol" if m_.get("rule") == "crash" else "its own alert" if m_.get("alert") else
                               "decision round" if m_.get("round") else "Claude's dispatcher")
                        reviewed, checked = True, f" · decided by Claude ({src})"
                    if not reviewed:
                        from . import autojudge
                        ok, why, by_, fresh = autojudge.judge(self.cfg, self.store, p, now)
                        if not ok:
                            if fresh:
                                self.store.log(p["id"], "claude_no", why, now)
                                self.store.db.commit()
                                if getattr(self, "notify", None):
                                    try:
                                        sym_ = p['intent'].get('symbol')
                                        self.notify((f"Waiting for your tap: {sym_} (Claude is unreachable)"
                                                     if by_ == "none" else f"Claude stopped an automatic order: {sym_}"),
                                                    next((ln.strip() for ln in describe(p["intent"])
                                                         if not ln.startswith("LIVE ACCOUNT")), "") + "\nWhy: " + why +
                                                    "\nIt waits for your tap in Orders.", p["intent"].get("symbol"))
                                    except Exception:  # noqa: BLE001
                                        pass
                            continue
                        from .owner import clean as _clean      # Claude's words never read as the owner's name
                        checked = f" · checked by {by_}: {_clean(why)}"
                try:
                    r = self.approve(p["id"], lambda *_: True, now=now,
                                     by="Owner (kill switch)" if kill else f"standing approval ({rule})" + checked)
                    if rule and r.get("status") in ("submitted", "approved", "filled"):
                        from . import standing
                        standing.record(self.cfg, p, rule, now)
                    if not kill and r.get("status") in ("submitted", "approved", "filled"):
                        self._notify_auto(p, "placed")
                    out.append(r)
                except (ValueError, RuntimeError) as e:
                    out.append({**self.store.get(p["id"]), "message": str(e)})
                continue
            if not self.cfg.paper_autopilot:
                continue
            try:
                out.append(self.approve(p["id"], lambda *_: True, now=now, by="paper autopilot"))
            except (ValueError, RuntimeError) as e:     # one bad idea (unknown contract, IBKR reject) never
                out.append({**self.store.get(p["id"]), "message": str(e)})   # blocks the rest
        return out

    # ------------------------------------------------------------- live versions
    def _pending(self, live: bool = False, account: str | None = None) -> list[dict]:
        """Intents sent to IBKR and not yet confirmed filled/cancelled — their cash is spoken for.
        Paper and each real account are separate, so each only counts its own."""
        active = str(self.cfg.live.account)
        return [p["intent"] for p in self.store.list(statuses=("approved", "submitted"))
                if self.is_live(p["intent"]) == live
                and (account is None or (p["intent"].get("ibkr_account") or active) == account)]

    # ---------------------------------------------------------- approve
    def approve(self, pid: str, confirm: Callable[[list[str], object], bool],
                now: datetime | None = None, *, by: str, version: str | None = None, tap=None) -> dict:
        """by: who approves it. The owner approves with a tap in the app, never in the chat (yourcall.app_tap).
        version: the exact order that was approved (orderversion.py). Any other order is refused and keeps waiting.
        tap: which tap in the app this is; one tap sends an order once (sending.py)."""
        # The watcher and the protect process can both reach for the same proposal (an app tap + the autopilot,
        # a crash sell + the autopilot). One approval at a time per proposal, and the status is read again once
        # we hold it — a proposal is never sent twice.
        from .locks import acquire, approve_lock, release
        tok = acquire(approve_lock(self.cfg.state_path, pid), wait=30)
        if tok is None:
            raise ValueError(f"{pid} is being sent by another Vantage process right now")
        try:
            return self._approve(pid, confirm, now, by, version, tap)
        finally:
            release(tok)

    def _approve(self, pid: str, confirm: Callable[[list[str], object], bool],
                 now: datetime | None, by: str, version: str | None, tap) -> dict:
        from . import sending, yourcall
        from .owner import is_owner
        now = now or now_utc()
        if is_owner(by) and not yourcall.app_tap(by):
            raise ValueError("only your tap in the app approves an order. It waits in Orders")
        p = self.store.get(pid)
        if not p:
            raise ValueError(f"no proposal {pid}")
        if p["status"] != "proposed":
            raise ValueError(f"{pid} is {p['status']}, only 'proposed' can be approved")
        if datetime.fromisoformat(p["expires_at"]) <= now:
            self.store.set_status(pid, "expired", "not approved before the session close", now=now)
            raise ValueError(f"{pid} expired at the session close — re-propose with fresh prices")
        must_match(p["intent"], version)
        again = sending.tried(self.store, pid)
        if again:
            if not yourcall.app_tap(by) or (tap and sending.used(self.store, pid, tap)):
                raise ValueError("sending it was interrupted before: only a new tap in the app sends it again")

        from .owner import owner_ask
        if owner_ask(p["intent"].get("meta")) and p["intent"].get("type") != "stock_stop" and not is_owner(by):
            raise ValueError("this order was prepared in the chat: only the owner's tap in the app sends it")
        if (p["intent"].get("meta") or {}).get("needs_tap"):
            if not is_owner(by):
                raise ValueError("an engine order waits for the owner's own tap in the app")
        if (p["intent"].get("meta") or {}).get("tap_only"):
            # every new buy is the owner's call: a tap, or a rung of an approved ladder
            if not is_owner(by) and not yourcall.ladder_decided(self.store, p):
                raise ValueError("a new buy is the owner's call — only the owner's tap in the app sends it")
        live = self.is_live(p["intent"])
        if live:                      # over a soft limit: only the owner's own tap sends it (overlimit.py)
            from . import overlimit
            no = overlimit.blocked_for(p["intent"], by)
            if no:
                self.store.log(pid, "over_limit_wait", no, now)
                self.store.db.commit()
                raise ValueError(no)
        if live:                      # the one door: the owner's tap, or Claude said ok to THIS order — nothing else
            from . import autojudge
            ok, who = autojudge.gate(self.cfg, self.store, p, by, now)
            if not ok:
                self.store.log(pid, "claude_no", who, now)
                self.store.db.commit()
                raise ValueError(f"Claude didn't approve this order: {who}")
            if not is_owner(by) and "Claude" not in str(by):
                from .owner import clean as _cl
                by = f"{by} · decided by {_cl(who)}"

        def run(b):
            if again:                                    # it may have reached IBKR after all
                hit = sending.look_up(b, self.cfg.state_path, p)
                if hit:
                    sending.book(self.store, p, hit, now)
                    return self.store.get(pid)
            st = b.account_state()
            v = self._check(p["intent"], st, now)
            if live and p["intent"].get("type") == "stock_stop":
                v = list(v or []) + self._stop_vs_broker(b, p["intent"], st)
            if v and live and is_owner(by) and yourcall.is_buy(p["intent"]):
                from . import overlimit as _ol                      # the owner's tap on a buy decides
                v, waived = yourcall.at_tap(v + [c_ for c_ in _ol.hard_caps(p["intent"], st)
                                                 if c_ not in v], p["intent"], by)
                if waived:
                    self.store.log(pid, "override", "; ".join(waived), now)
            elif v and live and is_owner(by):            # the owner's tap waives soft limits (overlimit.py), never hard ones
                from . import overlimit
                v, waived = overlimit.waive(v, p["intent"], st)
                if waived:
                    self.store.log(pid, "override", "; ".join(waived), now)
            from .overlimit import UNKNOWN
            broken = [x for x in v if x.startswith(UNKNOWN)]
            if broken and len(broken) == len(v):          # nothing is wrong with the order: it waits until it can be checked
                self.store.log(pid, "check_failed", "; ".join(v), now)
                self.store.db.commit()
                raise ValueError("; ".join(v) + ". The order still waits in Orders")
            if v:
                self.store.set_status(pid, "rejected", "failed re-check at approval: " + "; ".join(v), now=now)
                raise ValueError("risk re-check failed: " + "; ".join(v))
            if not confirm(describe(p["intent"]), st):
                self.store.log(pid, "approval_declined", "", now)
                self.store.db.commit()
                return self.store.get(pid)
            # saved before IBKR is called: a process that stops from here on leaves an order that is looked up
            sending.note(self.store, pid, by, order_version(p["intent"]), tap, now)
            self.store.set_status(pid, "approved", f"confirmed by {by}", now=now)
            try:
                ids = b.place(p["intent"], pid)
            except sending.Unconfirmed as e:
                self.store.log(pid, "unconfirmed", str(e), now)
                self.store.db.commit()
                raise
            except Exception as e:  # noqa: BLE001 — record every failure in the audit trail
                self.store.set_status(pid, "error", str(e), now=now)
                self._permission_alarm(p, str(e))
                raise
            self.store.set_status(pid, "submitted", f"order ids {ids}", order_refs=ids, now=now)
            return self.store.get(pid)

        return self._with_broker(False, run, live=live, account=p["intent"].get("ibkr_account"))

    def reject(self, pid: str, reason: str = "rejected by Owner", now: datetime | None = None):
        p = self.store.get(pid)
        if not p or p["status"] != "proposed":
            raise ValueError(f"{pid} cannot be rejected (status {p and p['status']})")
        self.store.set_status(pid, "rejected", reason, now=now)

    # ---------------------------------------------------------- refresh
    def refresh(self, now: datetime | None = None) -> list[dict]:
        """
        Pull order status back from IBKR:
          - sent orders -> filled / cancelled, recording the fill price (for the scorecard)
          - filled swing buys -> detect a protective stop that has triggered (a stop-out)
        Paper and live accounts are refreshed over their own connections.
        """
        now = now or now_utc()
        from .sending import settle
        changes = settle(self, now)
        changes += self._refresh_side(now, live=False)
        if self.live_factory is not None and any(self.is_live(p["intent"])
                                                 for p in self.store.list(statuses=("submitted",))):
            changes += self._refresh_side(now, live=True)
        try:
            changes += self.reconcile_from_journal(now)
        except Exception as e:  # noqa: BLE001
            changes.append({"id": "-", "status": f"journal exit reconcile skipped: {e}", "orders": []})
        return changes

    def reconcile_from_journal(self, now: datetime | None = None) -> list[dict]:
        """Stock buys whose bracket stop sold them at IBKR, read from the journal's fills (.state/journal/fills.json:
        every paper + real execution, kept for good — IBKR's own API only returns about a day). The watcher only learns
        of a stop fill while the order is in its session, so after a restart the journal is the one source; without it
        a stopped trade stays open and is marked at today's price. A sale is the buy's own stop when the execution
        carries the buy's id as orderRef (IBKR copies the parent's orderRef to bracket children); logs 'stop_filled'
        dated at the fill, with its price."""
        now = now or now_utc()
        fp = self.cfg.state_path / "journal" / "fills.json"
        if not fp.exists():
            return []
        try:
            mtime = fp.stat().st_mtime
        except OSError:
            return []
        seen = getattr(self, "_journal_seen", None)       # (mtime, when) of the last full pass
        if seen and seen[0] == mtime and now - seen[1] < timedelta(minutes=10):
            return []      # a stop fill shows up as a new journal row; every 10 min anyway (buy marked filled late)
        try:
            fills = list(json.loads(fp.read_text()).values())
        except Exception:  # noqa: BLE001
            return []                                    # torn read while journal.py writes — next pass
        self._journal_seen = (mtime, now)

        def utc(x) -> datetime | None:
            try:
                d = datetime.fromisoformat(str(x).replace(" ", "T"))
            except (TypeError, ValueError):
                return None
            return (d if d.tzinfo else d.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)
        own: dict[str, list[dict]] = {}
        for f in fills:
            if f.get("sec") == "STK" and f.get("side") == "SLD" and f.get("ref") and utc(f.get("t")):
                own.setdefault(str(f["ref"]), []).append(f)
        if not own:
            return []
        buys = [p for p in self.store.list(statuses=("filled",), limit=10_000)
                if p["intent"].get("type") == "stock_buy" and p["id"] in own
                and not self.store.events_for(p["id"], "stop_filled")
                and not self.store.events_for(p["id"], "closed_outside")]
        if not buys:
            return []
        from .scorecard import _fill
        sells = []
        for q in self.store.list(statuses=("filled",), limit=10_000):
            if q["intent"].get("type") == "stock_sell":
                sells.append((q, utc(_fill(self.store, q)[1])))
        out = []
        for p in buys:
            it = p["intent"]
            sym, qty, live = str(it["symbol"]).upper(), float(it["qty"]), self.is_live(it)
            book = "real" if live else "paper"
            mine = sorted((f for f in own[p["id"]] if str(f.get("sym", "")).upper() == sym
                           and (f.get("book") in (None, book))), key=lambda f: utc(f["t"]))
            sold = sum(float(f.get("qty") or 0) for f in mine)
            if not mine or sold < qty - 1e-6:
                continue                                 # nothing, or only part sold by its stop — leave it
            at = utc(mine[0]["t"])
            bought = utc(_fill(self.store, p)[1]) or utc(p.get("created_at"))
            if any(str(q["intent"].get("symbol", "")).upper() == sym and self.is_live(q["intent"]) == live
                   and qt is not None and bought is not None and bought < qt < at
                   for q, qt in sells):
                continue                                 # a system sell FILLED first — the scorecard matches it
            left, notional = qty, 0.0
            for f in mine:
                n = min(left, float(f["qty"]))
                notional += n * float(f["px"])
                left -= n
                if left <= 0:
                    break
            px = round(notional / qty, 4)
            if self.store.events_for(p["id"], "stop_filled"):
                continue                                 # another process logged it meanwhile
            self.store.log(p["id"], "stop_filled", {"price": px, "qty": qty, "ts": at.isoformat(),
                                                    "why": "journal fills (bracket stop)"}, at)
            self.store.db.commit()
            out.append({"id": p["id"], "status": f"{sym} stop filled @ {px} (journal)", "orders": []})
            notify = getattr(self, "notify", None)
            if live and notify and now - at <= timedelta(hours=24):   # old ones: correct the record quietly
                try:
                    buy = float(it.get("limit") or px)
                    loss = (px - buy) * qty
                    notify(f"Stop filled: {sym} {qty:g} @ {px:.2f}",
                           f"Your stop sold {qty:g} {sym} at {px:.2f} ({'+' if loss >= 0 else '−'}${abs(loss):,.0f} "
                           f"vs the buy at {buy:.2f}). The position is closed.", sym)
                except Exception:  # noqa: BLE001
                    pass
        return out

    def _reconcile_live_exits(self, b, now: datetime) -> list[dict]:
        """Real-money stock buys that were closed at IBKR without a system close order: the bracket stop (its
        executions carry the buy's orderRef) or a sale the owner made in the IBKR app. Without this they stay "open" in
        the scorecard, marked at the regular close. Logs 'stop_filled' / 'closed_outside' with the real price."""
        since = (now - timedelta(days=10)).isoformat()
        cands = [p for p in self.store.list(statuses=("filled",), limit=3000)
                 if self.is_live(p["intent"]) and p["intent"].get("type") == "stock_buy"
                 and str(p.get("updated_at") or "") >= since
                 and not self.store.events_for(p["id"], "stop_filled")
                 and not self.store.events_for(p["id"], "closed_outside")]
        if not cands:
            return []
        acct = getattr(b, "account", None)
        cands = [p for p in cands if not acct or not p["intent"].get("ibkr_account") or p["intent"]["ibkr_account"] == acct]
        if not cands:
            return []
        execs = b.executions()
        st = b.account_state()
        closes = [q for q in self.store.list(statuses=("filled",), limit=3000)
                  if self.is_live(q["intent"]) and q["intent"].get("type") == "stock_sell"]
        out = []
        for p in cands:
            sym = str(p["intent"]["symbol"]).upper()
            qty = float(p["intent"]["qty"])
            if any(str(q["intent"].get("symbol", "")).upper() == sym and str(q.get("created_at")) > str(p.get("created_at"))
                   for q in closes):
                continue                                 # a system close order handles it (scorecard matches it)
            own = [e for e in execs if e["ref"] == p["id"] and e["side"] == "SLD" and e["sec_type"] == "STK"]
            kind, sold = None, []
            if own:
                kind, sold = "stop_filled", own
            elif st.stock_qty(sym) <= 0:
                start = str(p.get("created_at") or "").replace(" ", "T")[:19]
                sold = [e for e in execs if e["symbol"] == sym and e["side"] == "SLD" and e["sec_type"] == "STK"
                        and e["time"][:19] >= start]
                kind = "closed_outside"
            if not kind:
                continue
            left, notional = qty, 0.0
            for e in sorted(sold, key=lambda e: e["time"]):
                n = min(left, e["shares"])
                notional += n * e["price"]
                left -= n
                if left <= 0:
                    break
            px = round(notional / (qty - left), 4) if qty - left > 0 else None
            if px is None:
                continue                                 # no execution seen yet (IBKR keeps ~1 day) — try next pass
            self.store.log(p["id"], kind, {"price": px, "qty": qty - left, "ts": now.isoformat(),
                                           "why": "IBKR executions" if px else "position gone, no execution found"}, now)
            self.store.db.commit()
            out.append({"id": p["id"], "status": f"{sym} {kind.replace('_', ' ')} @ {px}", "orders": []})
            notify = getattr(self, "notify", None)
            if notify and kind == "stop_filled":         # a stop fill always rings, pre-market too
                try:
                    loss = (px - float(p["intent"].get("limit") or px)) * (qty - left)
                    notify(f"Stop filled: {sym} {qty - left:g} @ {px:.2f}",
                           f"Your stop sold {qty - left:g} {sym} at {px:.2f} "
                           f"({'+' if loss >= 0 else '−'}${abs(loss):,.0f} vs the buy at "
                           f"{float(p['intent'].get('limit') or px):.2f}). The position is closed; the buy-back watch "
                           f"follows it.", sym)
                except Exception:  # noqa: BLE001
                    pass
        return out

    def _refresh_side(self, now: datetime, live: bool) -> list[dict]:
        side = live
        live = [p for p in self.store.list(statuses=("submitted",)) if self.is_live(p["intent"]) == side]
        watch = [] if side else [p for p in self.store.list(statuses=("filled",), limit=10_000)
                                 if p["intent"].get("type") == "stock_buy" and not self.is_live(p["intent"])
                                 and not self.store.events_for(p["id"], "stop_filled")
                                 and not self.store.events_for(p["id"], "stop_gone")]

        from .optprotect import protected
        watch_opt = [p for p in self.store.list(statuses=("filled",), limit=10_000)
                     if protected(p["intent"]) and self.is_live(p["intent"]) == side
                     and not self.store.events_for(p["id"], "exits_done")]
        unprotected = [p for p in watch_opt if not self.store.events_for(p["id"], "protected")
                       and not _protect_backoff(self.store.events_for(p["id"], "protect_failed"), now)]

        reprotect = []

        def run(b):
            changes = []
            for p in watch_opt:                  # resting take-profit / stop exits that filled at IBKR
                seen = {str((e["detail"] or {}).get("order_id")) for e in self.store.events_for(p["id"], "exit_fill")}
                got = sum(int((e["detail"] or {}).get("qty") or 0) for e in self.store.events_for(p["id"], "exit_fill"))
                for o in b.statuses(p["id"]):
                    is_exit = o.get("kind") or o.get("action") == "SELL"
                    if not is_exit or o["status"] != "Filled" or str(o["order_id"]) in seen:
                        continue
                    n = int(o.get("filled") or o.get("qty") or 0)
                    self.store.log(p["id"], "exit_fill", {"order_id": str(o["order_id"]), "qty": n,
                                                          "price": o.get("avg_price") or None,
                                                          "type": o.get("kind") or o.get("type"),
                                                          "ts": now.isoformat()}, now)
                    got += n
                    changes.append({"id": p["id"], "status": f"exit filled {n}x @ {o.get('avg_price')}", "orders": [o]})
                if got >= int(p["intent"]["qty"]):
                    self.store.log(p["id"], "exits_done", {"qty": got}, now)
                self.store.db.commit()
            open_refs = None
            for p in live:
                orders = b.statuses(p["id"])
                if not orders:
                    # Nothing at IBKR with this ref, working or finished. Once its DAY session is over
                    # it can't fill any more, so free its reserved cash — unless a matching position
                    # exists (then it filled and IBKR just didn't report the order back).
                    # GTC orders from earlier sessions are often missing from this session's trades (IBKR lists
                    # them only via reqAllOpenOrders). Ask for every open order before calling one dead, or a
                    # GTC buy that is still working gets marked "cancelled".
                    if open_refs is None:
                        try:
                            open_refs = {str(o.get("ref")) for o in b.open_orders() if o.get("ref")}
                        except Exception:  # noqa: BLE001
                            open_refs = set()
                    if p["id"] in open_refs:
                        continue
                    sent = self.store.events_for(p["id"], "cancel_sent")
                    if sent and _age_min(sent[-1].get("ts"), now) > CANCEL_SETTLE_MIN:
                        # The owner rejected it after it was sent and the system cancelled it at IBKR, but IBKR
                        # no
                        # longer lists the cancelled order (completed orders cover one session). Settle it from
                        # the
                        # recorded executions: what filled before the cancel is kept and re-protected.
                        n, px = _journal_bought(self.cfg.state_path, p["id"])
                        if n <= 0:                  # the journal may not have caught up: ask IBKR too
                            try:
                                ex = [e for e in b.executions() if str(e.get("ref") or "") == p["id"]
                                      and str(e.get("side") or "").upper().startswith("B")
                                      and str(e.get("sec_type") or "").upper() != "BAG"]   # combo row + long leg
                            except Exception:  # noqa: BLE001
                                ex = None
                            if ex:
                                n = sum(float(e.get("shares") or 0) for e in ex)
                                px = sum(float(e.get("shares") or 0) * float(e.get("price") or 0) for e in ex) / n
                            elif ex is None or (_has_position(b, p["intent"])
                                                and _age_min(sent[-1].get("ts"), now) < CANCEL_HELD_SETTLE_MIN):
                                # can't prove nothing filled yet (the shares may be another order's): wait for
                                # the
                                # journal / IBKR — but not for ever (e.g. a ladder step on a held stock)
                                continue
                        if n > 0:
                            self.store.log(p["id"], "fill", {"price": px, "qty": n, "partial": True,
                                                             "ts": now.isoformat()}, now)
                            self.store.set_status(p["id"], "filled", f"partly filled ({n:g}) before your cancel",
                                                  now=now)
                            if protected(p["intent"]):
                                reprotect.append((p, int(n), float(px or p["intent"]["limit"])))
                            changes.append({"id": p["id"], "status": "filled", "orders": []})
                        else:
                            self.store.set_status(p["id"], "cancelled", "cancelled at IBKR after your reject in the app",
                                                  now=now)
                            changes.append({"id": p["id"], "status": "cancelled", "orders": []})
                        continue
                    age_min = _age_min(p.get("updated_at") or p.get("created_at"), now)
                    if p["intent"].get("type") == "stock_stop" and age_min > 10:
                        # GTC records never expire, so a stop would stay 'submitted' after its position was
                        # sold, and
                        # heat/protection would count a stop that isn't there. A stop that is not open at IBKR
                        # protects
                        # nothing.
                        held = _has_position(b, p["intent"])
                        self.store.set_status(p["id"], "cancelled",
                                              "stop no longer at IBKR" + (" — the shares are still held, re-protect them"
                                                                          if held else " (position closed)"), now=now)
                        changes.append({"id": p["id"], "status": "cancelled", "orders": []})
                        continue
                    if datetime.fromisoformat(p["expires_at"]) <= now and not _has_position(b, p["intent"]):
                        self.store.set_status(p["id"], "cancelled",
                                              "no longer at IBKR after the session close, never filled", now=now)
                        changes.append({"id": p["id"], "status": "cancelled", "orders": []})
                    continue
                # the entry order (not the protective stop child)
                main = next((o for o in orders if not o.get("parent_id")), orders[0])
                if p["intent"].get("type") == "option_buy":
                    # standalone take-profits carry the buy's ref and no parent — the entry is the BUY (a
                    # working
                    # take-profit listed first would otherwise be read as the buy)
                    main = next((o for o in orders if not o.get("parent_id")
                                 and str(o.get("action") or "BUY").upper() == "BUY" and not o.get("kind")), main)
                detail = ", ".join(f"{o['order_id']}:{o['status']}" for o in orders)
                if main["status"] == "Filled":
                    new = "filled"
                    try:            # the broker may have sold fewer than asked (capped at what was held)
                        n_f = int(float(main.get("filled") or 0))
                    except (TypeError, ValueError):
                        n_f = 0
                    self.store.log(p["id"], "fill", {"price": main.get("avg_price") or None,
                                                     "qty": (n_f if 0 < n_f <= int(p["intent"].get("qty") or 0)
                                                             else p["intent"].get("qty")),
                                                     "ts": now.isoformat()}, now)
                    if protected(p["intent"]):
                        reprotect.append((p, int(p["intent"]["qty"]),
                                          float(main.get("avg_price") or p["intent"]["limit"])))
                elif main["status"] in DONE_BAD and protected(p["intent"]) and int(main.get("filled") or 0) > 0:
                    # partly filled, then the DAY order ended: keep what we got and re-place exits for it
                    n = int(main["filled"])
                    new = "filled"
                    self.store.log(p["id"], "fill", {"price": main.get("avg_price") or None, "qty": n,
                                                     "partial": True, "ts": now.isoformat()}, now)
                    reprotect.append((p, n, float(main.get("avg_price") or p["intent"]["limit"])))
                elif main["status"] in DONE_BAD:
                    new = "cancelled"
                    try:        # record the shares that DID trade before the order ended
                        n_part = float(main.get("filled") or 0)
                    except (TypeError, ValueError):
                        n_part = 0.0
                    if n_part > 0:
                        self.store.log(p["id"], "partial_fill", {"qty": n_part, "price": main.get("avg_price") or None,
                                                                 "ts": now.isoformat()}, now)
                else:
                    continue
                self.store.set_status(p["id"], new, detail, now=now)
                changes.append({"id": p["id"], "status": new, "orders": orders})
                if side and new == "filled":
                    self._notify_auto(p, "filled", price=main.get("avg_price"))
                    try:                                # the thesis opens / records the exit (mind.py)
                        from .mind import on_fill
                        on_fill(self.cfg.state_path, p, main.get("avg_price"), now)
                    except Exception:  # noqa: BLE001
                        pass
            for p in watch:
                for o in b.statuses(p["id"]):
                    if not o.get("parent_id"):
                        continue
                    if o["status"] == "Filled":
                        self.store.log(p["id"], "stop_filled", {"price": o.get("avg_price") or None,
                                                                "ts": now.isoformat()}, now)
                        self.store.db.commit()
                        changes.append({"id": p["id"], "status": "stopped out", "orders": [o]})
                    elif o["status"] in DONE_BAD:
                        self.store.log(p["id"], "stop_gone", o["status"], now)   # cancelled (e.g. by an exit)
                        self.store.db.commit()
            # Orphans: orders still working at IBKR for a proposal that is over (entry cancelled or
            # expired). A bracket stop left behind with no shares would SELL SHORT if it triggered.
            if side:
                try:
                    changes += self._reconcile_live_exits(b, now)
                except Exception as e:  # noqa: BLE001
                    changes.append({"id": "-", "status": f"exit reconcile skipped: {e}", "orders": []})
            done = {"cancelled", "expired", "rejected", "error"}
            # On the real account only buys: a leftover stop there is the positions fixer's work.
            orphans = sorted({o["ref"] for o in b.open_orders() if o.get("ref") and (not side or o.get("action") == "BUY")
                              and (q := self.store.get(o["ref"])) and q["status"] in done})
            return changes, orphans

        changes, orphans = self._with_broker(True, run, live=side)
        from .scorecard import _fill
        for p in unprotected:                      # filled earlier, exits not in yet (e.g. IBKR was slow)
            if not any(r[0]["id"] == p["id"] for r in reprotect):
                ev = self.store.events_for(p["id"], "fill")
                n = int(((ev[-1]["detail"] or {}).get("qty") if ev and isinstance(ev[-1]["detail"], dict) else 0)
                        or p["intent"]["qty"])
                reprotect.append((p, n, _fill(self.store, p)[0]))
        for p, n, px in reprotect:                 # bought options: exits go in right after the fill
            try:
                self._last_protected_qty = None

                def _prot(b, p=p, n=n, px=px):
                    r = b.protect_option(p["intent"], p["id"], n, px)
                    self._last_protected_qty = getattr(b, "last_protected_qty", None)   # what was REALLY covered
                    return r
                ids = self._with_broker(False, _prot, live=side, account=p["intent"].get("ibkr_account"))
                if ids:
                    covered = getattr(self, "_last_protected_qty", None)
                    self.store.log(p["id"], "protected", {"qty": int(covered) if covered else n, "entry": px,
                                                          "orders": len(ids)}, now)
                    changes.append({"id": p["id"], "status": f"exits placed ({len(ids)} orders)", "orders": []})
            except Exception as e:  # noqa: BLE001
                self.store.log(p["id"], "protect_failed", str(e), now)
            self.store.db.commit()
        if orphans:
            def cancel(b):
                for ref in orphans:
                    n = b.cancel_ref(ref, entry_only=side)
                    self.store.log(ref, "orphans_cancelled", {"orders": n}, now)
                    self.store.db.commit()
                    changes.append({"id": ref, "status": f"cancelled {n} orphaned order(s)", "orders": []})
            self._with_broker(False, cancel, live=side)
        return changes


def _protect_backoff(fails: list[dict], now: datetime) -> bool:
    """After a failed exit placement, wait 10 min x number of failures (max 2 h) before trying again — a contract
    IBKR won't answer for must never cost the watcher 30 s every minute."""
    if not fails:
        return False
    try:
        last = datetime.fromisoformat(str(fails[-1]["ts"]))
    except (KeyError, TypeError, ValueError):
        return False
    if last.tzinfo is None:
        last = last.replace(tzinfo=timezone.utc)
    return (now - last).total_seconds() < min(7200, 600 * len(fails))
