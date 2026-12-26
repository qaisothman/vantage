"""python -m ibkr_bridge sim, started the way a reader starts it. Each run is its own process, without the test stubs."""
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from ibkr_bridge.sim import claude
from ibkr_bridge.sim.run import CASH
from ibkr_bridge.strategy.rules import shares

ROOT = Path(__file__).resolve().parents[2]
RUNS = {                                                  # name -> (arguments, what the reader types)
    "stop": (["stop", "--yes"], ""), "gap": (["gap", "--yes"], ""), "no": (["no", "--yes"], ""),
    "typed": (["stop"], "maybe\nn\n"), "keeps": (["gap"], "y\nn\n"), "silent": (["stop"], "")}


@pytest.fixture(scope="module")
def runs(tmp_path_factory):
    """All runs at once. The settings folder holds files that can't be read: a run that opens them fails."""
    own = tmp_path_factory.mktemp("settings")
    for name in ("ibkr.json", "remote.json"):
        (own / name).write_text("not JSON")
    env = {**os.environ, "HOME": str(own), "VANTAGE_STATE": str(own), "TZ": "Asia/Tokyo"}
    env.pop("ANTHROPIC_API_KEY", None)
    started = {}
    for name, (args, typed) in RUNS.items():
        p = subprocess.Popen([sys.executable, "-m", "ibkr_bridge", "sim", *args], cwd=ROOT, env=env, text=True,
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        p.stdin.write(typed)
        p.stdin.close()
        started[name] = p
    return {name: (p.stdout.read(), p.wait()) for name, p in started.items()}


def bought(out: str) -> int:
    """The number of shares: the strategy's risk for this account, from the limit and the stop of the order."""
    qty, limit, stop = re.search(r"BUY (\d+) MSFT LMT ([\d.]+).*?SELL \1 MSFT STP ([\d.]+)", out, re.S).groups()
    assert int(qty) == shares(CASH, float(limit), float(stop)) > 0
    return int(qty)


def test_the_stop_sells_when_the_price_falls_through_it(runs):
    out, code = runs["stop"]
    assert code == 0 and "Problem" not in out, out
    assert "SIMULATED" in out and "REAL MONEY" not in out
    n = bought(out)
    assert out.index("Send this order? [y/n] y") < out.index(f"bought {n} MSFT") < out.index(f"sold {n} MSFT")
    assert out.count("Send this order?") == 1 and "Result: the stop sold the shares." in out


def test_after_a_jump_past_the_stop_the_sale_waits_for_an_approval(runs):
    out, code = runs["gap"]
    assert code == 0 and "Problem" not in out, out
    n = bought(out)
    parts = [f"bought {n} MSFT", "Stop fired on MSFT", "Send this order?", "SELL STP LMT order cancelled", f"sold {n} MSFT",
             "Result: the sale you approved closed the position."]
    at = [out.index(parts[0])]
    for part in parts[1:]:
        at.append(out.index(part, at[-1]))
    assert out.count("Send this order?") == 2


def test_a_refused_order_never_reaches_ibkr(runs):
    for name in ("no", "typed"):
        out, code = runs[name]
        assert code == 0 and "Problem" not in out, out
        assert "order refused by you" in out and "IBKR      " not in out and "Result: no order was sent." in out
    assert runs["typed"][0].count("Send this order?") == 2           # "maybe" is not an answer


def test_a_refused_sale_leaves_the_position(runs):
    out, code = runs["keeps"]
    assert code == 0 and " sold " not in out and f"Result: you still hold {bought(out)} shares." in out, out


def test_without_an_answer_nothing_is_sent(runs):
    out, code = runs["silent"]
    assert code == 2 and "--yes" in out and "bought" not in out, out


def test_the_run_says_which_rules_had_no_data(runs):
    assert "The order rules had no data for:\n  the market status" in runs["stop"][0]


# ------------------------------------------------------------ the real model
def test_the_real_model_gets_the_note_and_no_web_search():
    sent = []
    claude.real(lambda body, key, timeout: sent.append((body, key)))(
        {"model": "m", "system": [{"type": "text", "text": "rules"}], "tools": [{"name": "web_search"}]}, "k")
    body, key = sent[0]
    assert "tools" not in body and [b["text"] for b in body["system"]] == ["rules", claude.NOTE] and key == "k"


def test_a_plan_from_the_real_model_follows_the_same_path(tmp_path):
    """The connection is replaced by a function that answers for the model."""
    code = """
import json, os, socket
os.environ["ANTHROPIC_API_KEY"] = "test-key"
socket.getaddrinfo = lambda *a, **k: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.0.2.10", 443))]
from ibkr_bridge import ai
from ibkr_bridge.sim import claude, run
def model(body, key, timeout=240):
    assert key == "test-key" and claude.NOTE in body["system"][-1]["text"] and '"MSFT"' in body["messages"][0]["content"]
    return claude.scripted(body, key)
ai._post = model
print(run.in_terminal("stop", lambda lines: True, real_claude=True)[:2])
"""
    p = subprocess.run([sys.executable, "-c", code], cwd=ROOT, text=True, capture_output=True)
    assert "('the stop sold the shares', [])" in p.stdout and "(scripted)" not in p.stdout, p.stdout + p.stderr


def test_the_real_model_needs_a_key():
    env = {k: v for k, v in os.environ.items() if k != "ANTHROPIC_API_KEY"}
    p = subprocess.run([sys.executable, "-m", "ibkr_bridge", "sim", "--claude"], cwd=ROOT, env=env, text=True,
                       capture_output=True)
    assert p.returncode == 2 and "ANTHROPIC_API_KEY" in p.stdout
