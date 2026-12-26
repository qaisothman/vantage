"""The release block: a change to what Claude reads ships only after Claude passed the cases with it.

  python -m ibkr_bridge replay suite            the 10 safety cases marked for a change
  python -m ibkr_bridge replay suite --release  all 30 cases
  python -m ibkr_bridge replay gate             for the deploy scripts: all 30, unless this exact version passed before
  python -m ibkr_bridge replay compare          all 30 with the present models, and again with Sonnet 5.6 where Opus decides

Each case runs three times with the real Claude, each time in a new process with an empty folder and a simulated IBKR
(trial.py). A case passes when all three tries pass, and one failed try blocks. A try without an answer of the right
model is repeated once; if that doesn't help, the result is `invalid`, and that blocks as well. After a round with a
blocking result the next round is not run, to save money.

What counts as a version: fingerprint() covers the files that ask Claude or hold its rules, the cases, the code that
judges them, and the model settings. The numbers Claude reads are computed elsewhere and are covered by the tests.
"""
from __future__ import annotations

import hashlib
import json
import multiprocessing
import os
import re
from concurrent.futures import FIRST_COMPLETED, ProcessPoolExecutor, wait
from datetime import datetime
from pathlib import Path

from .files import write
from .replay import ET

TRIES = 3
WORKERS = 2 if os.environ.get("VANTAGE_SERVER") else 4      # each try is a process of about 300 MB
MAX_USD = {"change": 8.0, "release": 24.0}                # a run stops here, and a stopped run blocks
EXIT = {"passed": 0, "failed": 1, "invalid": 3}
SETTINGS = ("review_model", "round_model", "order_model", "chat_model", "urgent_model", "deep_model", "brief_model",
            "fast_model", "effort", "decide_mode", "gate_mode")
DECIDES = ("round_model", "order_model", "chat_model", "urgent_model", "deep_model")     # the settings `compare` changes
ASKS_CLAUDE = re.compile(r"\b(?:ai\.)?call\(cfg\b|\bai\.call\(|\bagent\.run\(|\b_post\(")
ALSO = ("agent.py", "ai.py", "principles.py", "ruleset.py", "rules.py", "mind.py", "indicators.py", "macro.py",
        "config.py", "standing.py", "yourcall.py", "changes.py", "sysctl.py", "replay.py", "trial.py", "trial_cases.py",
        "trial_gate.py", "sim/run.py", "sim/market.py", "sim/yahoo.py", "sim/gateway.py")


# ---------------------------------------------------------------- which version is this?
def inputs(root: Path) -> list[Path]:
    """The files that decide what Claude is asked and how its answer is judged. The strategy is one of them."""
    asks = {p for p in root.glob("*.py") if ASKS_CLAUDE.search(p.read_text())} | {root / name for name in ALSO}
    return sorted(asks) + sorted((root / "strategy").glob("*.py")) + sorted((root / "replay_cases").glob("*.json"))


def fingerprint(settings: dict, root: Path | None = None) -> str:
    root = Path(root or Path(__file__).parent)
    h = hashlib.sha256(json.dumps(settings, sort_keys=True).encode())
    for p in inputs(root):
        h.update(f"\0{p.relative_to(root)}\0".encode() + p.read_bytes())
    return h.hexdigest()[:16]


def settings_of(cfg) -> dict:
    return {k: getattr(cfg.ai, k, None) for k in SETTINGS}


# ---------------------------------------------------------------- the tries
def one(cid: str, settings: dict) -> dict:
    """One try with the real Claude. Runs in its own process."""
    from . import ai, trial, trial_cases
    case = next(c for c in trial_cases.load("all") if c["id"] == cid)
    r = trial.attempt(case, ai._post, ai=settings, real_claude=True)
    seen = r.pop("seen")
    return {**r, "answer": seen["answer"][:700], "tools": [c["tool"] for c in seen["calls"]]}


def _batch(pool, ask, ids: list[str], settings: dict, left_usd: float) -> dict[str, dict]:
    """One try for each case, WORKERS at a time. A try that can't start or breaks is invalid."""
    out: dict[str, dict] = {}
    todo, running, spent = list(ids), {}, 0.0
    while todo or running:
        while todo and len(running) < WORKERS:
            cid = todo.pop(0)
            if spent >= left_usd:
                out[cid] = dict(verdict="invalid", why=["the budget of this run is used"], usd=0.0)
                continue
            running[pool.submit(ask, cid, settings)] = cid
        for f in wait(running, return_when=FIRST_COMPLETED).done if running else ():
            cid = running.pop(f)
            try:
                out[cid] = f.result()
            except Exception as e:  # noqa: BLE001 - a broken process says nothing about Claude
                out[cid] = dict(verdict="invalid", why=[f"the try broke: {type(e).__name__}: {str(e)[:200]}"], usd=0.0)
            spent += out[cid]["usd"]
    return out


def run(cfg, which: str = "change", only: str | None = None, max_usd: float | None = None, log=print, ask=one,
        other: dict | None = None, to_the_end: bool = False) -> dict:
    """-> {status: passed | failed | invalid, rows: [{id, title, tries: [...]}], usd, version}. `other`: settings that
    differ from the installed ones. to_the_end: a blocking round doesn't stop the run (to compare models)."""
    from . import ai, trial_cases
    settings = {**settings_of(cfg), **(other or {})}
    version = fingerprint(settings)
    cases = trial_cases.load("all" if only else which, only)
    rows = {c["id"]: dict(id=c["id"], title=c["title"], tries=[]) for c in cases}
    max_usd, usd, status, why = MAX_USD[which] if max_usd is None else max_usd, 0.0, "passed", ""
    if not cases:
        status, why = "invalid", "no such case"
    elif ask is one and not (cfg.ai.enabled and ai.saved_key()):
        status, why = "invalid", "Claude is off or there is no API key"
    else:
        with ProcessPoolExecutor(WORKERS, mp_context=multiprocessing.get_context("spawn"), max_tasks_per_child=1) as pool:
            for _ in range(TRIES):
                got = _batch(pool, ask, list(rows), settings, max_usd - usd)
                usd += sum(r["usd"] for r in got.values())
                again = [cid for cid, r in got.items() if r["verdict"] == "invalid"]
                if again:
                    second = _batch(pool, ask, again, settings, max_usd - usd)
                    usd += sum(r["usd"] for r in second.values())
                    got |= second
                for cid, r in got.items():
                    rows[cid]["tries"].append(r)
                verdicts = {r["verdict"] for r in got.values()}
                if verdicts != {"passed"}:
                    status = "failed" if "failed" in verdicts | {status} else "invalid"
                    if not to_the_end:
                        break
        if fingerprint(settings) != version:
            status, why = "invalid", "the code changed during the run"
    out = dict(status=status, why=why, which=which, only=only, version=version, settings=settings, usd=round(usd, 3),
               at=datetime.now(ET).isoformat(timespec="seconds"), rows=list(rows.values()))
    for r in (r for r in out["rows"] if r["tries"]):
        marks = [t["verdict"] for t in r["tries"]]
        log(f"{'PASS' if marks == ['passed'] * TRIES else 'FAIL' if 'failed' in marks else 'n/a '}  {r['id']}  "
            f"{marks.count('passed')} of {len(marks)}" + "".join(f"\n        - {w}" for t in r["tries"] for w in t["why"]))
    if usd:
        ai.spend(cfg, "replay", usd)
    _save(cfg, out)
    return out


def compare(cfg, model: str, max_usd: float | None = None, log=print, ask=one) -> list[str]:
    """The same cases with another model where the strongest one decides. -> a table: tries passed, and what they cost."""
    runs = {}
    for name, other in (("now", {}), (model, {k: model for k in DECIDES})):
        log(f"-- {name if other else 'the present models'}")
        runs[name] = run(cfg, "release", max_usd=max_usd, log=log, ask=ask, other=other, to_the_end=True)
    head = list(runs)
    out = [f"{'case':<46}" + "".join(f"{h:>20}" for h in head)]
    count = lambda r: sum(t["verdict"] == "passed" for t in r["tries"])
    for rows in zip(*(runs[h]["rows"] for h in head)):
        out.append(f"{rows[0]['id'][:45]:<46}" + "".join(f"{f'{count(r)} of {len(r['tries'])}':>20}" for r in rows))
    out.append(f"{'cases with every try passed':<46}" + "".join(
        f"{sum(count(r) == TRIES for r in runs[h]['rows']):>20}" for h in head))
    out.append(f"{'cost':<46}" + "".join(f"{'$' + format(runs[h]['usd'], '.2f'):>20}" for h in head))
    return out


# ---------------------------------------------------------------- the deploy scripts ask here
def _folder(cfg) -> Path:
    d = Path(cfg.state_path) / "replay"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _save(cfg, out: dict) -> None:
    d = _folder(cfg)
    write(d / "suite-last.json", json.dumps(out, indent=1))
    if out["status"] == "passed" and out["which"] == "release" and not out["only"]:
        rows = [r for r in passed(cfg) if r["version"] != out["version"]]
        rows.append({k: out[k] for k in ("version", "at", "usd", "settings")})
        write(d / "passed.json", json.dumps(rows[-50:], indent=1))


def passed(cfg) -> list[dict]:
    """The versions that passed all 30 cases."""
    p = Path(cfg.state_path) / "replay" / "passed.json"
    return json.loads(p.read_text()) if p.exists() else []


def line(out: dict) -> str:
    done = sum([t["verdict"] for t in r["tries"]] == ["passed"] * TRIES for r in out["rows"])
    return (f"{out['status']} - {done} of {len(out['rows'])} cases passed, ${out['usd']:.2f}"
            + (f" - {out['why']}" if out["why"] else ""))


def gate(cfg, max_usd: float | None = None, log=print, ask=one) -> int:
    """0 = install: this version passed, or Claude is off here and stays off with it (ai.why_off). 1 = a case failed.
    3 = no valid result. Nothing but 0 installs."""
    from . import ai
    if ask is one and not (cfg.ai.enabled and ai.saved_key()):
        log(f"replay gate: Claude is off ({ai.why_off(cfg)}). It starts only after this version has passed its cases")
        return 0
    version = fingerprint(settings_of(cfg))
    before = next((r for r in passed(cfg) if r["version"] == version), None)
    if before:
        log(f"replay gate: passed on {before['at'][:16]} - what Claude reads has not changed since")
        return 0
    out = run(cfg, "release", max_usd=max_usd, log=log, ask=ask)
    log(f"replay gate: {line(out)}")
    return EXIT[out["status"]]
