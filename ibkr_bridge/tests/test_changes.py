"""Claude can prepare a change in the owner's name. Only the owner's tap in the app makes it."""
import json
from datetime import datetime
from types import SimpleNamespace as NS

import pytest

from ibkr_bridge import agent, changes, chatops, control, handsoff, live, mind, rules, sysctl


@pytest.fixture
def chat(tmp_path):
    published = []
    sleeves = []
    remote = NS(publish=lambda kind, doc: published.append((kind, doc)), sleeve_targets_set=sleeves.append)
    c = agent.Ctx(NS(state_path=tmp_path), None, remote, "how is the market?")
    c.published, c.sleeves = published, sleeves
    return c


def tap(c, ok=True):
    """The app's request, through the code of the server that answers it."""
    done = []
    row = dict(id="r1", kind="control", note=json.dumps(dict(what="change", id=changes.waiting(c.state)[0]["id"], on=ok)))
    remote = NS(requests_pending=lambda: [row], request_done=lambda *a: done.append(a), publish=c.remote.publish,
                sleeve_targets_set=c.remote.sleeve_targets_set)
    live.process_requests(NS(cfg=NS(state_path=c.state), store=None), remote)
    return done[-1][1:3]


NEW_NAMES = sysctl.LIMITS["newNames"]["default"]


# tool, what Claude sends, before, how to read the state, the state before and after the tap
CASES = {
    "protection off": ("set_switch", dict(part="stop_chaser", on=False, why="x", owner_word=True), None,
                       lambda s: sysctl.module_on(s, "stop_chaser"), True, False),
    "owner's switch back on": ("set_switch", dict(part="swingdesk", on=True, why="x", owner_word=True),
                               lambda s: sysctl.set_switch(s, "swingdesk", False, "Owner (app)"),
                               lambda s: sysctl.part_off(s, "swingdesk"), True, False),
    "a higher limit": ("set_limit", dict(name="newNames", value=8, why="x", owner_word=True), None,
                       lambda s: sysctl.limit(s, "newNames"), NEW_NAMES, 8),
    "a rule": ("remember_rule", dict(text="Never hold over a Fed day"), None,
               lambda s: "Fed day" in rules.block(s), False, True),
    "a rule less": ("forget_rule", {}, None, lambda s: len(rules.load(s)), 1, 0),
    "targets": ("set_targets", dict(long=40, swing=30, income=10, options=0, cash=20), None,
                lambda s: (s / "sleeve_targets.json").exists(), False, True),
    "hands off": ("hands_off", dict(symbol="ko", on=True), None,
                  lambda s: bool(handsoff.symbol_off(s, "KO")), False, True),
    "buys again": ("set_controls", dict(action="resume"),
                   lambda s: control.set_pause(s, "live", True, datetime.now()),
                   lambda s: bool(control.load(s)["live"]), True, False),
}


@pytest.mark.parametrize("name", CASES)
def test_nothing_changes_before_the_tap(chat, name):
    tool, args, before, read, was, then = CASES[name]
    if name == "a rule less":
        args = dict(id=rules.add(chat.state, "Never buy banks")["id"])
    if before:
        before(chat.state)
    out = agent.execute(chat, tool, args)
    assert out.get("waits"), out
    assert read(chat.state) == was and chat.actions[-1].startswith("WAITS FOR YOUR OK: ")
    kind, doc = chat.published[-1]
    assert kind == "controls" and [w["text"] for w in doc["waiting"]] == [changes.waiting(chat.state)[0]["text"]]
    assert tap(chat)[0] == "done"
    assert read(chat.state) == then and changes.waiting(chat.state) == []


def test_a_no_changes_nothing(chat):
    agent.execute(chat, "set_limit", dict(name="newNames", value=8, why="x"))
    assert tap(chat, ok=False) == (
        "done", f"Not changed: Raise new system positions a week on real money from {NEW_NAMES} to 8")
    assert sysctl.limit(chat.state, "newNames") == NEW_NAMES and changes.waiting(chat.state) == []


@pytest.mark.parametrize("name", sorted(CASES.keys() - {"a rule less"}))
def test_a_job_can_not_even_prepare_one(chat, name):
    tool, args, before, read, was, _ = CASES[name]
    if before:
        before(chat.state)
    chat.job = "agentic"
    assert "error" in agent.execute(chat, tool, args)
    assert read(chat.state) == was and changes.waiting(chat.state) == []


def test_what_lowers_risk_happens_at_once(chat):
    assert "OFF" in agent.execute(chat, "set_switch", dict(part="swingdesk", on=False, why="x", owner_word=True))["result"]
    agent.execute(chat, "set_limit", dict(name="newNames", value=2, why="x"))
    agent.execute(chat, "set_controls", dict(action="pause"))
    assert sysctl.part_off(chat.state, "swingdesk") and sysctl.limit(chat.state, "newNames") == 2
    assert control.load(chat.state)["live"] and changes.waiting(chat.state) == []


def test_the_same_change_is_listed_once_and_goes_after_a_week(chat):
    for _ in range(2):
        agent.execute(chat, "remember_rule", dict(text="Never buy banks"))
    path = chat.state / "ai" / "changes.json"
    row, = json.loads(path.read_text())
    path.write_text(json.dumps([dict(row, until="2026-01-01")]))
    assert changes.waiting(chat.state) == []
    with pytest.raises(ValueError, match="not waiting"):
        changes.answer(chat.state, row["id"], True)
    assert rules.load(chat.state) == []


def test_a_change_that_fails_stays_and_the_app_gets_the_reason(chat):
    agent.execute(chat, "forget_rule", dict(id=rules.add(chat.state, "Never buy banks")["id"]))
    rules.remove(chat.state, rules.load(chat.state)[0]["id"])
    status, why = tap(chat)
    assert status == "error" and "no rule" in why and len(changes.waiting(chat.state)) == 1


# ---------------------------------------------------------------- stops
def order(kind, status, **extra):
    return dict(id="p1", status=status, intent=dict(type=kind, symbol="KO", qty=5, account="live", stop=60.0, **extra))


@pytest.mark.parametrize("p", [order("stock_stop", "submitted"), order("stock_buy", "filled")])
def test_a_stop_is_cancelled_only_after_the_tap(chat, p):
    chat.bridge = NS(store=NS(get=lambda _id: p))
    out = agent.execute(chat, "cancel_order", dict(id="p1", why="x"))
    assert out["waits"] and not (chat.state / "chat_actions.json").exists()
    assert changes.waiting(chat.state)[0]["text"] == "Cancel the protection at IBKR: stop 60 on 5 KO"
    changes.answer(chat.state, changes.waiting(chat.state)[0]["id"], True)
    queued, = json.loads((chat.state / "chat_actions.json").read_text())
    assert (queued["kind"], queued["id"], queued["tap"]) == ("cancel", "p1", True)


def test_a_buy_that_filled_while_its_cancel_waited_keeps_its_stop(chat):
    chatops.queue(chat.state, "cancel", "p1", why="x")
    bridge = NS(cfg=NS(state_path=chat.state), store=NS(get=lambda _id: order("stock_buy", "filled")),
                _with_broker=lambda *a, **k: pytest.fail("the stop was cancelled"))
    assert "takes your OK" in chatops.process(bridge)[0]


def test_a_stop_at_another_level_waits_for_the_tap_in_orders(chat, monkeypatch):
    seen = []
    monkeypatch.setattr("ibkr_bridge.ai.place_orders", lambda _b, orders, *a: seen.extend(orders) or ["STOP"])
    chat.bridge = NS()
    agent.execute(chat, "set_stop", dict(symbol="KO", qty=5, stop=50, replace=True, why="x"))
    assert seen[0]["meta_extra"]["needs_tap"] is True


def test_the_owners_view_of_the_market_waits_too(chat):
    agent.execute(chat, "update_thesis", dict(symbol="MARKET", lean="calm", owner_word=True))
    assert not mind.market(chat.state)
    tap(chat)
    assert mind.market(chat.state)["by"] == "Owner (app)"
