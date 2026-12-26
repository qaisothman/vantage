"""A simulated IBKR.

`Exchange` holds the accounts, the quotes and the orders, and fills orders. `SimIB` is a connection to it with the
methods of `ib_async.IB`, so `IBKRBroker` runs on it unchanged.

How orders fill:
  buy limit    at the ask, when the ask is at or under the limit
  sell limit   at the bid, when the bid is at or over the limit
  stop limit   a trade at or through the trigger turns it into a limit order. When the price jumps past the limit too,
               the order rests and nothing is sold, as at IBKR.
  bracket      the stop waits until its buy has filled; it is cancelled with the buy
  hours        04:00 to the after-hours end with outsideRth, else regular hours only. A DAY order ends with its session.

Limits: US shares only, whole orders fill at once, no short sales and no margin.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Callable
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
DEAD = ("Cancelled", "Inactive", "Filled")
FEE_PER_SHARE, FEE_MIN = 0.005, 1.0        # USD, a fixed commission per order
HALF_SPREAD = 0.0001                       # half of the bid-ask spread, as a share of the price
ORDER_TYPES = ("LMT", "STP LMT", "STP")


@dataclass
class Quote:
    last: float
    bid: float
    ask: float


@dataclass
class Account:
    cash: float
    positions: dict = field(default_factory=dict)       # symbol -> [shares, average cost]


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


class Exchange:
    """The accounts and the order book. `ports` maps an API port to the account that is logged in there."""

    def __init__(self, accounts: dict[str, float], ports: dict[int, str], now: Callable[[], datetime] = utc_now,
                 on_sleep: Callable[[float], None] | None = None):
        self.accounts = {name: Account(cash=float(cash)) for name, cash in accounts.items()}
        self.ports, self.now = dict(ports), now
        self.on_sleep = on_sleep or (lambda seconds: None)
        self.quotes: dict[str, Quote] = {}
        self.trades, self.fills = [], []
        self._last_id = 100
        self._triggered: set[int] = set()               # permIds of stops that have fired
        self.problems: list[str] = []                   # what the real IBKR would do and this one can't

    def next_id(self) -> int:
        self._last_id += 1
        return self._last_id

    # ------------------------------------------------------------ prices
    def tick(self, symbol: str, last: float, bid: float | None = None, ask: float | None = None) -> None:
        """A new trade and book. Fills whatever this price allows."""
        half = max(0.01, last * HALF_SPREAD)
        self.quotes[symbol] = Quote(float(last), round(bid if bid is not None else last - half, 2),
                                    round(ask if ask is not None else last + half, 2))
        self.match(symbol)

    def price(self, symbol: str) -> float:
        q = self.quotes.get(symbol)
        return q.last if q else 0.0

    def net_liq(self, name: str) -> float:
        a = self.accounts[name]
        return a.cash + sum(n * self.price(s) for s, (n, _) in a.positions.items())

    def held(self, name: str, symbol: str) -> float:
        return self.accounts[name].positions.get(symbol, [0.0, 0.0])[0]

    # ------------------------------------------------------------ orders
    def submit(self, contract, order, client_id: int):
        """Place an order, or change it when its order id is known."""
        from ib_async import OrderStatus, Trade
        known = next((t for t in self.trades if order.orderId and t.order.orderId == order.orderId), None)
        if known:
            if known.orderStatus.status not in DEAD:
                known.order = order
                self._log(known, known.orderStatus.status, "Modified")
                self.match(contract.symbol)
            return known
        order.orderId = order.orderId or self.next_id()
        order.permId, order.clientId = order.orderId + 9000, client_id
        t = Trade(contract, order, OrderStatus(orderId=order.orderId, permId=order.permId, clientId=client_id,
                                               remaining=float(order.totalQuantity)), [], [])
        self.trades.append(t)
        why = self._refusal(t)
        if why:
            self._log(t, "Inactive", why, code=201)
            return t
        self._log(t, "PreSubmitted" if order.orderType.startswith("STP") else "Submitted")
        self.match(contract.symbol)
        return t

    def cancel(self, order, why: str = "") -> None:
        for t in self.trades:
            if t.orderStatus.status not in DEAD and order.orderId in (t.order.orderId, t.order.parentId):
                self._log(t, "Cancelled", why)          # the order, and the stop that waits for it

    def _refusal(self, t) -> str | None:
        o, sym = t.order, t.contract.symbol
        if t.contract.secType != "STK":
            return "The simulation trades shares only"
        if o.orderType not in ORDER_TYPES:
            return f"The simulation has no {o.orderType} orders"
        if o.account not in self.accounts:
            return f"No account {o.account}"
        qty = float(o.totalQuantity)
        if o.action == "BUY":
            waiting = sum(float(x.order.totalQuantity) * float(x.order.lmtPrice) for x in self.trades
                          if x is not t and x.order.account == o.account and x.order.action == "BUY"
                          and x.orderStatus.status not in DEAD)
            if waiting + qty * float(o.lmtPrice) > self.accounts[o.account].cash:
                return "The order value is over the free cash in the account"
        if o.action == "SELL" and not o.parentId and qty > self.held(o.account, sym):
            return "The account doesn't hold these shares: no short sales"
        return None

    def _log(self, t, status: str, message: str = "", code: int = 0) -> None:
        from ib_async import TradeLogEntry
        t.orderStatus.status = status
        t.log.append(TradeLogEntry(self.now(), status, message, code))

    # ------------------------------------------------------------ matching
    def match(self, symbol: str | None = None) -> None:
        """Fill every working order that the current quotes allow, and end the DAY orders of a past session."""
        for t in list(self.trades):
            if t.orderStatus.status in DEAD or symbol and t.contract.symbol != symbol:
                continue
            if self._over(t):
                self.cancel(t.order, "The session of this DAY order has ended")
                continue
            q = self.quotes.get(t.contract.symbol)
            if q and self._open_for(t.order) and self._transmitted(t):
                price = self._fill_price(t, q)
                if price is not None:
                    self._fill(t, price)

    def _transmitted(self, t) -> bool:
        """A buy sent with transmit=False waits for its stop; the stop waits until the buy has filled."""
        if t.order.parentId:
            parent = next((p for p in self.trades if p.order.orderId == t.order.parentId), None)
            return parent is None or parent.orderStatus.status == "Filled"
        return bool(t.order.transmit) or any(c.order.parentId == t.order.orderId and c.order.transmit
                                             for c in self.trades)

    def _fill_price(self, t, q: Quote) -> float | None:
        o = t.order
        buy = o.action == "BUY"
        if o.orderType.startswith("STP"):
            if o.permId not in self._triggered:
                trigger = float(o.auxPrice)
                if q.last < trigger if buy else q.last > trigger:
                    return None
                self._triggered.add(o.permId)
                self._log(t, "Submitted", "Stop triggered")
            if o.orderType == "STP":
                return q.ask if buy else q.bid
        limit = float(o.lmtPrice)
        if buy:
            return q.ask if q.ask <= limit else None
        return q.bid if q.bid >= limit else None

    def _fill(self, t, price: float) -> None:
        from ib_async import Execution, Fill
        o, sym = t.order, t.contract.symbol
        acct, qty = self.accounts[o.account], float(o.totalQuantity)
        held, cost = acct.positions.get(sym, [0.0, 0.0])
        fee = max(FEE_MIN, qty * FEE_PER_SHARE)
        if o.action == "BUY":
            acct.positions[sym] = [held + qty, (held * cost + qty * price + fee) / (held + qty)]
            acct.cash -= qty * price + fee
            realized = None
        else:
            if qty > held:                               # its shares were sold by another order meanwhile
                self.problems.append(f"order {o.orderId} sells {qty:g} {sym} with {held:g} held: a short at IBKR")
                self._log(t, "Cancelled", "The account doesn't hold these shares any more")
                return
            acct.cash += qty * price - fee
            realized = (price - cost) * qty - fee
            acct.positions[sym] = [held - qty, cost]
            if held == qty:
                del acct.positions[sym]
        s = t.orderStatus
        s.filled, s.remaining, s.avgFillPrice, s.lastFillPrice = qty, 0.0, price, price
        n = len(self.fills) + 1
        ex = Execution(execId=f"sim-{n:05d}", time=self.now(), acctNumber=o.account, exchange="SIM",
                       side="BOT" if o.action == "BUY" else "SLD", shares=qty, price=price, permId=o.permId,
                       clientId=o.clientId, orderId=o.orderId, cumQty=qty, avgPrice=price, orderRef=o.orderRef)
        f = Fill(t.contract, ex, commission_report(ex.execId, fee, realized), ex.time)
        self.fills.append(f)
        t.fills.append(f)
        self._log(t, "Filled", f"Fill {qty:g}@{price:.2f}")

    # ------------------------------------------------------------ hours
    def _open_for(self, o) -> bool:
        from ..stopchase import session
        s = session(self.now())
        return s == "regular" or s == "extended" and bool(o.outsideRth)

    def _over(self, t) -> bool:
        from .. import mcal
        o = t.order
        if o.tif == "GTC":
            return False
        placed, day = t.log[0].time.astimezone(ET), mcal.session_day(t.log[0].time)
        while True:                                      # sent after the close, it belongs to the next session
            if mcal.is_trading_day(day):
                end = datetime.combine(day, mcal.ext_end(day) if o.outsideRth else mcal.close_time(day), ET)
                if placed < end:
                    return self.now() >= end
            day += timedelta(days=1)


def commission_report(exec_id: str, fee: float, realized: float | None):
    """ib_async 3 renamed `commission` to `commissionAndFees`; this fills the one that the installed version has."""
    from ib_async import CommissionReport
    name = "commissionAndFees" if "commissionAndFees" in CommissionReport.__dataclass_fields__ else "commission"
    return CommissionReport(execId=exec_id, currency="USD", realizedPNL=realized or 0.0, **{name: fee})


class _Client:
    """The low-level part of a connection that the broker code reads."""

    def __init__(self, exchange: Exchange):
        self.clientId, self._exchange = 0, exchange

    def getReqId(self) -> int:
        return self._exchange.next_id()

    def reqAccountUpdates(self, subscribe: bool, account: str) -> None:
        pass


def connection(exchange: Exchange) -> type:
    """-> a class to put in the place of `ib_async.IB`: every connection it makes goes to `exchange`."""

    class SimIB:
        RequestTimeout = 0.0
        simulated = True                                  # guard.lock_account asks for this

        def __init__(self):
            self.client, self.account, self._connected = _Client(exchange), None, False

        def __getattr__(self, name):
            if not name.startswith("__"):
                exchange.problems.append(f"the code asked for {name}, which the simulated IBKR doesn't have")
            raise AttributeError(f"the simulated IBKR has no {name}")

        # ---- connection
        def connect(self, host="127.0.0.1", port=0, clientId=1, timeout=0, readonly=False, account="", **_):
            if int(port) not in exchange.ports:
                raise ConnectionRefusedError(f"the simulated IBKR has no port {port}")
            self.client.clientId, self.account, self._connected = int(clientId), exchange.ports[int(port)], True
            self.readonly = readonly
            return self

        def disconnect(self):
            self._connected = False

        def isConnected(self) -> bool:
            return self._connected

        def sleep(self, seconds: float = 0.0) -> bool:
            exchange.on_sleep(float(seconds))
            return True

        # ---- account
        def managedAccounts(self) -> list[str]:
            return [self.account]

        def accountSummary(self, account: str = "") -> list:
            a = exchange.accounts[self.account]
            return self._values(NetLiquidation=exchange.net_liq(self.account), TotalCashValue=a.cash,
                                AvailableFunds=a.cash)

        def accountValues(self, account: str = "") -> list:
            return self._values(CashBalance=exchange.accounts[self.account].cash)

        def _values(self, **tags) -> list:
            from ib_async import AccountValue
            return [AccountValue(self.account, tag, f"{v:.2f}", "USD", "") for tag, v in tags.items()]

        def portfolio(self, account: str = "") -> list:
            from ib_async import PortfolioItem
            return [PortfolioItem(contract(s), n, exchange.price(s), n * exchange.price(s), cost,
                                  (exchange.price(s) - cost) * n, 0.0, self.account)
                    for s, (n, cost) in exchange.accounts[self.account].positions.items()]

        def positions(self, account: str = "") -> list:
            from ib_async import Position
            return [Position(self.account, contract(s), n, cost)
                    for s, (n, cost) in exchange.accounts[self.account].positions.items()]

        reqPositions = positions

        # ---- contracts
        def qualifyContracts(self, *contracts) -> list:
            out = []
            for c in contracts:
                if c.secType == "STK" and c.symbol in exchange.quotes:
                    c.conId, c.primaryExchange = contract(c.symbol).conId, "NASDAQ"
                    out.append(c)
            return out

        def reqMarketDataType(self, kind: int) -> None:
            """The account has no market data subscription: the code then takes its prices from Yahoo."""
            raise PermissionError("the simulated IBKR has no market data")

        def reqContractDetails(self, c) -> list:
            from ib_async import ContractDetails
            return [ContractDetails(contract=c, minTick=0.01, marketRuleIds="")]

        # ---- orders
        def placeOrder(self, c, order):
            if self.readonly:
                raise PermissionError("this connection to the simulated IBKR is read-only")
            return exchange.submit(c, order, self.client.clientId)

        def cancelOrder(self, order, *_):
            exchange.cancel(order)

        def _mine(self) -> list:
            return [t for t in exchange.trades if t.order.account == self.account]

        def trades(self) -> list:
            return self._mine()

        def reqAllOpenOrders(self) -> list:
            exchange.match()
            return [t for t in self._mine() if t.orderStatus.status not in DEAD]

        def reqCompletedOrders(self, apiOnly: bool = False) -> list:
            return [t for t in self._mine() if t.orderStatus.status in DEAD]

        def fills(self) -> list:
            return [f for f in exchange.fills if f.execution.acctNumber == self.account]

        def reqExecutions(self, execFilter=None) -> list:
            return self.fills()

    return SimIB


def contract(symbol: str):
    from ib_async import Stock
    c = Stock(symbol, "SMART", "USD", primaryExchange="NASDAQ")
    c.conId = int.from_bytes(symbol.encode()[:7], "big") % 10 ** 9 + 1        # the same id in every run
    return c
