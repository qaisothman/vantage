"""Independent review before a ship that touches orders or stops.

Why: the tests are written by the same author as the code, so they share its blind spots. A reviewer with FRESH
context (it gets the code, not the author's reasoning) checks independently of the author; it is not proof.

How it works
  MONEY_FILES     the modules that can place, change or cancel a real order or stop, or approve one
  .state/reviews.json   {at, by, summary, files: {name: {sha, reviewed}}} — the state of those files at the
                        last review
  check           which money files differ from that record. deploy/ship.sh refuses to ship while any does
                  (`--force` skips it and the deploy log says so).
  baseline        the first install (deploy/setup.sh): that version is where the reviews start
  record          written AFTER the review: the reviewer's findings are resolved or listed as accepted, then
                  the current hashes become the new record. `--only a.py,b.py` marks just those as reviewed
                  (the others keep their earlier status); a file that changed and is not named stays unreviewed
                  and still blocks.

Stdlib only, runs as a plain script (ship.sh calls `python3 ibkr_bridge/reviewgate.py check`) or as a module.
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

# anything that reaches broker.place / adjust / cancel for REAL money, sizes it, or decides it may go without a tap
MONEY_FILES = (
    "broker.py", "service.py", "risk.py", "models.py", "locks.py", "accounts.py", "sending.py",
    "orderversion.py",                                                                     # the order path
    "remote.py", "live.py", "control.py", "chatops.py", "changes.py",                      # taps and buttons of the app
    "agent.py", "ai.py", "agentic.py", "tripwires.py", "alertbook.py",                     # who acts, and as whom
    "owner.py", "owners.py", "yourcall.py", "standing.py", "autojudge.py", "decide.py", "desk.py", "rounds.py", "trust.py",
    "sysctl.py", "handsoff.py", "brake.py", "overlimit.py", "heat.py", "corrisk.py", "optcap.py", "costgate.py",   # limits
    "swingdesk.py", "strategy/rules.py", "regime.py", "mind.py", "sizing.py", "sleeves.py",  # buys, size
    "protect.py", "stops.py", "stopmove.py", "stopaudit.py", "stopchase.py", "extstop.py", "room.py",              # stops
    "protection.py", "positions.py", "executor.py", "optprotect.py", "assignrisk.py", "quiet.py",
    "crash.py", "crashmind.py", "gapguard.py", "guard.py", "overnight.py", "exits.py",     # automatic sells
)
RECORD = "reviews.json"


def path(root) -> Path:
    return Path(os.environ.get("VANTAGE_STATE") or Path(root) / ".state") / RECORD


def _sha(p: Path) -> str | None:
    try:
        return hashlib.sha256(p.read_bytes()).hexdigest()[:16]
    except OSError:
        return None


def hashes(root) -> dict[str, str | None]:
    pkg = Path(root) / "ibkr_bridge"
    return {f: _sha(pkg / f) for f in MONEY_FILES}


def load(root) -> dict:
    try:
        return json.loads(path(root).read_text())
    except (OSError, ValueError):
        return {}


def changed(root, record: dict | None = None) -> list[str]:
    """Money files whose content differs from the last review record (all of them when there is no record)."""
    rec = (record if record is not None else load(root)).get("files") or {}
    now = hashes(root)
    return sorted(f for f, h in now.items() if h is not None and (rec.get(f) or {}).get("sha") != h)


def unreviewed(root, record: dict | None = None) -> list[str]:
    """Files recorded as a baseline only: nobody independent has read them yet (they don't block a ship)."""
    rec = (record if record is not None else load(root)).get("files") or {}
    return sorted(f for f in MONEY_FILES if f in rec and not rec[f].get("reviewed"))


def record(root, by: str, summary: str, only: list[str] | None = None, baseline: bool = False,
           now: datetime | None = None) -> dict:
    """Write the record. only = the files this review actually read; a changed file that is NOT in `only` keeps its
    old hash, so it still blocks. baseline = store today's hashes for files no review has covered (reviewed False)."""
    old = load(root)
    files = dict(old.get("files") or {})
    cur = hashes(root)
    at = (now or datetime.now(timezone.utc)).isoformat(timespec="seconds")
    named = set(only) if only is not None else set(MONEY_FILES)
    unknown = sorted(named - set(MONEY_FILES))
    if unknown:
        raise ValueError(f"not money files: {', '.join(unknown)}")
    for f, h in cur.items():
        if h is None:
            continue
        if f in named:
            files[f] = dict(sha=h, reviewed=True, at=at)
        elif baseline and f not in files:
            files[f] = dict(sha=h, reviewed=False, at=at)
    out = dict(at=at, by=by, summary=summary.strip(), files=files,
               history=((old.get("history") or []) + [dict(at=at, by=by, files=sorted(named & set(cur)),
                                                            summary=summary.strip()[:400])])[-40:])
    p = path(root)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(out, indent=1) + "\n")
    return out


def main(argv: list[str]) -> int:
    root = Path(__file__).resolve().parent.parent
    cmd = argv[0] if argv else "check"
    if cmd in ("check", "status"):
        ch = changed(root)
        rec = load(root)
        if not ch:
            print(f"review gate: ok, order / stop code unchanged since {str(rec.get('at'))[:10]} ({rec.get('by')})")
            left = unreviewed(root, rec)
            if cmd == "status" and left:
                print(f"  never independently reviewed (baseline only): {', '.join(left)}")
            return 0
        print("review gate: order / stop code changed since the last independent review: " + ", ".join(ch))
        print("  -> someone who didn't write the change reads these files: another person, or Claude in a new "
              "session. Then:")
        print('     python3 ibkr_bridge/reviewgate.py record --by WHO --summary "WHAT THEY FOUND"')
        return 1 if cmd == "check" else 0
    if cmd == "baseline":
        if not load(root):
            record(root, "first install", "the version the reviews start from", only=[], baseline=True)
            print(f"{path(root)}: later changes to the order code need a review before they are installed")
        return 0
    if cmd == "record":
        args = argv[1:]
        get = lambda k, d=None: args[args.index(k) + 1] if k in args and args.index(k) + 1 < len(args) else d
        by, summary = get("--by"), get("--summary")
        if not by or not summary:
            print("usage: reviewgate.py record --by WHO --summary TEXT [--only a.py,b.py] [--baseline]")
            return 2
        only = [x.strip() for x in get("--only", "").split(",") if x.strip()] or None
        out = record(root, by, summary, only=only, baseline="--baseline" in args)
        left = changed(root, out)
        print(f"review recorded ({len([f for f in out['files'].values() if f.get('reviewed')])} files reviewed)"
              + (f"; still changed and NOT reviewed: {', '.join(left)}" if left else ""))
        return 0
    print("usage: reviewgate.py check | status | baseline | record --by WHO --summary TEXT [--only …] [--baseline]")
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
