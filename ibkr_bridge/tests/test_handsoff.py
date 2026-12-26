from ibkr_bridge import handsoff, sysctl


class _Store:
    def __init__(self, rows):
        self.rows = rows

    def list(self, statuses=None, limit=0):
        return [{"intent": r} for r in self.rows]


def test_symbol_hands_off_blocks_rule_exits_not_emergencies(tmp_path):
    handsoff.set_symbol(tmp_path, "CAT", True)
    sell = {"account": "live", "type": "stock_sell", "symbol": "CAT", "meta": {"rule": "swing_exit"}}
    assert handsoff.violation(tmp_path, sell).startswith("hands off:")
    stop = {"account": "live", "type": "stock_stop", "symbol": "CAT", "meta": {"rule": "stop_check"}}
    assert handsoff.violation(tmp_path, stop)
    for rule in ("crash", "stop_gap", "night_stop", "ext_emergency", "sell_now"):
        assert handsoff.violation(tmp_path, dict(sell, meta={"rule": rule})) is None
    assert handsoff.violation(tmp_path, dict(sell, meta={"asked": True})) is None
    assert handsoff.violation(tmp_path, dict(sell, symbol="MSFT")) is None
    assert handsoff.violation(tmp_path, dict(sell, account="paper")) is None
    handsoff.set_symbol(tmp_path, "CAT", False)
    assert handsoff.violation(tmp_path, sell) is None


def test_mine_covers_only_positions_the_owner_opened(tmp_path):
    store = _Store([
        {"account": "live", "type": "stock_buy", "symbol": "KO", "meta": {"strategy": "swingdesk"}},
        {"account": "live", "type": "stock_buy", "symbol": "LIN", "meta": {"asked": True, "strategy": "ask"}},
    ])
    handsoff.set_mine(tmp_path, True)
    assert handsoff.active(tmp_path, "NEM", store)          # bought in the IBKR app
    assert handsoff.active(tmp_path, "LIN", store)          # the owner's ask in chat
    assert handsoff.active(tmp_path, "KO", store) is None    # the system's own trade
    assert "hands off" in str(handsoff.violation(
        tmp_path, {"account": "live", "type": "stock_sell", "symbol": "NEM", "meta": {"rule": "guard"}}, store))


def test_module_switch_and_controls_doc(tmp_path):
    assert sysctl.module_on(tmp_path, "stop_check")
    try:
        sysctl.set_switch(tmp_path, "stop_check", False, "claude (agentic)")
        raise AssertionError("protection modules need the owner's word")
    except ValueError:
        pass
    sysctl.apply_request(tmp_path, {"what": "switch", "key": "stop_check", "on": False}, by="Owner (app)")
    assert not sysctl.module_on(tmp_path, "stop_check")
    sysctl.apply_request(tmp_path, {"what": "handsoff", "symbol": "CAT", "on": True})
    d = sysctl.controls_doc(tmp_path)
    m = {r["key"]: r for r in d["modules"]}
    assert m["stop_check"]["on"] is False and m["stop_check"]["by"] == "Owner"
    assert m["crash"]["emergency"] is True and m["fixer"]["on"] is True
    sysctl.apply_request(tmp_path, {"what": "switch", "key": "stop_check", "on": True}, by="Owner (app)")
    assert sysctl.module_on(tmp_path, "stop_check")


def test_app_control_request_is_processed(tmp_path):
    import json as _json
    from types import SimpleNamespace
    from ibkr_bridge import live

    class R:
        def __init__(self):
            self.done, self.docs = [], {}

        def requests_pending(self):
            return [dict(id="r1", kind="control", symbol="JNJ", amount_usd=1,
                         note=_json.dumps({"what": "handsoff", "symbol": "JNJ", "on": True}))]

        def request_done(self, rid, status, msg, pid):
            self.done.append((rid, status, msg))

        def publish(self, kind, doc):
            self.docs[kind] = doc

    bridge = SimpleNamespace(cfg=SimpleNamespace(state_path=tmp_path, live=SimpleNamespace(strategies=["claude"])),
                             store=None)
    r = R()
    out = live.process_requests(bridge, r, only=live.URGENT_KINDS)
    assert out == [("r1", "control")] and r.done[0][1] == "done"
    assert handsoff.active(tmp_path, "JNJ")
    assert "controls" in r.docs and r.docs["controls"]["strategies"][0]["key"] == "claude"


def test_the_controls_page_owner_flag_reads_the_real_fills(tmp_path):
    import json
    from ibkr_bridge.store import Store
    st = Store(tmp_path / "b.db")
    p = st.add(dict(type="stock_buy", symbol="GOOGL", qty=10, limit=100.0, account="live", meta={"strategy": "claude"}), [])
    st.set_status(p["id"], "filled", "x")
    (tmp_path / "ibkr_live_snapshot.json").write_text(json.dumps({"all_positions": [{"symbol": "GOOGL", "qty": 15}]}))
    (tmp_path / "journal").mkdir()
    (tmp_path / "journal" / "fills.json").write_text(json.dumps({
        "a": dict(id="a", acct="U1", book="real", t="2026-12-10T15:00:00+00:00", sec="STK", sym="GOOGL", side="BOT",
                  qty=10, px=100.0, ref=p["id"]),
        "b": dict(id="b", acct="U1", book="real", t="2026-12-11T15:00:00+00:00", sec="STK", sym="GOOGL", side="BOT",
                  qty=5, px=95.0, ref=None)}))                                       # the owner added in the IBKR app
    handsoff._FILLS.clear()
    d = sysctl.controls_doc(tmp_path, store=st)
    row = next(r for r in d["handsOff"]["holdings"] if r["symbol"] == "GOOGL")
    assert row["yours"] is True                                                       # the owner's add makes it theirs
