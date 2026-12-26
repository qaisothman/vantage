"""Report card: losing strategies get cut from real money; Claude's calls are graded vs SPY."""
from datetime import date

from ibkr_bridge import grading, report


def tr(strategy, pnl, R, status="closed", label=None):
    return dict(strategy=strategy, label=label or strategy, pnl=pnl, R=R, status=status, spy=0.0, exit_date="2026-10-01")


def losing(strategy, n):
    return [tr(strategy, -50 - i, -0.6 - i * 0.01) for i in range(n)]


def test_cut_losing_strategies_and_refuse_their_real_openings(tmp_path):
    paper = losing("claude", 10) + losing("hedge", 10) + [tr("swingdesk", 40, 0.5) for _ in range(3)]
    doc = report.build(paper, losing("reentry", 10) + losing("swingdesk", 9), date(2026, 10, 29))
    assert {c["strategy"]: c["book"] for c in doc["cut"]} == {"claude": "paper", "reentry": "real"}     # 9 trades: too early
    report.save_cuts(tmp_path, doc)
    buy = {"type": "stock_buy", "account": "live", "symbol": "X", "meta": {"strategy": "claude"}}
    assert "cut by the report card" in report.cut_reason(tmp_path, buy)
    assert report.cut_reason(tmp_path, {**buy, "meta": {"strategy": "claude", "asked": True}}) is None   # the owner's ask
    assert report.cut_reason(tmp_path, {**buy, "type": "stock_sell"}) is None                           # exits
    assert report.cut_reason(tmp_path, {**buy, "meta": {"strategy": "swingdesk"}}) is None


def test_a_cut_ends_when_the_record_is_no_longer_losing(tmp_path):
    report.save_cuts(tmp_path, report.build(losing("claude", 10), [], date(2026, 10, 29)))
    better = losing("claude", 10) + [tr("claude", 200, 2.0) for _ in range(10)]
    assert report.save_cuts(tmp_path, report.build(better, [], date(2026, 10, 30))) == {}
    buy = {"type": "stock_buy", "account": "live", "symbol": "X", "meta": {"strategy": "claude"}}
    assert report.cut_reason(tmp_path, buy) is None


def test_claude_calls_graded_against_spy():
    days = [f"2026-10-{d:02d}" for d in range(1, 31)]
    spy = {d: 100 + i * 0.1 for i, d in enumerate(days)}            # SPY slowly up
    up = {d: 50 + i for i, d in enumerate(days)}                    # beats SPY
    down = {d: 50 - i * 0.5 for i, d in enumerate(days)}            # lags SPY
    data = {"SPY": spy, "UP": up, "DN": down}
    calls = [dict(symbol="UP", verdict="ok", day="2026-10-02"), dict(symbol="DN", verdict="skip", day="2026-10-02"),
             dict(symbol="UP", verdict="skip", day="2026-10-03"), dict(symbol="DN", verdict="ok", day="2026-10-28")]
    g = grading.score(calls, lambda s: data.get(s, {}))
    assert g["byVerdict"]["ok"] == {"n": 1, "right": 1, "hitRate": 1.0, "avgExcess": g["byVerdict"]["ok"]["avgExcess"]}
    assert g["byVerdict"]["skip"]["n"] == 2 and g["byVerdict"]["skip"]["right"] == 1
    assert g["n"] == 3 and "2/3 right" in g["line"]                 # the last call is too young
