"""What Claude learns from its own record: similar past cases (cases.py), calibration (calib.py), the team (team.py), and the
evening run that rebuilds them (grading.nightly)."""
import json
import math
from datetime import date, datetime, timedelta
from types import SimpleNamespace

import pytest

from ibkr_bridge import calib, cases, decisions, grading, mind, team, trust
from ibkr_bridge.config import AIConfig
from ibkr_bridge.store import ET

TODAY = date(2026, 11, 6)
SYMBOLS = [f"S{chr(65 + i)}" for i in range(10)]


def days(n: int) -> list[str]:
    out, d = [], TODAY
    while len(out) < n:
        d -= timedelta(days=1)
        if d.weekday() < 5:
            out.append(d.isoformat())
    return out[::-1]


DAYS = days(420)


def prices(growth: float, wave: float = 0.02, phase: float = 0.0) -> dict[str, float]:
    return {d: round(100 * (1 + growth) ** i * (1 + wave * math.sin(i / 9 + phase)), 4) for i, d in enumerate(DAYS)}


def fetch(symbols):
    """SPY rises slowly. The even stocks rise faster, the odd ones fall."""
    all_ = {"SPY": prices(0.0004, 0.0)}
    all_ |= {s: prices(0.0015 if i % 2 == 0 else -0.001, 0.004, i) for i, s in enumerate(SYMBOLS)}
    return {s: all_[s] for s in symbols if s in all_}


def write(p, obj):
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(obj))


def decide(state, n=20, conf=0.9):
    """Claude's ok on a different stock every few days, always `conf` sure. Half of the stocks fall."""
    for i in range(n):
        at = datetime.fromisoformat(DAYS[250 + i * 7]).replace(hour=11, tzinfo=ET)
        decisions.record(state, "desk", SYMBOLS[i % 10], "take", "x", now=at, conf=conf)


# ---------------------------------------------------------------- similar past cases
def test_a_case_needs_a_year_of_prices_and_only_knows_the_days_before():
    stock, market = list(prices(0.001).values()), list(prices(0.0004, 0.0).values())
    vec = cases.features(stock, market)
    assert len(vec) == len(cases.FEATURES)
    assert cases.features(stock[:cases.NEED - 1], market) is None
    closes = prices(0.001)
    assert cases._before(closes, DAYS[300]) == [closes[d] for d in DAYS[:300]]


def test_trades_and_decisions_become_cases(tmp_path):
    trades = [dict(status="closed", R=1.5 if i % 2 else -1.0, symbol=SYMBOLS[i % 10], strategy="swingdesk",
                   entry_date=DAYS[230 + i * 8]) for i in range(12)]
    trades += [dict(status="open", R=None, symbol="SA", entry_date=DAYS[300]),
               dict(status="closed", R=2.0, symbol="SA", entry_date=DAYS[20])]            # too little history before it
    write(tmp_path / "scorecard_live.json", {"trades": trades})
    decide(tmp_path)
    got = cases.update(tmp_path, today=TODAY, log=lambda *a: None, fetch=fetch)
    assert got["trades"] == 12 and got["decisions"] >= 15
    saved = json.loads((tmp_path / "learned" / "cases.json").read_text())["cases"]
    for c in (c for c in saved if c["kind"] == "decision"):
        assert c["right"] is (SYMBOLS.index(c["symbol"]) % 2 == 0), c                     # the rising stocks beat SPY


def test_only_cases_that_are_close_enough_are_shown(tmp_path):
    write(tmp_path / "learned" / "cases.json", dict(
        spread=[1.0] * 9, cases=[dict(kind="trade", symbol="KO", day="2026-10-01", strategy="swingdesk", R=r, vec=[v] * 9)
                                 for r, v in ((1.0, 0.0), (1.0, 0.1), (-1.0, 0.1), (2.0, 0.2), (-1.0, 0.2), (9.0, 5.0))]))
    near = cases.similar(tmp_path, "KO", vec=[0.0] * 9)
    assert near["trades"]["n"] == 5 and near["trades"]["wins"] == 3 and near["trades"]["avgR"] == 0.4
    assert "claudeCalls" not in near
    assert cases.similar(tmp_path, "KO", vec=[9.0] * 9) is None                           # nothing like it: say nothing
    assert cases.similar(tmp_path / "empty", "KO", vec=[0.0] * 9) is None


# ---------------------------------------------------------------- calibration
def test_claude_reads_how_right_and_how_sure_it_was(tmp_path):
    assert calib.block(tmp_path) is None
    decide(tmp_path)
    n = cases.update(tmp_path, today=TODAY, log=lambda *a: None, fetch=fetch)["decisions"]
    calib.update(tmp_path, today=TODAY, log=lambda *a: None)
    r = calib.load(tmp_path)["roles"]["desk"]
    assert r["n"] == n and r["hit"] == pytest.approx(0.5, abs=0.05)
    assert r["confidence"] == {"80-100%": dict(right=r["right"], n=n)}                    # 90% sure, right half of the time
    assert sum(x["n"] for x in r["context"].values()) == n
    text = calib.block(tmp_path)
    assert "YOUR GRADED RECORD" in text and f"said 80-100% {r['right']}/{n}" in text


def test_a_specialist_weighs_by_its_record(tmp_path):
    role = lambda right, n: dict(n=n, right=right, hit=right / n, avgPct=0.0, verdicts={}, confidence={}, context={})
    write(tmp_path / "learned" / "calibration.json", dict(roles={
        "team:risk": role(28, 30), "team:quant": role(3, 30), "team:analyst": role(9, 9)}))
    low, high = calib.WEIGHTS
    assert 1 < calib.weight(tmp_path, "team:risk") <= high
    assert low <= calib.weight(tmp_path, "team:quant") < 1
    assert calib.weight(tmp_path, "team:analyst") == 1.0 == calib.weight(tmp_path, "team:nobody")     # too few calls


# ---------------------------------------------------------------- the evening run
def test_the_evening_run_grades_first_and_one_failure_stops_nothing(tmp_path, monkeypatch):
    ran = []

    def step(name, fail=False):
        def run(state, today=None, log=print):
            ran.append((name, today))
            if fail:
                raise RuntimeError("no network")
            return dict(done=name)
        return run
    monkeypatch.setattr(cases, "update", step("cases"))
    monkeypatch.setattr(calib, "update", step("calibration", fail=True))
    monkeypatch.setattr(mind, "update", step("theses"))
    monkeypatch.setattr(trust, "update", step("trust"))
    out = grading.nightly(tmp_path, today=TODAY, log=lambda *a: None)
    assert ran == [(n, TODAY) for n in ("cases", "calibration", "theses", "trust")]
    assert out["calibration"] == dict(error="no network") and out["trust"] == dict(done="trust")


# ---------------------------------------------------------------- the team
def test_a_buy_over_a_limit_goes_to_the_team(tmp_path, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    ps = [dict(id="p1", intent=dict(type="stock_buy", symbol="CAT", qty=10, limit=100.0, stop=90.0, meta={}))]
    assert team.is_big(ps) is None                          # size alone does not call the team
    ps[0]["intent"]["meta"]["over_limit"] = ["sector"]
    assert team.is_big(ps) == "over a soft limit"
    answers = {"technician": '{"stance":"for","confidence":0.7,"points":["over its 50-day average"],"killer":"under 90"}',
               "analyst": '{"stance":"against","confidence":0.6,"points":["report in 5 days"]}',
               "risk": '{"stance":"against","confidence":0.8,"points":["total risk 9%"]}',
               "quant": '{"stance":"neutral","confidence":0.5,"points":["too few cases"]}'}

    def post(body, key):
        text = '{"case":"the trend is strong","strength":0.6,"wouldChangeIf":"a close under 90"}'
        for k, v in answers.items():
            if team.ROLE[k][:30] in body["system"][0]["text"]:
                text = v
        return {"content": [{"type": "text", "text": text}], "usage": {"input_tokens": 100, "output_tokens": 50},
                "stop_reason": "end_turn"}
    cfg = SimpleNamespace(ai=AIConfig(), state_path=tmp_path)
    tf = team.convene(cfg, "CAT", ps, {}, {}, "BUY 10 CAT @ 100 stop 90", "over a soft limit", post=post,
                      log=lambda *a: None)
    assert tf["lean"] == "AGAINST the trade" and "RED TEAM" in tf["text"]
    assert set(tf["specialists"]) == set(team.ROLE)
    roles = {r["role"] for r in decisions.load(tmp_path)}
    assert {"team:technician", "team:risk", "team:redteam"} <= roles


# ---------------------------------------------------------------- the prices everything is graded with
def test_two_price_feeds_that_disagree_are_reported(tmp_path):
    import time
    from ibkr_bridge import jobhealth
    write(tmp_path / "stream" / "quotes.json", {"ts": time.time(), "quotes": {
        "SPY": {"last": 600.0}, "QQQ": {"last": 500.0}, "CAT": {"last": 100.0}}})
    write(tmp_path / "ibkr_live_snapshot.json", {"all_positions": [{"symbol": "CAT", "sec_type": "STK", "qty": 2}]})
    now = datetime(2026, 11, 10, 11, 0, tzinfo=ET)
    said = jobhealth.feeds_check(tmp_path, now, fetch=lambda s: {"SPY": 600.5, "QQQ": 500.0, "CAT": 95.0})
    assert "CAT IBKR 100.00 vs Yahoo 95.00" in said and "SPY" not in said
    assert jobhealth.feeds_check(tmp_path, datetime(2026, 11, 8, 11, 0, tzinfo=ET), fetch=lambda s: {}) is None      # Sunday
