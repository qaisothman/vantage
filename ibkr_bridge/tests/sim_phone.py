"""One simulated day driven over HTTP like the iPhone app does it: python -m ibkr_bridge.tests.sim_phone stop|gap"""
import json
import re
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

from ibkr_bridge.sim import app
from ibkr_bridge.sim.run import CASH

ROOT = Path(__file__).resolve().parents[2]
APP = ROOT / "Vantage"
SWITCH = dict(what="switch", key="desk", on=False)


def reads() -> set[str]:
    """The documents that the app's screens ask for."""
    return {kind for f in APP.rglob("*.swift")
            for kind in re.findall(r'"kind", value: "(\w+)"', f.read_text())}


class Phone:
    """Asks the way the app does, over HTTP."""

    def __init__(self):
        self.run = subprocess.Popen([sys.executable, "-c", "import signal\nfrom ibkr_bridge.sim import app, run\n"
                                     "signal.signal(signal.SIGINT, signal.default_int_handler)\n"
                                     "run.PACE_S, app.PORT = 0.02, 0\nrun.main(app=True)"],
                                    cwd=ROOT, text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        self.said = ""
        while not (ready := re.search(r"Ready on port (\d+)", self.said)):
            line = self.run.stdout.readline()
            assert line, self.said
            self.said += line
        self.port = ready[1]

    def ask(self, path, body=None, key=app.KEY):
        r = urllib.request.Request(f"http://127.0.0.1:{self.port}/rest/v1/{path}", headers={"apikey": key},
                                   data=None if body is None else json.dumps(body).encode())
        with urllib.request.urlopen(r, timeout=30) as answer:
            return json.loads(answer.read() or b"null")

    def until(self, path, ok, body=None):
        end = time.monotonic() + 60
        while time.monotonic() < end:
            if ok(got := self.ask(path, body)):
                return got
            time.sleep(0.05)
        raise AssertionError(f"{path}: {got}")

    def approve(self):
        (order,) = self.until("bridge_proposals?status=eq.proposed", lambda rows: rows)
        try:
            self.ask("rpc/decide_proposal", dict(p_id=order["id"], p_decision="approve", p_version="another"))
            raise AssertionError("an approval for another version was accepted")
        except urllib.error.HTTPError as e:
            assert e.code == 400 and b"changed after you opened it" in e.read()
        self.ask("rpc/decide_proposal", dict(p_id=order["id"], p_decision="approve", p_version=order["version"]))
        self.until(f"bridge_proposals?id=eq.{order['id']}", lambda rows: rows[0]["status"] == "filled")
        return order

    def move(self, how):
        self.until("rpc/simulation_status", lambda s: s["moves"], {})
        self.ask("rpc/simulation_move", dict(p_move=how))

    def result(self):
        self.until("rpc/simulation_status", lambda s: s["result"], {})
        status = self.ask("rpc/simulation_status", {})
        time.sleep(0.5)
        live = self.ask("bridge_docs?kind=eq.quotes")[0]["doc"]
        print("today", live["dayPnl"], "account", live["netLiq"], "closed", live["closed"])
        assert abs(live["dayPnl"] - (live["netLiq"] - CASH)) < 0.02, live       # the account started the day with cash only
        assert [c["key"] for c in live["closed"]] == ["MSFT"] and not live["dayMissing"], live
        self.run.send_signal(signal.SIGINT)                  # Ctrl-C
        self.said += self.run.stdout.read()
        return status["result"]


def main(move: str) -> None:
    phone = Phone()
    try:
        try:
            phone.ask("bridge_docs", key="other")
            raise AssertionError("a request without the key got an answer")
        except urllib.error.HTTPError as e:
            assert e.code == 401
        phone.until("bridge_proposals", lambda rows: rows)
        served = {r["kind"]: r["doc"] for r in phone.ask("bridge_docs")}
        assert not (reads() - set(served)), reads() - set(served)     # no app code = nothing to compare
        assert served["health"]["ok"], served["health"]["problems"]
        clock = phone.ask("rpc/simulation_status", {})["clock"]
        time.sleep(2)
        assert phone.ask("rpc/simulation_status", {})["clock"] == clock          # the day waits for the answer
        for kind, symbol, page in (("chain", "QQQ", "chains"), ("chain", "MSFT", None)):
            phone.ask("bridge_requests", dict(kind=kind, symbol=symbol, note=""))
            row = phone.until(f"bridge_requests?kind=eq.{kind}&symbol=eq.{symbol}", lambda r: r[0]["status"] != "pending")[0]
            assert row["status"] == ("done" if page else "error"), row
            assert not page or symbol in json.dumps(phone.ask(f"bridge_docs?kind=eq.{page}"))
        order = phone.approve()
        assert order["type"] == "stock_buy" and "SIMULATED" in " ".join(order["order_lines"]), order
        done = phone.ask("bridge_requests", dict(kind="control", symbol="CONTROL", note=json.dumps(SWITCH)))
        assert done is None
        (row,) = phone.until("bridge_requests?kind=eq.control", lambda rows: rows[0]["status"] != "pending")
        assert row["status"] == "done", row
        phone.move(move)
        if move == "gap":
            assert phone.approve()["type"] == "stock_sell"
        phone.result()
        assert "Stopped." in phone.said and phone.run.wait(20) == 0, phone.said
    finally:
        phone.run.kill()
        print(phone.said)


if __name__ == "__main__":
    main(sys.argv[1])
