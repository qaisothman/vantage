"""Technical-analysis primitives: pure functions on plain lists, oldest first.

Series (as long as the input, None until there is enough data): sma, ema, rsi, macd, atr, adx, percent_b, stoch.
Swing points: swings, structure. Bars, {d, o, h, l, c, v} with ISO dates: resample (week, month), group (hours).
"""
from __future__ import annotations

import math
from datetime import date


# ------------------------------------------------------------------ series
def sma(xs: list[float], n: int) -> list[float | None]:
    out, s = [], 0.0
    for i, x in enumerate(xs):
        s += x
        if i >= n:
            s -= xs[i - n]
        out.append(s / n if i >= n - 1 else None)
    return out


def ema(xs: list[float], n: int) -> list[float | None]:
    out: list[float | None] = []
    k, e = 2 / (n + 1), None
    for i, x in enumerate(xs):
        if i < n - 1:
            out.append(None)
            continue
        if e is None:
            e = sum(xs[i - n + 1:i + 1]) / n
        else:
            e += k * (x - e)
        out.append(e)
    return out


def _wilder(xs: list[float], n: int) -> list[float | None]:
    out: list[float | None] = []
    a = None
    for i, x in enumerate(xs):
        if i < n - 1:
            out.append(None)
            continue
        a = sum(xs[:n]) / n if a is None else (a * (n - 1) + x) / n
        out.append(a)
    return out


def rsi(c: list[float], n: int = 14) -> list[float | None]:
    if len(c) < 2:
        return [None] * len(c)
    up = [0.0] + [max(c[i] - c[i - 1], 0.0) for i in range(1, len(c))]
    dn = [0.0] + [max(c[i - 1] - c[i], 0.0) for i in range(1, len(c))]
    au, ad = _wilder(up[1:], n), _wilder(dn[1:], n)
    out: list[float | None] = [None]
    for u, d in zip(au, ad):
        if u is None:
            out.append(None)
        else:
            out.append(100.0 if d == 0 else 100 - 100 / (1 + u / d))
    return out


def macd(c: list[float], fast=12, slow=26, sig=9):
    ef, es = ema(c, fast), ema(c, slow)
    line = [(a - b) if (a is not None and b is not None) else None for a, b in zip(ef, es)]
    vals = [x for x in line if x is not None]
    s = ema(vals, sig) if vals else []
    signal = [None] * (len(line) - len(vals)) + s
    hist = [(a - b) if (a is not None and b is not None) else None for a, b in zip(line, signal)]
    return line, signal, hist


def true_range(h, l, c) -> list[float]:
    return [h[0] - l[0]] + [max(h[i] - l[i], abs(h[i] - c[i - 1]), abs(l[i] - c[i - 1])) for i in range(1, len(c))]


def atr(h, l, c, n: int = 14) -> list[float | None]:
    return _wilder(true_range(h, l, c), n)


def adx(h, l, c, n: int = 14):
    """-> (+DI, -DI, ADX) series."""
    if len(c) < n + 2:
        z = [None] * len(c)
        return z, z, z
    pdm = [0.0] + [max(h[i] - h[i - 1], 0) if (h[i] - h[i - 1]) > (l[i - 1] - l[i]) else 0.0 for i in range(1, len(c))]
    mdm = [0.0] + [max(l[i - 1] - l[i], 0) if (l[i - 1] - l[i]) > (h[i] - h[i - 1]) else 0.0 for i in range(1, len(c))]
    tr = true_range(h, l, c)
    atr_, p_, m_ = _wilder(tr, n), _wilder(pdm, n), _wilder(mdm, n)
    pdi = [(100 * p / a) if (p is not None and a) else None for p, a in zip(p_, atr_)]
    mdi = [(100 * m / a) if (m is not None and a) else None for m, a in zip(m_, atr_)]
    dx = [(100 * abs(p - m) / (p + m)) if (p is not None and m is not None and (p + m)) else None for p, m in zip(pdi, mdi)]
    start = next((i for i, x in enumerate(dx) if x is not None), None)
    adx_: list[float | None] = [None] * len(c)
    if start is not None:
        vals = _wilder([x or 0.0 for x in dx[start:]], n)
        for k, v in enumerate(vals):
            adx_[start + k] = v
    return pdi, mdi, adx_


def percent_b(c: list[float], n: int = 20, k: float = 2.0) -> list[float | None]:
    """Where the close is between the Bollinger bands: 0 at the lower one, 1 at the upper one."""
    out: list[float | None] = []
    for i, mid in enumerate(sma(c, n)):
        if mid is None:
            out.append(None)
            continue
        half = k * math.sqrt(sum((x - mid) ** 2 for x in c[i - n + 1:i + 1]) / n)
        out.append((c[i] - mid + half) / (2 * half) if half else 0.5)
    return out


def stoch(h, l, c, n: int = 14) -> list[float | None]:
    """%K: where the close is in the range of the last n bars, 0 to 100."""
    out: list[float | None] = []
    for i in range(len(c)):
        if i < n - 1:
            out.append(None)
            continue
        hh, ll = max(h[i - n + 1:i + 1]), min(l[i - n + 1:i + 1])
        out.append(100 * (c[i] - ll) / (hh - ll) if hh != ll else 50.0)
    return out


# ------------------------------------------------------------------ points
def swings(h: list[float], l: list[float], k: int = 3) -> tuple[list[int], list[int]]:
    """Pivot highs / lows: bar higher (lower) than the k bars on each side."""
    hi, lo = [], []
    for i in range(k, len(h) - k):
        if h[i] == max(h[i - k:i + k + 1]) and h[i] > max(h[i - k:i]):
            hi.append(i)
        if l[i] == min(l[i - k:i + k + 1]) and l[i] < min(l[i - k:i]):
            lo.append(i)
    return hi, lo


def structure(h: list[float], l: list[float], k: int = 3) -> str:
    """'up' (higher highs + higher lows), 'down' (lower highs + lower lows), else 'range'."""
    hi, lo = swings(h, l, k)
    if len(hi) < 2 or len(lo) < 2:
        return "range"
    hh, hl = h[hi[-1]] > h[hi[-2]], l[lo[-1]] > l[lo[-2]]
    lh, ll = h[hi[-1]] < h[hi[-2]], l[lo[-1]] < l[lo[-2]]
    if hh and hl:
        return "up"
    if lh and ll:
        return "down"
    return "range"


# ------------------------------------------------------------------ resampling
def resample(bars: dict, period: str) -> dict:
    """Daily -> weekly ('W', ISO week) or monthly ('M'). The last (incomplete) period is included."""
    out = dict(d=[], o=[], h=[], l=[], c=[], v=[])
    key_prev = None
    for i, ds in enumerate(bars["d"]):
        y, m, dd = int(ds[:4]), int(ds[5:7]), int(ds[8:10])
        key = (date(y, m, dd).isocalendar()[:2]) if period == "W" else (y, m)
        if key != key_prev:
            out["d"].append(ds); out["o"].append(bars["o"][i]); out["h"].append(bars["h"][i])
            out["l"].append(bars["l"][i]); out["c"].append(bars["c"][i]); out["v"].append(bars["v"][i])
            key_prev = key
        else:
            out["h"][-1] = max(out["h"][-1], bars["h"][i]); out["l"][-1] = min(out["l"][-1], bars["l"][i])
            out["c"][-1] = bars["c"][i]; out["v"][-1] += bars["v"][i]
            out["d"][-1] = ds
    return out


def group(bars: dict, n: int) -> dict:
    """Combine every n bars within the same day (e.g. 1h -> 4h: 09:30-13:30, 13:30-16:00)."""
    out = dict(d=[], o=[], h=[], l=[], c=[], v=[])
    day_prev, k = None, 0
    for i, ds in enumerate(bars["d"]):
        day = ds[:10]
        if day != day_prev or k >= n:
            out["d"].append(ds); out["o"].append(bars["o"][i]); out["h"].append(bars["h"][i])
            out["l"].append(bars["l"][i]); out["c"].append(bars["c"][i]); out["v"].append(bars["v"][i])
            day_prev, k = day, 1
        else:
            out["h"][-1] = max(out["h"][-1], bars["h"][i]); out["l"][-1] = min(out["l"][-1], bars["l"][i])
            out["c"][-1] = bars["c"][i]; out["v"][-1] += bars["v"][i]; k += 1
    return out


def last(xs):
    for x in reversed(xs):
        if x is not None:
            return x
    return None
