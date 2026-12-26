"""Real-time market data from IBKR, read-only. It needs the account's own market data subscriptions.

Data goes over the live account's gateway when live is enabled, else over the paper gateway. Every process uses its own
client id. Nothing here can place an order.
"""
from __future__ import annotations

import math


def connect(cfg, client_id: int):
    import time as _t
    from ib_async import IB
    from .broker import REQUEST_TIMEOUT, live_down_until, mark_live_down, LIVE_SLOW_CONNECT_S
    ib = IB()
    if cfg.live.enabled:
        host, port = cfg.live.host, int(cfg.live.port)
        down = live_down_until(cfg.state_path)
        if down:                                 # connecting to a logged-out Gateway can hang the watcher
            raise RuntimeError(f"live Gateway not answering — next try after {down}")
    else:
        host, port = cfg.host, int(cfg.port)
    t0 = _t.time()
    ib.connect(host, port, clientId=client_id, readonly=True, timeout=15)
    ib.RequestTimeout = REQUEST_TIMEOUT          # never wait forever on qualify / historical requests
    if cfg.live.enabled and _t.time() - t0 > LIVE_SLOW_CONNECT_S and not ib.managedAccounts():
        ib.disconnect()
        mark_live_down(cfg.state_path)
        raise RuntimeError("live Gateway answered but returned nothing (logged out?) — pausing live reads 10 min")
    ib.reqMarketDataType(1)                      # real-time; IBKR falls back to delayed if not subscribed
    return ib


def _ok(x) -> bool:
    return x is not None and x == x and not (isinstance(x, float) and math.isinf(x))


def underlying(ib, sym: str):
    from ib_async import Index, Stock
    c = Index("SPX", "CBOE", "USD") if sym == "SPX" else Stock(sym, "SMART", "USD")
    return ib.qualifyContracts(c)[0]


def spot(ib, und) -> float | None:
    t = ib.reqMktData(und, "", False, False)
    ib.sleep(2)
    px = t.marketPrice()
    if not _ok(px) or px <= 0:
        px = t.close if _ok(t.close) else None
    ib.cancelMktData(und)
    return float(px) if px else None


def pick_strikes(strikes: list[float], px: float, band: float, maxn: int = 40) -> list[float]:
    """Strikes within +-band of the price, thinned evenly to <= maxn (always keeps the nearest)."""
    inside = sorted(k for k in strikes if px * (1 - band) <= k <= px * (1 + band))
    if len(inside) <= maxn:
        return inside
    step = len(inside) / maxn
    keep = {inside[int(i * step)] for i in range(maxn)}
    keep.add(min(inside, key=lambda k: abs(k - px)))
    return sorted(keep)
