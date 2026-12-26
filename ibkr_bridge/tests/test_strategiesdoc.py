"""The Strategies page lists what exists, with its switch and its record."""
import json
from types import SimpleNamespace as NS

from ibkr_bridge import strategiesdoc as sd
from ibkr_bridge import sysctl


def test_every_strategy_and_protection_is_listed_once_in_a_known_group(tmp_path):
    doc = sd.build(tmp_path)
    keys = [r["key"] for r in doc["strategies"]]
    assert set(sd.INFO) <= set(keys) and len(keys) == len(set(keys))
    assert {k for k, v in sysctl.MODULES.items() if v["group"] == "protect"} <= set(keys)
    assert {r["group"] for r in doc["strategies"]} <= {g["key"] for g in doc["groups"]}
    assert all(r["title"] and r["what"] for r in doc["strategies"])


def test_a_row_carries_its_switch_and_its_real_record(tmp_path):
    (tmp_path / "evidence").mkdir()
    (tmp_path / "evidence" / "doc.json").write_text(json.dumps(dict(realStrategies=[
        dict(key="swingdesk", label="x", closed=3, open=1, winRate=0.67, pnl=120.0, openPnl=10.0, avgR=0.4)])))
    sysctl.set_switch(tmp_path, "swingdesk", False, by="Owner (app)")
    cfg = NS(live=NS(strategies=("swingdesk", "claude")))
    r = {x["key"]: x for x in sd.build(tmp_path, cfg=cfg)["strategies"]}["swingdesk"]
    assert r["real"]["closed"] == 3 and r["status"].startswith("Off") and not r["on"]
    assert "paper" not in r
