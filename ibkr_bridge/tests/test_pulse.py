"""Market pulse: named levels, crossings, trend, VIX, and the market status it saves."""
from datetime import datetime
from zoneinfo import ZoneInfo

from ibkr_bridge import pulse as pu
from ibkr_bridge import regime

NOON = datetime(2026, 11, 17, 12, 0, tzinfo=ZoneInfo("America/New_York"))


def daily(n=260, start=100.0, step=0.001):
    c, x = [], start
    for i in range(n):
        x *= 1 + step + (0.01 if i % 20 == 10 else 0) - (0.01 if i % 20 == 15 else 0)
        c.append(x)
    return dict(d=[f"2026-{1 + i // 28 % 12:02d}-{1 + i % 28:02d}" for i in range(n)], o=c, h=[v + 1 for v in c],
                l=[v - 1 for v in c], c=c)


def test_levels_are_named_sorted_and_not_doubled():
    lv = pu.build_levels(daily())
    prices, names = [x["price"] for x in lv], " ".join(x["name"] for x in lv)
    assert prices == sorted(prices)
    assert "200-day average" in names and "yesterday's high" in names and "52-week high" in names
    assert all(abs(prices[i] / prices[i - 1] - 1) >= 0.0015 for i in range(1, len(prices)))


def test_a_level_must_be_passed_clearly():
    lv = [dict(name="50-day average", price=100.0)]
    assert pu.crossings(lv, 99.5, 100.09) == []                        # under 0.1% above it
    assert pu.crossings(lv, 99.5, 100.5)[0]["dir"] == "up"
    assert pu.crossings(lv, 100.5, 99.5)[0]["dir"] == "down"


def test_trend_and_vix_words():
    d = daily()
    trend, strength = pu.trend_state(d["c"], d["c"][-1] + 1)
    assert trend == "uptrend" and strength is not None
    assert [pu.vix_band(v) for v in (14, 21, 31)] == ["calm", "elevated", "panic"]


class Phone:
    def __init__(self):
        self.docs, self.rang = {}, []

    def publish(self, kind, doc):
        self.docs[kind] = doc

    def alert(self, title, *a, **k):
        self.rang.append(title)


def status(tmp_path, phone, change, vix=16.0):
    return pu._status(phone, tmp_path, {"SPY": daily()}, [dict(symbol="SPY", chg=change)], dict(level=vix, chg=0.0), True,
                      NOON, {"alerts": []}, lambda line: None)


def test_the_status_is_saved_published_and_rings_only_when_it_changes(tmp_path):
    phone = Phone()
    assert status(tmp_path, phone, 0.0)["state"] == "GO" and phone.rang == []           # the first reading is quiet
    status(tmp_path, phone, -0.001)
    assert phone.rang == []
    status(tmp_path, phone, -0.03)
    assert phone.rang == ["Market status: SELLOFF (was GO)"] and phone.docs["regime"]["state"] == "SELLOFF"
    assert regime.load(tmp_path, NOON)["state"] == "SELLOFF"
