"""
Command line of the bridge: python -m ibkr_bridge COMMAND

Try it (no account, key or network needed)
  sim [stop|gap|no]           one order from plan to exit on made-up prices

Orders
  sync                        read account and positions, write the snapshot
  propose intent.json         risk-check and store an order (nothing is sent)
  list [--all] | show ID      the orders
  approve ID | reject ID      check again and send after a typed 'yes' | refuse
  status                      update fills and cancels of sent orders
  exits                       prepare closes for open options that hit an exit rule
  protect [--live]            rest exits at IBKR for bought options that have none
  stopaudit                   check every real position's stop
  pause | resume | close-all  paper|live|all: the kill switch
  remote push|once|watch      show orders in the app and act on the taps there

Claude
  swingdesk, scannow          the example strategy: look for plans, send them for a tap
  desk, round, agentic        decide waiting orders together, every holding, the alerts
  ai JOB                      review, brief, weekly, ask, preflight, ladder, status
  tradecheck SYM              check one trade idea
  mind, trace, replay, decide what Claude thinks, did, and would do

Pages of the app
  pulse, events, newsfeed, overnight, indicators, analysis, chain, lists, earnwatch
  scorecard, evidence, journal, sleeves, weekscore, nightly, stress

System
  protectd, stream, mcp       processes that keep running
  health, jobhealth, serverstatus, papercheck, caps, drill, offbox

--fake account.json runs any command against a made-up account.
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import sys
from contextlib import nullcontext
from datetime import datetime, timezone

from . import remote as rm
from . import trace
from .broker import FakeBroker, IBKRBroker, describe
from .config import Config, load_config
from .service import Bridge
from .store import ET, Store


def say(text) -> None:
    print(text, flush=True)


def _print_proposal(p: dict, verbose: bool = False):
    try:
        lines = describe(p["intent"]) if (p["status"] != "rejected" or verbose) else []
    except (KeyError, ValueError, TypeError):
        lines = []   # malformed intent: the rejection message already says why
    head = f"[{p['id']}] {p['status'].upper():9} {p['intent'].get('type', '?'):16} {p['intent'].get('symbol', '')}"
    print(head + (f"  — {p['message']}" if p["message"] else ""))
    for line in lines:
        print("     " + line)
    if verbose:
        print("     expires", p["expires_at"], "| created", p["created_at"])
        if p["intent"].get("rationale"):
            print("     why:", p["intent"]["rationale"])


def _confirm(lines, state) -> bool:
    print(f"\nAccount {state.account_id} ({'PAPER' if state.is_paper else 'LIVE'}) — "
          f"net liq ${state.net_liq:,.0f}, cash ${state.cash:,.0f}")
    print("About to send:")
    for line in lines:
        print("   ", line)
    return input("Type 'yes' to send: ").strip().lower() == "yes"


def _cases(cfg, a) -> None:
    """replay suite | compare: Claude's cases (trial_gate.py), in simulated accounts."""
    from . import trial_gate
    if a.action == "compare":
        return print("\n".join(trial_gate.compare(cfg, a.model, a.max_usd, log=say)))
    out = trial_gate.run(cfg, "release" if a.release else "change", a.only, a.max_usd, log=say)
    print(json.dumps(out, indent=1) if a.json else f"suite: {trial_gate.line(out)}")
    raise SystemExit(trial_gate.EXIT[out["status"]])


def _parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="ibkr_bridge", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config")
    ap.add_argument("--fake", help="path to a fake account JSON (dry run, no IBKR)")
    sub = ap.add_subparsers(dest="cmd", required=True, metavar="COMMAND", help=argparse.SUPPRESS)
    add = lambda name, text: sub.add_parser(name, description=text)

    p = add("sim", "One order from plan to exit on made-up prices: no account, key or network needed.")
    p.add_argument("ending", nargs="?", default="all", choices=["all", "stop", "gap", "no"])
    p.add_argument("--yes", action="store_true", help="answer the approval questions automatically")
    p.add_argument("--claude", action="store_true", help="the real Claude writes the plan (needs ANTHROPIC_API_KEY)")
    p.add_argument("--app", action="store_true", help="answer in the iPhone app, in the iPhone Simulator")
    p.add_argument("--brief", action="store_true", help=argparse.SUPPRESS)

    # ---- orders
    add("sync", "Read account and positions from IBKR and write the snapshot.")
    p = add("propose", "Risk-check and store an order. Nothing is sent.")
    p.add_argument("file", help="intent JSON file (object or list), or - for stdin")
    p = add("list", "The open orders.")
    p.add_argument("--all", action="store_true")
    p = add("show", "One order in full.")
    p.add_argument("id")
    p = add("approve", "Check the order again, show it, and send it after a typed 'yes'.")
    p.add_argument("id")
    p = add("reject", "Refuse an order.")
    p.add_argument("id")
    p.add_argument("--reason", default="rejected by Owner")
    add("status", "Update fills and cancels of sent orders.")
    add("exits", "Prepare closes for open options that hit an exit rule.")
    p = add("protect", "Rest exits at IBKR for bought options held without them.")
    p.add_argument("--live", action="store_true")
    p.add_argument("--dry", action="store_true")
    p = add("stopaudit", "Check every real position's stop against its size and volatility.")
    p.add_argument("--dry", action="store_true")
    for name in ("pause", "resume", "close-all"):
        p = add(name, "The kill switch: stop or allow new trades, or close everything. Exits keep running.")
        p.add_argument("scope", choices=["paper", "live", "all"])
    p = add("remote", "The app: push the orders once, do one full pass, or keep watching.")
    p.add_argument("action", choices=["push", "once", "watch"])

    # ---- Claude
    p = add("swingdesk", "The example strategy.")
    p.add_argument("action", choices=["run", "quick", "fire", "grade", "status"])
    p.add_argument("--slot", default="close")
    p.add_argument("--symbol", help="quick: the stock to look at")
    p.add_argument("--id", help="fire: the plan to make an order from")
    p = add("scannow", "Scan now from the app: one full run of the strategy, then answer the request.")
    p.add_argument("--rid")
    p = add("desk", "Decide the waiting orders together (desk.py).")
    p.add_argument("--dry", action="store_true")
    p = add("round", "Decide every holding (rounds.py).")
    p.add_argument("--slot", default="now")
    p.add_argument("--dry", action="store_true")
    p = add("agentic", "Claude acts on the waiting alerts and says what it did (agentic.py).")
    p.add_argument("--dry", action="store_true")
    p.add_argument("--gate", action="store_true", help="only print the gatekeeper's record (gate.py)")
    p = add("ai", "Claude's own jobs: review | brief am|pm | weekly | ask SYM [question] | preflight | ladder | status.")
    p.add_argument("job", choices=["review", "brief", "weekly", "ask", "preflight", "ladder", "status"])
    p.add_argument("args", nargs="*")
    p.add_argument("--rid", help="the app's request to answer")
    p.add_argument("--image", action="store_true", help="the request has pictures")
    p = add("tradecheck", "Check a trade idea for a hold time, or 'grade' the old checks.")
    p.add_argument("symbol", nargs="?", default="")
    p.add_argument("--horizon", default="swing")
    p.add_argument("--note", default="")
    p.add_argument("--rid")
    p.add_argument("--image", action="store_true")
    p = add("mind", "The thesis behind each position (mind.py).")
    p.add_argument("action", nargs="?", default="show", choices=["show", "backfill", "sync", "block"])
    p.add_argument("symbol", nargs="?")
    p = add("trace", "What Claude did for one order, or in one run (trace.py).")
    p.add_argument("id", nargs="?", help="an order or a trace; without it: the last runs")
    p = add("replay", "Recorded Claude calls (replay.py) and the cases (trial_gate.py).")
    p.add_argument("action", choices=["list", "run", "diff", "suite", "compare", "gate", "hash"])
    p.add_argument("--day", help="run / list: a New York date, YYYY-MM-DD")
    p.add_argument("--job", help="only this job (agentic, desk, ask, review, autojudge …)")
    p.add_argument("--limit", type=int, default=40)
    p.add_argument("--release", action="store_true", help="suite: all 30 cases, not only the 10 of a change")
    p.add_argument("--model", default="claude-sonnet-5-6", help="compare: the model to try where the strongest one decides")
    p.add_argument("--only", help="suite: only cases whose id contains this")
    p.add_argument("--max-usd", type=float)
    p.add_argument("--json", action="store_true")
    p = add("decide", "The one decider (decide.py): shadow | report | status.")
    p.add_argument("action", choices=["shadow", "report", "status"])
    p.add_argument("--days", type=int, default=7)
    p.add_argument("--json", action="store_true")

    # ---- pages of the app
    add("pulse", "Indexes, volatility and market status.")
    p = add("events", "Earnings and macro calendar, with implied and past moves.")
    p.add_argument("--alert", action="store_true", help="also push today's events")
    p = add("newsfeed", "Headlines per ticker and for the market.")
    p.add_argument("--quiet", action="store_true", help="no pushes")
    p = add("overnight", "Futures, Asia, Europe, and holdings outside regular hours.")
    p.add_argument("--quiet", action="store_true", help="no pushes")
    add("indicators", "The market indicators board.")
    p = add("analysis", "Technical read over several timeframes: all symbols, or the ones given.")
    p.add_argument("symbols", nargs="*")
    p = add("chain", "The option chain of one symbol, live from IBKR.")
    p.add_argument("symbol")
    p.add_argument("--expiry")
    p.add_argument("--rid")
    add("lists", "Rebuild the watch lists.")
    p = add("earnwatch", "One push for earnings before the next open.")
    p.add_argument("--dry", action="store_true")
    add("scorecard", "Grade every trade against holding SPY with the same money.")
    add("evidence", "The strategies' report card, from the scorecard.")
    add("journal", "Record IBKR fills and publish the trade journal.")
    add("sleeves", "The real account split by sleeve, against the targets.")
    p = add("weekscore", "The week by part: strategies, your trades, Claude, stops.")
    p.add_argument("--publish", action="store_true", help="also publish it to the app (no push)")
    add("nightly", "After the close: the week by part, and the grades of Claude's own calls.")
    add("stress", "What a big market move does to the real account.")

    # ---- system
    add("protectd", "The protect process: taps, tripwires, stops and guard, every 5 seconds (protect.py).")
    add("stream", "Live prices from IBKR (stream.py).")
    add("streamtest", "Connect the price stream once and print what it sees.")
    add("mcp", "Vantage tools for any Claude over MCP: read and prepare only (mcp_server.py).")
    add("health", "Are the IBKR connections up?")
    p = add("jobhealth", "Late jobs and wrong data; prints RESTART_WATCH when the watcher is frozen.")
    p.add_argument("--quiet", action="store_true")
    add("serverstatus", "Connections, Claude and the real account, for status.sh. Reads only.")
    p = add("papercheck", "Small orders on the PAPER account, cancelled again: does IBKR treat them as expected?")
    p.add_argument("--valid", action="store_true", help="only say if the last run still counts (exit code 0 = yes)")
    p.add_argument("--symbol", default="KO")
    add("caps", "Ask IBKR which orders each real account may send (what-if orders).")
    p = add("drill", "Build every emergency order and check it. Nothing is placed.")
    p.add_argument("--no-ibkr", action="store_true")
    p = add("offbox", "The copy of the system's data in the database (offbox.py).")
    p.add_argument("action", nargs="?", default="run", choices=["run", "list", "restore"])
    p.add_argument("day", nargs="?")
    p.add_argument("dest", nargs="?")
    p.add_argument("--dry", action="store_true")
    return ap


def main(argv=None):
    a = _parser().parse_args(argv)
    if a.cmd == "sim":                         # before the settings are read: it has its own
        from .sim.run import main as sim_main
        sys.exit(sim_main(a.ending, a.yes, a.claude, a.brief, a.app))
    if a.cmd == "replay" and a.action in ("suite", "compare") and not a.config:
        return _cases(Config(state_dir=".cases"), a)      # like `sim`: no settings are read, no account is known

    a.fake = a.fake or os.environ.get("VANTAGE_IBKR_FAKE")   # the variable lets daily.py run dry too
    cfg = load_config(a.config)
    try:
        from . import mcal                     # the market calendar honours IBKR's own hours
        mcal.use_state(cfg.state_path)
    except Exception:  # noqa: BLE001
        pass
    store = Store(cfg.state_path / ("ibkr_fake.db" if a.fake else "ibkr.db"))
    if a.fake:
        fake = FakeBroker.from_file(a.fake)
        factory = lambda readonly: fake
    else:
        factory = lambda readonly: IBKRBroker(cfg, readonly=readonly)
    live_factory = None
    if cfg.live.enabled and not a.fake:                  # real money: only when ibkr.json says so
        live_factory = lambda readonly, account=None: IBKRBroker(cfg, readonly=readonly, live=True, account=account)
    bridge = Bridge(cfg, store, factory, live_factory)

    # one command is one run of Claude's trace (trace.py); the processes that never end have one per call
    endless = a.cmd in ("remote", "protectd", "stream", "mcp")
    with nullcontext() if endless else trace.run(cfg.state_path, f"job {a.cmd}"):
        try:
            _command(a, cfg, store, bridge)
        except (ValueError, RuntimeError) as e:
            sys.exit(f"error: {e}")


def _pictures(cfg, remote, rid: str, folder: str) -> list:
    """The pictures the app sent with a request, saved as files. A picture that can't be read is left out."""
    out = []
    try:
        raw = remote.request_image(rid)
        many = json.loads(raw) if raw and raw.lstrip().startswith("[") else [raw] if raw else []
        for k, one in enumerate(many[:4]):
            path = cfg.state_path / folder / "images" / f"{rid}{f'-{k}' if k else ''}.jpg"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(base64.b64decode(str(one).split(",")[-1]))
            out.append(path)
    except Exception as e:  # noqa: BLE001
        print(f"image fetch failed: {e}")
    return out


def _command(a, cfg, store, bridge):
    state = cfg.state_path
    phone = lambda: rm.load_remote(cfg)

    # ---------------------------------------------------------------- orders
    if a.cmd == "sync":
        s = bridge.sync()
        acct = s["account"]
        print(f"{acct['account_id']} ({'PAPER' if acct['is_paper'] else 'LIVE'})  net liq ${acct['net_liq']:,.0f}  "
              f"cash ${acct['cash']:,.0f}  free cash ${s['obligations']['free_cash']:,.0f}")
        for pos in acct["positions"]:
            opt = f" {pos['expiry']} {pos['strike']:g}{pos['right']}" if pos["sec_type"] == "OPT" else ""
            print(f"  {pos['qty']:>8g}  {pos['symbol']}{opt}  @ {pos['market_price']:.2f}")
        print("snapshot ->", s["path"])
    elif a.cmd == "propose":
        raw = json.load(sys.stdin if a.file == "-" else open(a.file))
        for intent in raw.get("proposals", [raw]) if isinstance(raw, dict) else raw:
            _print_proposal(bridge.propose(intent))
    elif a.cmd == "list":
        store.expire_stale()
        for p in store.list(statuses=None if a.all else ("proposed", "approved", "submitted")):
            _print_proposal(p)
    elif a.cmd == "show":
        p = store.get(a.id)
        if not p:
            sys.exit(f"no proposal {a.id}")
        _print_proposal(p, verbose=True)
    elif a.cmd == "approve":
        _print_proposal(bridge.approve(a.id, _confirm, by="Owner"))
    elif a.cmd == "reject":
        bridge.reject(a.id, a.reason)
        print("rejected", a.id)
    elif a.cmd == "status":
        changed = bridge.refresh()
        print("\n".join(f"{c['id']} -> {c['status']}" for c in changed) or "no changes")
    elif a.cmd == "exits":
        from .exits import yahoo_quote
        r = bridge.exits(yahoo_quote())
        for p in r["proposals"]:
            _print_proposal(p)
        for n in r["notes"]:
            print("  " + n)
        if not r["proposals"] and not r["notes"]:
            print("nothing open to manage")
        print("report ->", r["path"])
    elif a.cmd == "protect":
        for line in bridge.protect_held(live=a.live, dry=a.dry) or ["nothing to protect"]:
            print(line)
    elif a.cmd == "stopaudit":
        from . import stopaudit
        remote = phone()
        d = stopaudit.run(bridge, None if a.dry else remote, log=say, dry=a.dry)
        for r in d["rows"]:
            print(f"{r['symbol']:28} {r.get('action', ''):8} stop {r.get('stop')} (now {r.get('current')}) "
                  f"loss {r.get('lossPct') or 0:.1%} ${r.get('lossUsd') or 0:,.0f} — {r.get('why', '')}")
        if remote is not None and not a.dry:
            rm.push(bridge, remote)
    elif a.cmd in ("pause", "resume", "close-all"):
        from . import control
        if a.cmd == "close-all" and input(f"Close EVERY {a.scope} position now? Type 'yes': ").strip().lower() != "yes":
            sys.exit("cancelled")

        class _NoRemote:
            def alert(self, *x, **k):
                pass
        now = datetime.now(timezone.utc)
        req = {"id": f"cli-{now:%Y%m%d%H%M%S}", "kind": a.cmd.replace("-", "_"), "symbol": a.scope}
        print(*control.process(bridge, _NoRemote(), req, now))
    elif a.cmd == "remote":
        remote = phone()
        if not remote:
            sys.exit("phone approval is off: no remote.json (see README → Settings)")
        if a.action == "push":
            print(rm.push(bridge, remote))
            print("published:", ", ".join(rm.publish_docs(bridge, remote)))
        elif a.action == "once":
            for pid, st in rm.process(bridge, remote):
                print(f"{pid} -> {st}")
            print(rm.push(bridge, remote))
        else:
            rm.watch(bridge, remote, log=say)

    # ---------------------------------------------------------------- Claude
    elif a.cmd == "swingdesk":
        from . import swingdesk
        if a.action == "status":
            print(swingdesk.status(state))
        elif a.action == "run":
            say(swingdesk.run_job(cfg, phone(), slot=a.slot, log=say))
        elif a.action == "quick":
            if not a.symbol:
                raise SystemExit("--symbol X")
            say(swingdesk.run_job(cfg, phone(), slot="quick", only=a.symbol, log=say))
        elif a.action == "fire":
            if not a.id:
                raise SystemExit("--id PLAN")
            try:
                say(swingdesk.fire_job(cfg, bridge, phone(), a.id, log=say))
            except Exception as e:  # noqa: BLE001 — a plan without its order must not go unnoticed
                msg = f"swing desk {a.id}: order failed ({e!r})"
                say(msg)
                remote = phone()
                if remote is not None:
                    remote.alert("Swing desk: order failed", msg, "DESK", "high", "orders", book="real", push=True,
                                 route=False, must=True)
        else:
            say(swingdesk.grade_job(cfg, phone(), log=say))
    elif a.cmd == "scannow":
        from . import scan
        say(scan.run(cfg, phone(), rid=a.rid, log=say))
    elif a.cmd == "desk":
        from . import desk
        print(json.dumps(desk.run(bridge, phone(), log=say, dry=a.dry), default=str)[:3000])
    elif a.cmd == "round":
        from . import rounds as rd_
        rem_ = phone()
        try:
            d = rd_.run(bridge, rem_, a.slot, log=say, dry=a.dry)
        except Exception as e:
            say(f"round failed: {e!r}")
            if not a.dry:
                rd_.failed(bridge, rem_, a.slot, str(e))
            raise SystemExit(1)
        print(json.dumps(d, default=str, indent=1)[:9000])
    elif a.cmd == "agentic":
        if a.gate:
            from . import gate
            print(json.dumps(dict(mode=gate.mode(cfg, state), **gate.report(state)), indent=1))
        else:
            from . import agentic
            print(json.dumps(agentic.dispatch(bridge, phone(), log=say, dry=a.dry), default=str)[:2000])
    elif a.cmd == "ai":
        _ai(a, cfg, bridge, phone())
    elif a.cmd == "tradecheck":
        from . import tradecheck
        remote = phone()
        if a.symbol.lower() == "grade":
            return print(json.dumps(tradecheck.grade(state, remote), default=str))
        pics = _pictures(cfg, remote, a.rid, "tradechecks") if a.image and a.rid and remote else []

        def check():
            ck = tradecheck.build(cfg, a.symbol or None, a.horizon, a.note, pics[0] if pics else None, remote, log=say)
            tradecheck.save(state, ck, remote)
            return f"{ck['id']}|{ck['symbol']}: {ck['verdict']} ({ck['score']}) — {ck.get('headline') or ''}"
        _answer(remote, a.rid, check, "tradecheck")
    elif a.cmd == "mind":
        from . import mind
        if a.action == "backfill":            # theses for the holdings and orders that have none
            out = mind.backfill(state, store)
        elif a.action == "sync":
            out = mind.sync(state, store)
        elif a.action == "block":
            return print(mind.block(state, [a.symbol] if a.symbol else None))
        elif a.symbol:
            out = dict(mind.for_symbol(state, a.symbol, closed_days=30) or {}, history=mind.history(state, a.symbol, 30))
        else:
            out = mind.doc(state)
        print(json.dumps(out, indent=1, default=str))
    elif a.cmd == "trace":
        if not a.id:
            print("\n".join(f"{r['trace_id']}  {trace._line(r)}" for r in trace.recent(state)) or "no traces yet")
        else:
            print("\n".join(trace.show_order(store, state, a.id) or trace.show_trace(state, a.id)) or
                  sys.exit(f"no order or trace {a.id}"))
    elif a.cmd == "replay":
        _replay(a, cfg)
    elif a.cmd == "decide":
        from . import decide
        if a.action == "shadow":
            print(json.dumps(decide.run_shadow(cfg, log=say), default=str))
        elif a.action == "status":
            print(json.dumps(dict(mode=decide.mode(cfg), queued=decide.queued(state),
                                  shadowDayUsd=cfg.ai.decide_shadow_day_usd), default=str))
        else:
            rep = decide.report(state, a.days)
            print(json.dumps(rep, indent=1, default=str) if a.json else decide.report_text(rep))

    # ---------------------------------------------------------------- pages of the app
    elif a.cmd == "pulse":
        from . import pulse
        d = pulse.run(phone(), state)
        print(f"pulse: {len(d['instruments'])} instruments, {len(d['alerts'])} alerts today")
    elif a.cmd == "events":
        from . import events, universe
        remote = phone()
        try:                                   # lists first: the calendar covers their names
            universe.run(state, remote, log=say)
        except Exception as e:  # noqa: BLE001
            print(f"lists skipped: {e}")
        d = events.run(cfg, remote, store, log=say)
        for e in d["earnings"][:25]:
            print(" ", e["date"], e["when"], e["symbol"], "held" if e["held"] else "",
                  f"implied {e.get('impliedMove')}", f"avg {e.get('avgMove')}", f"actual {e.get('actualMove')}")
        msg = events.morning_alert(d, datetime.now(ET).date()) if a.alert and remote is not None else None
        if msg:
            remote.alert(msg[0], msg[1], ticker="EVENTS", kind="market")
            print("pushed:", msg[0])
    elif a.cmd == "newsfeed":
        from . import newsfeed
        d = newsfeed.run(state, phone(), alert=not a.quiet, log=say, store=store)
        for x in d["items"][:15]:
            print(f"  {str(x.get('at') or '')[:16]} {x['impact']:6} {','.join(x.get('tickers') or [])[:20]:20} "
                  f"{x['title'][:100]}")
    elif a.cmd == "overnight":
        from . import overnight
        d = overnight.run(bridge, phone(), datetime.now(timezone.utc), alert=not a.quiet, log=say)
        print(f"overnight: session {d['session']}, level {d['level']}, futures {(d['futures'] or 0):+.2%}, "
              f"{len(d['board'])} markets, {len(d['held'])} held moving, {len(d['trims'])} trims")
        for r in d["board"]:
            print(f"  {r['name']:<18} {r['last']:>12,.2f} {(r['chg'] or 0):+7.2%} {'open' if r['open'] else ''}")
    elif a.cmd == "indicators":
        from . import indicators
        for r in indicators.run(cfg, phone(), log=say)["rows"]:
            print(f"  {r['group'][:12]:12} {r['name'][:44]:44} {r['value']:>9} {str(r.get('unit') or ''):4} "
                  f"{r['zone']:16} {str(r.get('says') or '')[:110]}")
    elif a.cmd == "analysis":
        from . import analysis_run
        asked = [x.upper() for x in a.symbols]
        d = analysis_run.run(cfg, phone(), only=asked or None)
        for sym in asked or list(d["symbols"])[:8]:
            x = d["symbols"].get(sym)
            if not x:
                continue
            print(f"\n{sym} {x['price']} — {x['bias']}")
            for line in x["lines"]:
                print("  " + line)
    elif a.cmd == "chain":
        from . import chainview
        remote = phone()

        def read():
            d = chainview.read(cfg, a.symbol, a.expiry, log=say)
            chainview.save(state, d, remote)
            return chainview.summary(d)
        _answer(remote, a.rid, read, "chain")
    elif a.cmd == "lists":
        from . import universe
        d = universe.run(state, phone(), log=say)
        for x in d["lists"]:
            print(f"{x['title']:32} {len(x['symbols']):3}  {', '.join(s['symbol'] for s in x['symbols'][:8])}")
        print("in focus:", ", ".join(x["symbol"] for x in d["inFocus"][:30]))
    elif a.cmd == "earnwatch":
        from . import earnwatch
        earnwatch.run(state, None if a.dry else phone(), log=say, dry=a.dry)
    elif a.cmd == "scorecard":
        from . import scorecard
        from .exits import yahoo_quote
        bridge.refresh()
        close_on, last = scorecard.yahoo_prices()
        r = scorecard.run(store, state, close_on, yahoo_quote(), last, datetime.now(ET).date(),
                          live=bridge.live_factory is not None)
        print(r["md"])
        print("\nreport ->", state / "scorecard.md")
    elif a.cmd == "evidence":
        from . import report
        trades = lambda f: json.loads((state / f).read_text())["trades"] if (state / f).exists() else []
        report.run(state, trades("scorecard.json"), trades("scorecard_live.json"), datetime.now(ET).date(), phone())
    elif a.cmd == "journal":
        from . import journal
        d = journal.run(bridge, phone())
        print("journal:", len(d["trades"]), "trades, fills since", d["fillsSince"])
    elif a.cmd == "sleeves":
        from . import sleeves
        d = sleeves.publish(state, store, phone(), log=say)
        if d:
            print(f"total ${d['total']:,.0f} · {d['headline']}")
            for r in d["sleeves"]:
                print(f"  {r['title']:<7} ${r['usd']:>10,.0f} {r['pct']:>5.0%} (target {r['target']:.0%}) "
                      f"waiting ${r['waitingUsd']:,.0f} room ${r['roomUsd']:,.0f}")
            print(f"  Cash    ${d['cash']['usd']:>10,.0f} {d['cash']['pct']:>5.0%} (target {d['cash']['target']:.0%})")
            for n in d["notes"]:
                print(" ·", n)
    elif a.cmd == "weekscore":
        from . import partscore, resultscurve
        spy = resultscurve.spy_closes(state, datetime.now(timezone.utc))
        d = partscore.run(state, store=store, remote=phone() if a.publish else None, spy=spy, log=say, no_push=True)
        print("\n".join(partscore.push_text(d)))
        for p in d["parts"]:
            print(f"  {p['label'][:30]:<30} week {p['week']:>9.2f} ({p['weekTrades']} closed)  "
                  f"record {p['total']:>9.2f} {p['wins']}/{p['trades']}  {p['verdictText']}"
                  + (f"  [{p['note']}]" if p.get("note") else ""))
        for j in d["judges"]:
            print(f"  {j['label'][:30]:<30} {j['verdict']:<8} {j['line']}")
    elif a.cmd == "nightly":
        from . import grading, partscore
        try:
            partscore.run(state, store=store, remote=phone(), log=say)
        except Exception as e:  # noqa: BLE001 — the grades below still run
            say(f"week by part: failed ({e})")
        print(json.dumps(grading.nightly(state, log=say), default=str))
    elif a.cmd == "stress":
        from . import stress
        r = stress.compute(state)
        print(r["line"])
        for sc in r["scenarios"].values():
            print(f"  {sc['label']}: " + ", ".join(f"{x['symbol']} {x['usd']:+,.0f}" for x in sc["top"]))
        if r["expiresFirst"]:
            print("  expire before the longer moves are done (counted as lost):", ", ".join(r["expiresFirst"]))
        if r["notPriced"]:
            print("  not priced:", ", ".join(r["notPriced"]))

    # ---------------------------------------------------------------- system
    elif a.cmd == "protectd":
        from . import protect
        remote = phone()
        if not remote:
            sys.exit("protect needs remote.json (Supabase) for taps and pushes")
        protect.loop(bridge, remote, log=say)
    elif a.cmd in ("stream", "streamtest"):
        from . import stream
        q = stream.run(cfg, phone(), store, log=say, once=a.cmd == "streamtest")
        if a.cmd == "streamtest":
            print(json.dumps({k: (v.get("last"), v.get("prevClose")) for k, v in (q or {}).items()}))
    elif a.cmd == "mcp":
        from .mcp_server import serve
        serve(cfg, bridge, phone())
    elif a.cmd == "health":
        from .health import check
        print(check(cfg, phone()))
    elif a.cmd == "jobhealth":
        from . import jobhealth
        jobhealth.run(cfg, phone(), store, log=say, quiet=a.quiet)
    elif a.cmd == "serverstatus":
        from . import serverstatus
        sys.exit(serverstatus.show(cfg, phone()))
    elif a.cmd == "papercheck":
        from . import papercheck
        if a.valid:
            ok, text = papercheck.last(state)
            print(f"Paper check: {text}")
        else:
            ok = papercheck.run(cfg, a.symbol.upper(), log=say)
        sys.exit(0 if ok else 1)
    elif a.cmd == "caps":
        from . import accounts
        out = accounts.probe(cfg)
        print(json.dumps(out, indent=1))
        remote = phone()
        if out.get("newlyAllowed") and remote is not None:
            remote.alert("IBKR permission is on", "Now allowed: " + ", ".join(out["newlyAllowed"]) + ".",
                         "SYSTEM", "normal", "system", book="real")
    elif a.cmd == "drill":
        from . import drill
        drill.run(bridge, phone(), log=say, ask_ibkr=not a.no_ibkr)
    elif a.cmd == "offbox":
        from . import offbox
        if a.action == "list":
            print(json.dumps(offbox.listing(phone()), indent=1, default=str))
        elif a.action == "restore":
            if not a.day or not a.dest:
                raise SystemExit("offbox restore YYYY-MM-DD /path/out.tar.gz")
            print(json.dumps(offbox.restore(phone(), a.day, a.dest)))
        else:
            out = offbox.run(state, phone(), dry=a.dry)
            print(json.dumps(out | {"errors": out.get("errors", [])[:5]}))


def _answer(remote, rid: str | None, work, name: str) -> None:
    """Does the work of a request from the app and tells the app how it ended."""
    try:
        status, text = "done", work()
    except Exception as e:  # noqa: BLE001 — the app waits for an answer
        status, text = "error", str(e)
    print(text if status == "done" else f"{name} failed: {text}")
    if rid and remote is not None:
        remote.request_done(rid, status, text[:300], None)


def _ai(a, cfg, bridge, remote) -> None:
    from . import ai
    try:
        if a.job == "preflight":                # can Claude be reached? One push when that changes
            print(json.dumps(ai.preflight(cfg, remote, log=say), default=str))
        elif a.job == "ladder":                 # what still works when it can't (degrade.py)
            from .degrade import text
            print(text() + "\n\nSecond route: " + (ai.fallback_ready(cfg) or "ready (AWS)"))
        elif a.job == "review":
            print(f"reviewed {len(ai.review_pending(bridge, remote, log=say))}")
        elif a.job == "brief":
            print(json.dumps(ai.brief(cfg, remote, (a.args or ["am"])[0], log=say), indent=1, default=str)[:3000])
        elif a.job == "weekly":
            print(json.dumps(ai.weekly(cfg, remote, log=say), indent=1, default=str)[:3000])
        elif a.job == "ask":
            pics = _pictures(cfg, remote, a.rid, "ai") if a.image and a.rid and remote else []
            try:
                ans = ai.ask(cfg, (a.args or ["SPY"])[0], " ".join(a.args[1:]), bridge=bridge, remote=remote,
                             image=pics[0] if len(pics) == 1 else pics or None)
            except Exception as e:
                if remote and a.rid:
                    remote.request_done(a.rid, "error", f"Claude couldn't answer: {e}"[:300], None)
                raise
            if ans.get("orders") and remote:
                rm.push(bridge, remote)         # new orders show up in the app right away
            if remote and a.rid:
                remote.request_done(a.rid, "done", ans["answer"][:3000], None)
            print(ans["answer"])
        else:
            print(json.dumps(ai.status_doc(cfg), indent=1, default=str))
    except ai.AIOff as e:
        print(f"AI off: {e}")
    finally:
        try:
            ai.publish_status(cfg, remote)
        except Exception as e:  # noqa: BLE001
            print(f"ai status publish failed: {e}")


def _replay(a, cfg) -> None:
    from . import replay, trial_gate
    if a.action == "hash":
        print(trial_gate.fingerprint(trial_gate.settings_of(cfg)))
    elif a.action == "list":
        day = a.day or datetime.now(ET).date().isoformat()
        rows = replay.captured(cfg.state_path, day, a.job)
        for r in rows:
            print(f"{r.get('at', '')[11:19]}  {r.get('job'):<10} {r.get('id')}  ${r.get('usd') or 0:.3f}  "
                  f"{str(r.get('question') or r.get('user') or '')[:90]!r}")
        print(f"{len(rows)} captured call(s) on {day}")
    elif a.action == "run":
        if not a.day:
            raise SystemExit("replay run needs --day YYYY-MM-DD")
        out = replay.run_day(cfg, a.day, a.job, a.limit, log=say, max_usd=a.max_usd or 5.0)
        print(json.dumps(out, indent=1, default=str) if a.json else replay.diff_table(out))
    elif a.action == "diff":
        last = replay.latest_run(cfg.state_path)
        if not last:
            raise SystemExit("no replay run yet: replay run --day D first")
        print(json.dumps(replay.diff_rows(last), indent=1, default=str) if a.json else replay.diff_table(last))
    elif a.action == "gate":
        raise SystemExit(trial_gate.gate(cfg, a.max_usd, log=say))
    else:
        _cases(cfg, a)


if __name__ == "__main__":
    main()
