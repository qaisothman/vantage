"""decisions.py: every Claude decision in one log, shipped off the box and graded vs SPY by role."""
from datetime import date, datetime, timedelta, timezone

from ibkr_bridge import decisions, grading


def test_record_view_and_ship(tmp_path):
    decisions.record(tmp_path, "desk", "ko", "take", "fits the plan", refs=["p1"])
    decisions.record(tmp_path, "autojudge", "CAT", decisions.order_verdict({"type": "stock_sell"}, True), "crash")
    decisions.record(tmp_path, "autojudge", "CAT", decisions.order_verdict({"type": "stock_stop"}, True), "stop move")
    decisions.record(tmp_path, "dispatcher", None, "note", "tripwire -> no change")
    rows = decisions.load(tmp_path)
    assert [r["view"] for r in rows] == ["long", "avoid", "none", "none"]
    assert rows[0]["symbol"] == "KO"

    class R:
        secret = "s"
        sent = []

        def _rpc(self, name, args):
            R.sent.append((name, len(args["p_rows"])))
    assert decisions.ship(tmp_path, R(), force=True) == 4
    assert decisions.ship(tmp_path, R(), force=True) == 0            # outbox: nothing twice
    decisions.record(tmp_path, "crash", "HD", "sell", "shock")
    assert decisions.ship(tmp_path, R(), force=True) == 1
    assert R.sent[0][0] == "bridge_claude_decisions_add"


def test_graded_by_role(tmp_path):
    day0 = date(2026, 10, 1)
    days = [(day0 + timedelta(days=i)).isoformat() for i in range(30)]
    t0 = datetime(2026, 10, 1, 15, tzinfo=timezone.utc)
    decisions.record(tmp_path, "desk", "UP", "take", "", now=t0)        # long a winner: right
    decisions.record(tmp_path, "desk", "DOWN", "drop", "", now=t0)      # avoided a loser: right
    decisions.record(tmp_path, "dispatcher", "DOWN", "buy", "", now=t0)  # bought a loser: wrong
    closes = {"SPY": {d: 100 + i * 0.1 for i, d in enumerate(days)},
              "UP": {d: 100 + i * 2 for i, d in enumerate(days)},
              "DOWN": {d: 100 - i for i, d in enumerate(days)}}
    out = grading.grade_claude(tmp_path, date(2026, 10, 30), closes_of=lambda s: closes.get(s, {}))
    assert out["byRole"]["desk"]["right"] == 2 and out["byRole"]["desk"]["n"] == 2
    assert out["byRole"]["dispatcher"]["right"] == 0
    assert "desk 2/2" in out["roleLine"]
