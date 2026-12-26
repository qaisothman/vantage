"""Changes that Claude prepares and only the owner's tap makes.

What the owner says in the chat reaches the system through Claude, so it is no proof that the owner said it: a headline
or a pasted message can ask for the same. Claude therefore prepares these changes as it prepares an order. Each one waits
in the app (Me → Controls) with the words written here, from the values that will be applied, and nothing changes before
the tap.

Not here: what only lowers risk, such as switching a strategy off or lowering a limit. Claude does that at once.
"""
from __future__ import annotations

import fcntl
import json
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .files import read, write

DAYS = 7                                      # not answered by then: gone, Claude can prepare it again
TAP = "Owner (app)"


def _path(state) -> Path:
    return Path(state) / "ai" / "changes.json"


@contextmanager
def _locked(state):
    path = _path(state)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path.with_suffix(".lock"), "w") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        try:
            yield path
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


# ---------------------------------------------------------------- what the owner reads
def _rule_words(state, a) -> str:
    from . import rules
    text = next((r["text"] for r in rules.load(state) if r["id"] == a["id"]), None)
    if text is None:
        raise ValueError(f"no rule {a['id']}")
    return f"Remove the rule: {text}"


def _thesis_words(_state, a) -> str:
    names = dict(why="why", horizon="horizon", conviction="conviction", invalid_below="wrong below",
                 invalid_above="wrong above", invalid_if="wrong if", adds="adds", trims="trims", exit="exit",
                 lean="lean", base="base case", bull="bull case", bear="bear case", change_if="changes if", levels="levels")
    parts = [f"{label}: {a[k] if isinstance(a[k], (str, int, float)) else json.dumps(a[k])}"
             for k, label in names.items() if a.get(k) not in (None, "")]
    if a.get("do_not") is not None:
        rows = [x if isinstance(x, dict) else {"text": str(x)} for x in a["do_not"]]
        parts.append("don't: " + ("; ".join(f"{x.get('tag') or 'note'} ({x.get('text') or ''})" for x in rows) or "nothing"))
    return f"Your thesis on {str(a['symbol']).upper()}. " + ". ".join(parts)


WORDS = {
    "rule": lambda _s, a: f"New rule for every decision: {a['text']}",
    "forget_rule": _rule_words,
    "targets": lambda _s, a: "Targets: " + ", ".join(f"{k} {float(v):g}%" for k, v in a.items()),
    "switch": lambda _s, a: f"Switch {a['part']} {'on' if a['on'] else 'off'}" + (
        f" for {float(a['hours']):g} hours" if a.get("hours") and not a["on"] else ""),
    "limit": lambda s, a: f"Raise {_limit_name(a['name'])} from {_limit(s, a['name']):g} to {float(a['value']):g}",
    "hands_off": lambda _s, a: f"Hands off {'everything you opened' if a['symbol'] == '*mine*' else a['symbol']}: "
                               + ("on" if a["on"] else "off"),
    "thesis": _thesis_words,
    "cancel_stop": lambda _s, a: f"Cancel the protection at IBKR: {a['what']}",
    "resume": lambda _s, _a: "Resume new real-money buys",
}


def _limit(state, name):
    from .sysctl import limit
    return limit(state, name)


def _limit_name(name) -> str:
    from .sysctl import LIMITS
    return LIMITS[name]["what"]


# ---------------------------------------------------------------- what the tap does
def _apply(state, kind: str, a: dict, why: str, remote) -> None:
    if kind == "rule":
        from . import rules
        rules.add(state, a["text"], by=TAP)
    elif kind == "forget_rule":
        from . import rules
        if not rules.remove(state, a["id"]):
            raise ValueError(f"no rule {a['id']}")
    elif kind == "targets":
        if remote is None:
            raise ValueError("not connected to the app database")
        remote.sleeve_targets_set(a)
        write(Path(state) / "sleeve_targets.json", json.dumps({k: round(v / 100, 4) for k, v in a.items()}))
    elif kind == "switch":
        from .sysctl import set_switch
        set_switch(state, a["part"], a["on"], TAP, why, a.get("hours"))
    elif kind == "limit":
        from .sysctl import set_limit
        set_limit(state, a["name"], a["value"], TAP, why)
    elif kind == "hands_off":
        from .handsoff import apply_request
        apply_request(state, a, by=TAP)
    elif kind == "thesis":
        from .agent import save_thesis
        out = save_thesis(state, a, TAP)
        if "error" in out:
            raise ValueError(out["error"])
    elif kind == "cancel_stop":
        from .chatops import queue
        queue(state, "cancel", a["id"], why=why, tap=True)
    elif kind == "resume":
        from .control import set_pause
        set_pause(state, "live", False, datetime.now(timezone.utc))
    else:
        raise ValueError(f"unknown change {kind!r}")


# ---------------------------------------------------------------- the list
def waiting(state) -> list[dict]:
    now = datetime.now(timezone.utc).isoformat()
    return [r for r in read(_path(state), []) if r["until"] > now]


def ask(state, kind: str, args: dict, why: str = "") -> dict:
    """Claude prepares a change. The same change is not listed twice."""
    text = WORDS[kind](state, args)
    now = datetime.now(timezone.utc)
    with _locked(state) as path:
        rows = waiting(state)
        same = next((r for r in rows if (r["kind"], r["args"]) == (kind, args)), None)
        if same:
            return same
        row = dict(id=uuid.uuid4().hex[:8], kind=kind, args=args, text=text[:900], why=str(why or "")[:300],
                   at=now.isoformat(timespec="seconds"), until=(now + timedelta(days=DAYS)).isoformat())
        write(path, json.dumps(rows + [row], indent=1))
    return row


def answer(state, change_id: str, ok: bool, remote=None) -> str:
    """The owner's tap. A change that can't be made stays in the list, and the reason goes to the app."""
    with _locked(state) as path:
        rows = waiting(state)
        row = next((r for r in rows if r["id"] == change_id), None)
        if row is None:
            raise ValueError("this change is not waiting")
        if ok:
            _apply(state, row["kind"], row["args"], row["why"], remote)       # each one sets a fixed value: twice is once
        write(path, json.dumps([r for r in rows if r["id"] != change_id], indent=1))
    return ("Done: " if ok else "Not changed: ") + row["text"]
