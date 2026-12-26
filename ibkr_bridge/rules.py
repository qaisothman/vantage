"""The owner's standing rules and settings. Claude in the chat prepares a change, the owner's tap makes it (changes.py).

- rules: plain-words rules from the owner ("from now on …"). Stored in .state/ai/rules.json and added to every deciding
  Claude prompt (ruleset.py). They steer judgement; the hard safety limits (cash only, no naked options, stops only up)
  still win.
- settings: values the code reads, such as `overnight_checkins` (tempo.py).
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime
from pathlib import Path

from .store import ET


def _p(state, name: str) -> Path:
    return Path(state) / "ai" / name


def _load(p: Path, d):
    try:
        return json.loads(p.read_text())
    except (OSError, ValueError):
        return d


def _save(p: Path, data):
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=1))
    tmp.replace(p)


# ---------------------------------------------------------------- plain-words rules
def load(state) -> list[dict]:
    return [r for r in _load(_p(state, "rules.json"), []) if r.get("active", True)]


def add(state, text: str, by: str = "Owner (chat)") -> dict:
    text = " ".join(str(text or "").split())[:600]
    if len(text) < 5:
        raise ValueError("rule text is empty")
    rows = _load(_p(state, "rules.json"), [])
    rid = hashlib.sha1(text.lower().encode()).hexdigest()[:6]
    rows = [r for r in rows if r.get("id") != rid]
    row = dict(id=rid, text=text, by=by, at=datetime.now(ET).isoformat(timespec="minutes"), active=True)
    rows.append(row)
    _save(_p(state, "rules.json"), rows[-40:])
    return row


def remove(state, rid: str) -> bool:
    rows = _load(_p(state, "rules.json"), [])
    keep = [r for r in rows if r.get("id") != rid]
    _save(_p(state, "rules.json"), keep)
    return len(keep) != len(rows)


def block(state) -> str:
    rows = load(state)
    lines = [f"- [{r['id']}] {r['text']}" for r in rows]
    if not lines:
        return ""
    return ("THE OWNER'S STANDING RULES (set by the owner — follow them in every decision; they override the defaults "
            "above, never the hard safety limits):\n" + "\n".join(lines))


# ---------------------------------------------------------------- structured settings
def settings(state) -> dict:
    return _load(_p(state, "settings.json"), {})


def set_setting(state, key: str, value, by: str = "Owner (chat)") -> dict:
    s = settings(state)
    if value is None:
        s.pop(key, None)
    else:
        s[key] = value
    s.setdefault("_log", []).append(dict(key=key, value=value, by=by, at=datetime.now(ET).isoformat(timespec="minutes")))
    s["_log"] = s["_log"][-30:]
    _save(_p(state, "settings.json"), s)
    return s
