"""The database functions, called by the server's own client. The first tests read the files; the rest need the database
that tools/db_test.sh builds in a container (it sets VANTAGE_TEST_DB to the container's name)."""
import io
import json
import os
import re
import subprocess
import tarfile
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

from ibkr_bridge import offbox
from ibkr_bridge import remote as rm
from ibkr_bridge.orderversion import order_version
from ibkr_bridge.tests.test_remote import BUY, env  # noqa: F401 — a fixture

ROOT = Path(__file__).resolve().parents[2]
FUNCTIONS = ROOT / "supabase" / "migrations" / "20261225000200_functions.sql"
TABLES = FUNCTIONS.with_name("20261225000100_tables.sql")
OWNER, STRANGER = ("00000000-0000-0000-0000-00000000000" + x for x in "ab")
SECRET, KEY = "s" * 40, "k" * 40

in_repo = pytest.mark.skipif(not FUNCTIONS.exists(), reason="the migrations live in the repo, not on the server")


def functions() -> dict[str, tuple[set, set]]:
    """-> {name: (all parameters, those without a default)}"""
    out = {}
    for name, params in re.findall(r"create function public\.(\w+)\((.*?)\)\s+returns", FUNCTIONS.read_text(), re.S):
        ps = [p.split() for p in params.split(",")]
        out[name] = {p[0] for p in ps}, {p[0] for p in ps if "default" not in p}
    return out


@in_repo
def test_each_call_of_the_server_has_a_function():
    known, seen = functions(), set()
    for f in sorted((ROOT / "ibkr_bridge").glob("*.py")):
        for name, body in re.findall(r'_rpc\("(\w+)", \{(.*?)\}\)', f.read_text(), re.S):
            sent = set(re.findall(r'"(p_\w+)":', body))
            assert name in known, f"{f.name}: {name}"
            assert known[name][1] <= sent <= known[name][0], f"{f.name}: {name}"
            seen.add(name)
    assert {"bridge_sync", "bridge_decisions", "bridge_backup_put", "bridge_sleeve_targets"} <= seen


@in_repo
def test_each_call_of_the_app_has_a_function():
    called = set()
    for folder in ("Vantage", "VantageWidgets", "supabase/functions"):
        for f in (ROOT / folder).rglob("*"):
            if f.suffix in (".swift", ".ts"):
                called |= set(re.findall(r'(?:\.rpc\("|rest/v1/rpc/)(\w+)', f.read_text()))
    assert "decide_proposal" in called
    assert {c for c in called if not c.startswith("simulation_")} <= set(functions())


@in_repo
def test_the_app_reads_only_tables_and_columns_that_exist():
    tables = {}
    for name, body in re.findall(r"create table public\.(\w+) \((.*?)\n\);", TABLES.read_text(), re.S):
        tables[name] = set(re.findall(r"^  (\w+) +\w", body, re.M))
    reads = 0
    for f in (ROOT / "Vantage").rglob("*.swift"):
        for name, chain in re.findall(r'\.from\("(\w+)"\)((?:\s*\.\w+\((?:[^()]|\([^()]*\))*\))*)', f.read_text()):
            assert name in tables, f"{f.name}: {name}"
            asked = [c for cols in re.findall(r'\.select\("([^"]*)"', chain) for c in cols.split(",")]
            asked += re.findall(r'\.(?:eq|neq|gt|gte|lt|lte|in|order|like)\("(\w+)"', chain)
            assert set(asked) <= tables[name], f"{f.name}: {name} {set(asked) - tables[name]}"
            reads += 1
    assert reads > 50


# ---------------------------------------------------------------- with the database
BOX = os.environ.get("VANTAGE_TEST_DB")
needs_db = pytest.mark.skipif(not BOX, reason="run tools/db_test.sh")
TEXT = {"bridge_request_image", "bridge_backup_get"}


def sql(statement: str, role: str = "postgres", uid: str = "") -> str:
    who = (f"set role {role}; set request.jwt.claims = '{json.dumps({'sub': uid} if uid else {})}'; "
           f"set request.jwt.claim.sub = '{uid}'; ")
    r = subprocess.run(["docker", "exec", "-i", BOX, "psql", "-h", "127.0.0.1", "-U", "postgres", "-XqAt", "-v", "ON_ERROR_STOP=1"],
                       input=who + statement, capture_output=True, text=True)
    if r.returncode:
        raise ValueError(r.stderr)
    return r.stdout.strip()


def literal(v) -> str:
    if isinstance(v, list) and v and all(isinstance(x, str) for x in v):
        return "array[" + ", ".join(f"$t${x}$t$" for x in v) + "]"
    if isinstance(v, (dict, list)):
        return f"$j${json.dumps(v, default=str)}$j$::jsonb"
    return "null" if v is None else str(v).lower() if isinstance(v, (bool, int, float)) else f"$t${v}$t$"


class Database(rm.Remote):
    """The real client; its requests go to the test database, with the rights of the publishable key."""

    def __init__(self):
        super().__init__("", "", SECRET)

    def _rpc(self, fn, body):
        out = sql(f"select public.{fn}({', '.join(f'{k} => {literal(v)}' for k, v in body.items())});", "anon")
        return out if fn in TEXT else json.loads(out) if out else None


def tap(pid, decision, version=None, qty=None, uid=OWNER):
    sql(f"select public.decide_proposal(p_id => '{pid}', p_decision => '{decision}', p_qty => {literal(qty)}, "
        f"p_version => {literal(version)});", "authenticated", uid)


@pytest.fixture
def db():
    sql("delete from auth.users; delete from realtime.sent;"
        f"insert into auth.users (id, email) values ('{OWNER}', 'owner@example.com'), ('{STRANGER}', 'stranger@example.com');"
        f"select private.set_bridge_secret('Owner@example.com', '{SECRET}');")
    return Database()


@needs_db
def test_an_order_from_the_server_to_the_tap_and_back(env, db):  # noqa: F811
    b, broker, _ = env
    now = datetime.now(timezone.utc)
    p = b.propose(dict(BUY, account="paper"), now=now)
    b.store.set_expiry(p["id"], now + timedelta(days=5))
    pid, v = p["id"], order_version(p["intent"])
    rm.push(b, db, now)
    assert sql(f"select version from bridge_proposals where id = '{pid}'") == v
    for bad, why in ((dict(version="another"), "changed after you opened it"), (dict(), "look at this order first"),
                     (dict(version=v, uid=STRANGER), "no such order")):
        with pytest.raises(ValueError, match=why):
            tap(pid, "approve", **bad)
    assert db.decisions() == [] and sql("select count(*) from realtime.sent") == "0"

    tap(pid, "approve", v)
    assert sql("select topic || ' ' || event || ' ' || private from realtime.sent") == "vantage-wake wake false"
    b.store.set_intent(pid, dict(p["intent"], limit=485.0), now)           # it changes before the server reads the tap
    assert rm.process(b, db, now) == [(pid, "proposed")] and not broker.orders and db.decisions() == []
    assert sql("select title from trade_notifications") == "MSFT order not sent"

    seen = sql(f"select version from bridge_proposals where id = '{pid}'")
    assert seen != v
    tap(pid, "approve", seen, qty=4)
    (d,) = db.decisions()
    assert (d["decided_qty"], d["decided_version"]) == (4, seen)
    tap(pid, "reject")                                                     # changed their mind: this one counts
    db.ack(pid, "proposed", "an answer to the first tap")
    assert [x["decision"] for x in db.decisions()] == ["reject"]
    assert rm.process(b, db, now) == [(pid, "rejected")] and db.decisions() == []
    with pytest.raises(ValueError, match="already rejected"):
        tap(pid, "approve", seen)


def real_order(pid, symbol="MSFT", status="proposed", kind="stock_buy", **meta):
    now = datetime.now(timezone.utc)
    return dict(id=pid, created_at=now, expires_at=now + timedelta(hours=2), status=status, type=kind, symbol=symbol,
                order_lines=[f"BUY 5 {symbol}", "STP 470"], rationale="r", message=None, source="s", version="v1",
                intent=dict(account="live", meta=meta))


@needs_db
def test_new_real_orders_ring_once(db):
    db.sync([real_order("a"), real_order("desk", desk_pending=True), dict(real_order("q"), quiet=True)])
    db.sync([real_order("a")])
    n = json.loads(sql("select jsonb_agg(jsonb_build_object('title', title, 'silent', silent, 'action', action)) from trade_notifications"))
    assert [x["title"] for x in n] == ["Real: 1 order to approve (MSFT)"] and not n[0]["silent"]
    assert n[0]["action"]["id"] == "a" and n[0]["action"]["version"] == "v1"
    db.sync([real_order("b", "AAPL")])                                     # within 20 minutes: in the inbox, without a ring
    assert sql("select silent from trade_notifications where ticker = 'AAPL'") == "t"


@needs_db
def test_a_widget_shows_a_summary_and_can_only_skip(db):
    assert sql(f"select public.widget_key_set('{KEY}');", "authenticated", OWNER) == "t"
    db.publish("widget", dict(asOf="now", state="GO", netLiq=1000.5, dayPnl=-2, session=dict(open=True, label="Open"),
                              action=dict(title="All set"), plan=[dict(symbol="SPY")]))
    db.sync([real_order("a"), real_order("sent", "AAPL", status="submitted"), real_order("desk", desk_pending=True)])
    s = db._rpc("widget_summary", dict(p_key=KEY))
    assert (s["state"], s["netLiq"], s["session"], s["waiting"]) == ("GO", 1000.5, "regular", 1)
    assert s["orders"] == [dict(id="a", symbol="MSFT", line="BUY 5 MSFT")] and s["todo"]["action"]["title"] == "All set"
    with pytest.raises(ValueError, match="does not wait"):
        db._rpc("widget_skip", dict(p_key=KEY, p_id="sent"))
    db._rpc("widget_skip", dict(p_key=KEY, p_id="a"))
    assert [(d["id"], d["decision"]) for d in db.decisions()] == [("a", "reject")]
    assert db._rpc("widget_summary", dict(p_key=KEY))["waiting"] == 0


@needs_db
def test_a_button_and_its_answer(db):
    sql("insert into public.bridge_requests (kind, symbol, amount_usd, note, image) values ('ask', 'MSFT', 0, 'why?', 'aGk=');",
        "authenticated", OWNER)
    (r,) = db.requests_pending()
    assert (r["kind"], r["note"], r["has_image"]) == ("ask", "why?", True) and db.request_image(r["id"]) == "aGk="
    datetime.fromisoformat(r["created_at"])
    db.request_done(r["id"], "done", "because", None)
    assert db.requests_pending() == [] and db.request_image(r["id"]) == ""
    assert sql("select status || ' ' || message from public.bridge_requests;", "authenticated", OWNER) == "done because"


@needs_db
def test_pages_alerts_and_notes(db):
    db.publish("account", dict(a=1))
    db.publish("account", dict(a=2))
    assert db.docs_get(["account", "none"]) == dict(account=dict(a=2))
    assert set(db._rpc("bridge_docs_ages", dict(p_secret=SECRET))) == {"account"}
    db.alert("Stop hit", "body", "MSFT", kind="exits", book="real", push=True, action=dict(category="HOLDING"))
    db.alert("Paper fill", "body", book="paper")
    db.alert("Quiet", "body", push=False)
    assert sql("select string_agg(title || ' ' || silent, ',' order by created_at) from trade_notifications") == \
        "Stop hit false,Paper fill true,Quiet true"
    db.review_save("a", "ok", "one")
    db.review_save("a", "careful", "two")
    assert sql("select verdict || ' ' || note from bridge_reviews") == "careful two"
    db.intel_add(dict(kind="company", title="With a source", source="Reuters", url="https://example.com", tickers=["MSFT"],
                      direction="bullish", expires="2999-01-01"))
    db.intel_add(dict(title="Without one", verified=True, expires="soon"))
    db.intel_add(dict(title="Over", expires="2020-01-01"))
    assert {n["title"]: n["verified"] for n in db.intel_recent()} == {"With a source": True, "Without one": False}


@needs_db
def test_the_split_of_the_account(db):
    assert db.sleeve_targets() is None
    assert db.sleeve_targets_set(dict(long=60, cash=40)) == db.sleeve_targets() == dict(long=0.6, cash=0.4)


@needs_db
def test_the_records_and_the_backup(db, tmp_path, monkeypatch):
    row = dict(rowid=7, at=datetime.now(timezone.utc), pid="a", kind="submitted", symbol="MSFT", detail=dict(x=1))
    d = dict(id="0123456789ab", at=datetime.now(timezone.utc), role="review", verdict="ok", refs=["a"], other="ignored")
    for _ in range(2):                                                     # sent twice is stored once
        db._rpc("bridge_audit_add", dict(p_secret=SECRET, p_rows=[row]))
        db._rpc("bridge_claude_decisions_add", dict(p_secret=SECRET, p_rows=[d]))
    assert sql("select (select count(*) from audit_events) || ' ' || (select count(*) from claude_decisions)") == "1 1"

    packed = io.BytesIO()
    with tarfile.open(fileobj=packed, mode="w:gz") as t:
        t.addfile(tarfile.TarInfo("rules.json"), io.BytesIO())
    data = packed.getvalue()
    monkeypatch.setattr(offbox, "CHUNK", 50)                               # several parts
    for back in (8, 1, 0):
        offbox.upload(db, data, date(2026, 12, 25) - timedelta(days=back))
    assert [r["day"] for r in offbox.listing(db)] == ["2026-12-25", "2026-12-24"]
    out = tmp_path / "back.tar.gz"
    offbox.restore(db, "2026-12-25", out)
    assert out.read_bytes() == data


@needs_db
def test_the_lock_screen_tokens(db):
    sql("insert into public.live_activity_tokens (token, symbol) values ('t1', 'MSFT');", "authenticated", OWNER)
    assert db._rpc("bridge_live_activity_tokens", dict(p_secret=SECRET)) == [dict(token="t1", symbol="MSFT")]
    db._rpc("bridge_live_activity_drop", dict(p_secret=SECRET, p_token="t1"))
    assert db._rpc("bridge_live_activity_tokens", dict(p_secret=SECRET)) == []


@needs_db
def test_a_new_secret_replaces_the_old_one(db):
    sql(f"select private.set_bridge_secret('owner@example.com', '{'n' * 40}');")
    with pytest.raises(ValueError, match="bad secret"):
        db.decisions()


@needs_db
def test_a_message_rings_the_phone(db):
    db.alert("Before the setup", "body")
    with pytest.raises(ValueError, match="not a secret key"):
        sql("select private.set_push('https://project.test/', 'sb_publishable_x');")
    for key in ("sb_secret_old", "sb_secret_new"):                         # the second one replaces the first
        sql(f"select private.set_push('https://project.test/', '{key}');")
    # what pg_net is asked to send, seen before the transaction ends and its worker takes it
    seen = sql(f"""begin;
        insert into trade_notifications (user_id, ticker, notification_type, title, body, silent) values
          ('{OWNER}', 'A', 't', 'Stop hit', 'secret text', false), ('{OWNER}', 'A', 't', 'Quiet', 'b', true);
        insert into trade_notifications (user_id, ticker, notification_type, title, body) values ('{OWNER}', 'A', 't', 'Stop hit', 'again');
        select jsonb_agg(jsonb_build_object('url', url, 'key', headers->>'apikey', 'body', convert_from(body, 'UTF8')::jsonb,
                         'id', (select id from trade_notifications where body = 'secret text'))) from net.http_request_queue;
        rollback;""")
    (r,) = json.loads(seen)
    assert (r["url"], r["key"]) == ("https://project.test/functions/v1/push-notification", "sb_secret_new")
    assert r["body"] == {"id": r["id"]}
    assert sql("select count(*) from trade_notifications") == "1"          # the first one is in the inbox
    sql("delete from vault.secrets;")


@needs_db
def test_the_push_function_can_read_what_it_needs(db):
    sql("select title, body, action, silent, user_id from trade_notifications; select token from device_tokens where user_id is null;"
        "delete from device_tokens where token = 'none';", "service_role")
    for refused in ("select * from bridge_proposals", "update trade_notifications set title = 'x'", "select * from bridge_docs"):
        with pytest.raises(ValueError, match="permission denied"):
            sql(refused, "service_role")
