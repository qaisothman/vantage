"""The public web pages that the server's jobs read, with made-up content: economic series and
headlines. Every other address stays blocked by the guard.
"""
from __future__ import annotations

import email.utils
import io
import urllib.error
import urllib.request
import zlib
from datetime import date, datetime, timedelta
from unittest import mock
from urllib.parse import parse_qs, urlparse
from xml.sax.saxutils import escape

import numpy as np

# FRED series -> (level, size of a step, days between two values)
SERIES = {"ICSA": (225000, 6000, 7), "UNRATE": (4.2, 0.08, 30), "PERMIT": (1450, 40, 30), "NEWORDER": (74000, 600, 30),
          "DRTSCILM": (8, 4, 91), "DRCCLACBS": (3.0, 0.08, 91), "NFCI": (-0.4, 0.04, 7), "BAA10Y": (1.8, 0.03, 1),
          "T10Y3M": (0.4, 0.04, 1)}
FIRST_YEAR = 1990
HEADLINES = (
    ("MSFT", "Microsoft raises its outlook for cloud spending"), ("MSFT", "Microsoft opens a data center in Spain"),
    ("SPY", "Stocks rise as bond yields fall"), ("QQQ", "Chip makers lead technology shares higher"),
    ("NVDA", "Nvidia supplier warns about delays"), ("", "Factory orders grow for a third month"),
    ("", "Oil slips after a quiet weekend"), ("", "AAPL and AMD agree on a chip supply deal"),
)


def _rng(name: str) -> np.random.Generator:
    return np.random.default_rng(zlib.crc32(name.encode()))


def series(sid: str, today: date) -> str:
    if sid not in SERIES:
        raise KeyError(sid)
    level, step, gap = SERIES[sid]
    n = (today - date(FIRST_YEAR, 1, 1)).days // gap
    x = np.zeros(n)
    noise = _rng(sid).normal(0, 1, n)
    for i in range(1, n):                                       # it always returns to its level
        x[i] = 0.98 * x[i - 1] + noise[i] * step
    days = [today - timedelta(days=gap * (n - i)) for i in range(n)]
    return f"observation_date,{sid}\n" + "\n".join(f"{d},{level + v:.4f}" for d, v in zip(days, x))


def headlines(sym: str, now: datetime) -> str:
    rows = [(i, t) for i, (s, t) in enumerate(HEADLINES) if s == sym]
    return "<rss><channel>" + "".join(
        f"<item><title>{escape('[Made up] ' + t)}</title><link>https://example.com/{i}</link>"
        f"<pubDate>{email.utils.format_datetime(now - timedelta(minutes=35 + 50 * i))}</pubDate></item>"
        for i, t in rows) + "</channel></rss>"


def page(url: str, now: datetime) -> str | None:
    """-> the made-up page, or None when there is no stand-in for this address."""
    u = urlparse(url)
    q = {k: v[0] for k, v in parse_qs(u.query).items()}
    if u.netloc == "fred.stlouisfed.org" and q.get("id") in SERIES:
        return series(q["id"], now.date())
    if u.netloc == "feeds.finance.yahoo.com":
        return headlines(q["s"], now)
    if u.netloc == "www.cnbc.com":
        return headlines("", now)
    if u.netloc in ("feeds.content.dowjones.io", "feeds.a.dj.com"):
        return "<rss/>"
    return None


class _Answer(io.BytesIO):
    headers: dict = {}


def installed(now):
    """-> a patch: the known addresses get a made-up page, the others go on and meet the guard."""
    ask = urllib.request.urlopen

    def urlopen(request, *a, **k):
        url = request if isinstance(request, str) else request.full_url
        text = page(url, now())
        return ask(request, *a, **k) if text is None else _Answer(text.encode())
    return mock.patch.object(urllib.request, "urlopen", urlopen)
