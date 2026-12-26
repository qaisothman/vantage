"""The paper check: does this IB Gateway treat orders the way the order code expects?

It sends one share of a large stock far under the market to the PAPER account, with its stop, finds it again, changes it and
cancels it. Then it sends a buy whose stop IBKR must refuse. Nothing can fill, and nothing stays behind.

IBKR's documentation leaves some of this open: how fast an order is listed, if a finished order keeps its reference, what
happens to a buy when its stop is refused. The answers are saved in .state/papercheck.json. They count for one Gateway image
and one version of the order code; when either changes, the check has to pass again before enable-live.sh turns on a real
account.

CLI: python -m ibkr_bridge papercheck           runs it (on the server: ~/vantage/paper-check.sh)
     python -m ibkr_bridge papercheck --valid   says if the last run still counts
"""
from __future__ import annotations

import hashlib
import json
import os
import time
from importlib.metadata import version
from pathlib import Path

from .sending import DEAD, SURE_AFTER_S
from .store import now_utc

FILE, REF = "papercheck.json", "papercheck"
CODE = ("broker.py", "sending.py", "papercheck.py")
WAIT_S = 15                 # for a cancel or a refusal


def fingerprint() -> str:
    """The order code, the IBKR library and the Gateway image (docker-compose.yml sets VANTAGE_GATEWAY)."""
    h = hashlib.sha256()
    for f in CODE:
        h.update((Path(__file__).parent / f).read_bytes())
    h.update(f"{version('ib_async')} {os.environ.get('VANTAGE_GATEWAY', '')}".encode())
    return h.hexdigest()[:16]


def last(state) -> tuple[bool, str]:
    """-> (does a passed run count for what is installed now, the words for the owner)"""
    try:
        d = json.loads((Path(state) / FILE).read_text())
    except (OSError, ValueError):
        return False, "not run yet"
    day = str(d.get("at"))[:10]
    if not d.get("passed"):
        return False, f"failed on {day}: " + "; ".join(r["name"] for r in d.get("rows", []) if not r["ok"])
    if d.get("fingerprint") != fingerprint():
        return False, f"passed on {day}, but the Gateway or the order code has changed since"
    return True, f"passed on {day}"


class Failed(Exception):
    """A step that didn't go as the order code expects."""


def need(ok, why: str) -> None:
    if not ok:
        raise Failed(why)


class _Run:
    def __init__(self, cfg, symbol: str, price: float, connect, log):
        self.cfg, self.symbol, self.connect, self.log = cfg, symbol, connect, log
        self.limit, self.stop = round(price * 0.80, 2), round(price * 0.76, 2)      # far under the market: it can't fill
        self.id = f"{REF}-{now_utc():%y%m%d%H%M%S}"
        self.rows, self.facts, self.b, self.sent_at = [], {}, None, None

    # ---- connection
    def reconnect(self) -> None:
        """A new connection knows only what IBKR tells it, like a server process that has just restarted."""
        self.close()
        self.b = self.connect()

    def close(self) -> None:
        if self.b:
            b, self.b = self.b, None
            b.close()

    def orders(self, ref: str) -> tuple[list[dict], list[dict]]:
        """-> (working, finished) orders under this reference"""
        orders, fills = self.b.find_order(ref)
        need(not fills, "the order filled. Look at the paper account in the IBKR app")
        return [o for o in orders if o["status"] not in DEAD], [o for o in orders if o["status"] in DEAD]

    def until(self, test, seconds: float = WAIT_S) -> bool:
        for _ in range(int(seconds)):
            if test():
                return True
            self.b.ib.sleep(1)
        return bool(test())

    # ---- the steps
    def login(self) -> str:
        self.reconnect()
        need(self.b.account.upper().startswith("DU"), "this is not a paper account")
        self.held = self.b.account_state().stock_qty(self.symbol)
        return "connected to the paper account"

    def bracket(self) -> str:
        self.sent_at = time.monotonic()
        self.b.place(dict(type="stock_buy", symbol=self.symbol, qty=1, limit=self.limit, stop=self.stop), self.id)
        working, _ = self.orders(self.id)
        need(sorted(o["action"] for o in working) == ["BUY", "SELL"],
             "IBKR lists " + (", ".join(f"{o['action']} {o['status']}" for o in working) or "nothing")
             + " instead of a buy and its stop")
        return f"buy 1 {self.symbol} at {self.limit}, stop {self.stop}"

    def found(self) -> str:
        self.reconnect()
        need(self.until(lambda: len(self.orders(self.id)[0]) == 2, SURE_AFTER_S), "a new connection doesn't see the order")
        took = time.monotonic() - self.sent_at
        self.facts["listed_after_s"] = round(took, 1)
        need(took < SURE_AFTER_S, f"IBKR listed it after {took:.0f} s, and the server stops waiting after {SURE_AFTER_S} s")
        return f"a new connection finds both within {took:.0f} s"

    def change(self) -> str:
        want = round(self.limit * 0.99, 2)
        need(self.b.modify_working(self.id, limit=want) == 1, "the buy could not be changed")
        now_ = lambda: [o["limit"] for o in self.b.open_orders() if o["ref"] == self.id and o["action"] == "BUY"]
        need(self.until(lambda: now_() == [want]), f"IBKR shows the limit {now_()}, not {want}")
        return f"new limit {want}"

    def cancel(self) -> str:
        self.b.cancel_ref(self.id)
        need(self.until(lambda: not self.orders(self.id)[0]), "the order still works after the cancel")
        return "the buy and its stop are gone"

    def finished(self) -> str:
        self.reconnect()
        need(self.until(lambda: any(o["action"] == "BUY" for o in self.orders(self.id)[1])),
             "IBKR doesn't list the cancelled order under its reference")
        return "IBKR lists the cancelled order under its reference"

    def refused_stop(self) -> str:
        """A stop price that is not a whole cent: IBKR refuses the stop, and the buy must not stay without it."""
        from ib_async import LimitOrder, Stock, StopLimitOrder
        ib, ref = self.b.ib, self.id + "-r"
        stock = self.b._qualify(Stock(self.symbol, "SMART", "USD"))
        common = dict(account=self.b.account, orderRef=ref, outsideRth=True)
        buy = LimitOrder("BUY", 1, self.limit, transmit=False, tif="DAY", **common)
        buy.orderId = ib.client.getReqId()
        stop = StopLimitOrder("SELL", 1, round(self.stop - 1, 2), self.stop + 0.0037, parentId=buy.orderId, transmit=True,
                              tif="GTC", **common)
        trades = [ib.placeOrder(stock, buy), ib.placeOrder(stock, stop)]
        need(self.until(lambda: self.b._refused(trades[1])),
             "IBKR took a stop price that is not a whole cent, so this can't be tried")
        ib.sleep(2)
        alone = trades[0].orderStatus.status not in DEAD
        self.facts["refused_stop"] = "the buy stays, the server cancels it" if alone else "IBKR ends the buy too"
        self.b._cancel_rest(trades, self.symbol)
        need(self.until(lambda: not self.orders(ref)[0]), "the buy still works without its stop")
        return self.facts["refused_stop"]

    def clean(self) -> str:
        try:
            return self._clean()
        except Exception as e:  # noqa: BLE001
            raise RuntimeError(f"{e or type(e).__name__}. Look in the IBKR app (paper account) for an order of 1 "
                               f"{self.symbol} and cancel it") from e

    def _clean(self) -> str:
        self.reconnect()
        for ref in (self.id, self.id + "-r"):
            self.b.cancel_ref(ref)
        need(self.until(lambda: not [o for o in self.b.open_orders() if str(o["ref"]).startswith(REF)]),
             "an order of this check still works")
        need(self.b.account_state().stock_qty(self.symbol) == self.held, "the holding has changed")
        return "no order is left"

    STEPS = (("Paper login", login), ("Buy with its stop", bracket), ("Found again by its reference", found),
             ("Price change", change), ("Cancel", cancel), ("Finished orders keep their reference", finished),
             ("A refused stop leaves no buy alone", refused_stop), ("Nothing stays behind", clean))

    def go(self) -> bool:
        ok = True
        try:
            for name, step in self.STEPS:
                if not ok and step is not _Run.clean:
                    continue                                 # after a failure only the clean-up runs
                try:
                    good, text = True, step(self)
                except Exception as e:  # noqa: BLE001
                    good, text = False, str(e) or type(e).__name__
                self.rows.append(dict(name=name, ok=good, text=text))
                self.log(f"  {'ok' if good else 'FAIL':<5} {name}: {text}")
                ok = ok and good
                if not good and step is _Run.login:
                    break
        finally:
            self.close()
        return ok


def run(cfg, symbol: str = "KO", quote=None, connect=None, log=print) -> bool:
    from .broker import IBKRBroker
    if quote is None:
        from .ai import yahoo_quote as quote
    q = quote(symbol)
    if not q:
        log(f"No price for {symbol}, so nothing was sent. Try again.")
        return False
    r = _Run(cfg, symbol, float(q["last"]), connect or (lambda: IBKRBroker(cfg, readonly=False)), log)
    passed = r.go()
    p = cfg.state_path / FILE
    out = dict(at=now_utc().isoformat(timespec="seconds"), passed=passed, fingerprint=fingerprint(),
               gateway=os.environ.get("VANTAGE_GATEWAY"), rows=r.rows, facts=r.facts)
    p.with_suffix(".new").write_text(json.dumps(out, indent=1))
    p.with_suffix(".new").replace(p)
    log("The paper check passed." if passed else "The paper check FAILED. A real account can't be turned on.")
    return passed
