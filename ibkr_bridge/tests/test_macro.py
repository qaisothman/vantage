"""Economic data from FRED: the economy rows and Claude's get_macro tool."""
import json
from datetime import date

import numpy as np
import pandas as pd
import pytest

from ibkr_bridge import agent, macro


def _csv(sid, idx, vals):
    return "observation_date," + sid + "\n" + "\n".join(f"{d.date()},{v}" for d, v in zip(idx, vals))


def _fred():
    rng = np.random.default_rng(3)
    freq = {"ICSA": "W-SAT", "NFCI": "W-SAT", "WALCL": "W-SAT", "WTREGEN": "W-SAT", "BAA10Y": "B", "T10Y3M": "B",
            "RRPONTSYD": "B", "DRTSCILM": "QS", "DRCCLACBS": "QS"}
    asked = []

    def fetch(sid):
        asked.append(sid)
        idx = pd.date_range("2005-01-01", date.today(), freq=freq.get(sid, "MS"))
        vals = 100 + rng.normal(0, 1, len(idx))
        if sid == "ICSA":
            vals = 220000 + rng.normal(0, 5000, len(idx))
            vals[-6:] = 400000                                  # a fresh jump in layoffs
        if sid == "T10Y3M":
            vals[-1] = 50.0                                     # low is the stressed end
        fixed = {"WALCL": 7.0e6, "WTREGEN": 1.0e6, "RRPONTSYD": 100.0}
        return _csv(sid, idx, np.full(len(idx), fixed[sid]) if sid in fixed else vals)
    fetch.asked = asked
    return fetch


def test_the_economy_rows_follow_the_rule_of_the_board(tmp_path):
    rows = {r["key"]: r for r in macro.board(tmp_path, fetch=_fred(), log=lambda *_: None)}
    assert len(rows) == len(macro.MEASURES) and {r["group"] for r in rows.values()} == {"Economy"}
    claims = rows["macro_claims"]
    assert claims["zone"] == "extreme" and claims["value"] == 400 and claims["series"] == "ICSA"
    assert claims["says"].endswith(f"since {date.today().year - macro.YEARS}.")
    assert rows["macro_curve"]["zone"] == "extreme"


def test_a_series_that_fails_leaves_the_others(tmp_path):
    good = _fred()

    def fetch(sid):
        if sid == "NFCI":
            raise OSError("down")
        return good(sid)
    keys = {r["key"] for r in macro.board(tmp_path, fetch=fetch, log=lambda *_: None)}
    assert "macro_nfci" not in keys and len(keys) == len(macro.MEASURES) - 1


def test_claude_reads_only_the_economy_rows_here(tmp_path):
    (tmp_path / "indicators").mkdir()
    base = dict(value=1.0, unit="%", zone="extreme", tone="danger", says="Higher than 99% of the values since 2016.")
    (tmp_path / "indicators" / "doc.json").write_text(json.dumps(dict(rows=[
        dict(base, name="VIX", group="Volatility"), dict(base, name="Jobless claims", group="Economy")])))
    lines = macro.summary_lines(tmp_path)
    assert len(lines) == 2 and lines[1].startswith("Jobless claims: 1.0%, extreme.")


def test_lookup_by_plain_name_and_net_liquidity(tmp_path):
    f = _fred()
    r = macro.lookup(tmp_path, "permits", 5, fetch=f)
    assert r["series"] == "PERMIT" and r["frequency"] == "monthly" and r["changes"]["12m"] and len(r["recent"]) <= 36
    macro.lookup(tmp_path, "PERMIT", 5, fetch=f)
    assert f.asked.count("PERMIT") == 1                         # one request per series and day
    nl = macro.lookup(tmp_path, "net liquidity", 2, fetch=f)
    assert abs(nl["last"] - 5.9) < 0.01                         # 7.0T - 1.0T - 0.1T


def test_an_unknown_series_is_an_error(tmp_path):
    with pytest.raises(ValueError, match="no series"):
        macro.lookup(tmp_path, "NOPE", 5, fetch=lambda sid: "<html>")


def test_claude_has_the_tool():
    assert any(t["name"] == "get_macro" for t in agent.TOOLS) and "get_macro" in agent.HANDLERS
