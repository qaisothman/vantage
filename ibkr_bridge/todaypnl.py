"""Profit of today, per position, after fees.

A share held since the last session counts from the previous close. A share bought today counts from its price, and a
share sold today counts up to its price, also when the position is closed by now:

  result = shares now x price now + cash from today's trades - shares at the last close x that close - fees

"Shares at the last close" = the shares now minus today's trades (.state/journal/fills.json). The snapshot of the
positions can be older than a trade; trades after it are added to its quantity.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from . import files, mcal
from .pnlbook import _dedupe_bags, _fill_key, _num


def session_of(at: datetime) -> date:
    """The trading day a moment belongs to. After 20:00 New York it is the next one, on a closed day the last one."""
    d = mcal.session_day(at)
    while not mcal.is_trading_day(d):
        d -= timedelta(days=1)
    return d


def _when(t) -> datetime:
    at = datetime.fromisoformat(str(t).replace("Z", "+00:00"))
    return at if at.tzinfo else at.replace(tzinfo=timezone.utc)


def trades(state, now: datetime) -> dict[tuple, list[dict]]:
    """Today's real trades per account and contract. Raises when the journal can't be read."""
    out: dict[tuple, list[dict]] = {}
    fills = files.read(Path(state) / "journal" / "fills.json", {})
    day = session_of(now)
    use, _ = _dedupe_bags([f for f in fills.values() if f.get("book") == "real" and f.get("sec") != "CASH"
                           and session_of(_when(f["t"])) == day])
    for f in use:
        out.setdefault(_fill_key(f), []).append(f)
    return out


def traded(state, now: datetime | None = None) -> list[tuple]:
    """The contracts traded today; none when the journal can't be read."""
    try:
        return list(trades(state, now or datetime.now(timezone.utc)))
    except Exception:  # noqa: BLE001 - liveview says that the figure is missing
        return []


def _signed(f: dict) -> float:
    return float(f["qty"]) * (1 if str(f["side"]).upper().startswith("B") else -1)


def net(fills: list[dict]) -> float:
    return sum(_signed(f) for f in fills)


def newer(fills: list[dict], read_at) -> bool:
    """Is there a trade that the snapshot of the positions doesn't have yet?"""
    return bool(read_at) and any(_when(f["t"]) > _when(read_at) for f in fills)


def result(fills: list[dict], qty: float, read_at, price: float | None, prev: float | None, mult: float) -> float | None:
    """qty = the position when the snapshot was read (negative = short). None when a price it needs is missing."""
    start = end = float(qty)
    cash = 0.0
    for f in fills:
        n = _signed(f)
        if newer([f], read_at):
            end += n                                     # the snapshot doesn't have this trade yet
        else:
            start -= n
        cash -= n * float(f["px"]) * mult + abs(_num(f.get("comm")) or 0.0)
    if abs(end) > 1e-9 and not price or abs(start) > 1e-9 and not prev:
        return None
    return end * (price or 0.0) * mult + cash - start * (prev or 0.0) * mult
