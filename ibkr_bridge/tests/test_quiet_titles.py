"""Every alert the code can send has a decided class. A hand-picked list of titles would let an urgent alert
("its stop fired and can't be sold") fall through to a capped class, so a new or reworded alert fails this
test until it is added here. The question to answer: would the owner want their phone to ring for it?
"""
import ast
import glob
from pathlib import Path

from ibkr_bridge import quiet

ROOT = Path(__file__).resolve().parent.parent
SENDERS = {"alert": 0, "notify": 0, "_push": 1, "_ring": 1, "_alert": 1}
SKIP_FILES = {"quiet.py", "trial_cases.py"}          # the summary itself, and made-up alerts for the trial


def skel(n) -> str:
    if isinstance(n, ast.Constant):
        return str(n.value)
    if isinstance(n, ast.JoinedStr):
        return "".join(v.value if isinstance(v, ast.Constant) else "{}" for v in n.values)
    if isinstance(n, ast.BinOp) and isinstance(n.op, ast.Add):
        return skel(n.left) + skel(n.right)
    return "{}"


def titles(n) -> list[str]:
    if isinstance(n, ast.IfExp):
        return titles(n.body) + titles(n.orelse)
    if isinstance(n, ast.BinOp) and isinstance(n.op, ast.Add) and isinstance(n.left, ast.IfExp):
        return [a + skel(n.right) for a in titles(n.left)]
    return [skel(n)]


def found() -> dict[str, set[str]]:
    out: dict[str, set[str]] = {}
    for f in sorted(glob.glob(str(ROOT / "*.py"))):
        name = Path(f).name
        if name in SKIP_FILES:
            continue
        for n in ast.walk(ast.parse(Path(f).read_text())):
            if not isinstance(n, ast.Call):
                continue
            fn = n.func.attr if isinstance(n.func, ast.Attribute) else getattr(n.func, "id", "")
            i = SENDERS.get(fn)
            if i is None or len(n.args) <= i:
                continue
            for t in titles(n.args[i]):
                if t.strip("{} ") and any(c.isalpha() for c in t.replace("{}", "")):
                    out.setdefault(t, set()).add(name)
    return out


# title skeleton -> the kinds it is sent with ("strong" = any kind outside quiet.SOFT_KINDS)
NOISE = {"Autopilot placed: {}", "Stop raised: {}", "Couldn't raise stop: {}", "System check: all clear", "Claude is back",
         "Claude acted on {}", "Still waiting for you: {}", "Session tempo: {}", "Tripwire noted: {}",
         "Stop check: {} to review"}


def fill(t: str) -> str:
    return t.replace("{}", "CAT")


def test_every_title_with_a_money_kind_rings_unless_it_is_listed_as_noise():
    """All titles judged as if sent with a strong kind: only the listed ones may stay quiet."""
    quiet_ = {t for t in found() if quiet.classify(fill(t), "orders") == "noise"}
    unexpected = {t for t in quiet_ if not any(t.startswith(x.split("{}")[0]) and x.split("{}")[0] for x in NOISE)}
    assert not unexpected, f"these would never ring: {sorted(unexpected)}"


def test_the_senders_are_still_found():
    f = found()
    assert len(f) > 50, len(f)
    for t in ("You are SHORT {} {}", "Guard failing", "{}: its stop fired and can't be sold", "Emergency sale: {}",
              "A holding has NO STOP at IBKR", "Position check: {}", "Claude stopped an automatic order: {}"):
        assert t in f, t


def soft_titles() -> set[tuple[str, str]]:
    """(file, title) of every alert whose OWN call sends it with a soft kind."""
    out = set()
    for f in sorted(glob.glob(str(ROOT / "*.py"))):
        name = Path(f).name
        if name in SKIP_FILES:
            continue
        for n in ast.walk(ast.parse(Path(f).read_text())):
            if isinstance(n, ast.Call) and getattr(n.func, "attr", "") == "alert" and n.args:
                ks = [a for a in (n.args[4:5] + [k.value for k in n.keywords if k.arg == "kind"])]
                if any(isinstance(c, ast.Constant) and c.value in quiet.SOFT_KINDS for k in ks for c in ast.walk(k)):
                    out |= {(name, t) for t in titles(n.args[0])}
    return out


# Every alert sent as information. Adding one here means: it is fine if this never rings, or only under the daily cap.
SOFT = {
    ("agent.py", "{}"), ("agent.py", "Alert{} ended: {}"), ("agent.py", "Close alert not judged today: {}"), ("ai.py", "{}"),
    ("ai.py", "{}{}"), ("ai.py", "Weekly: {}"), ("brief.py", "{}"), ("cli.py", "{}"),
    ("crash.py", "{} trigger not confirmed — nothing sold"), ("desk.py", "{}"), ("earnwatch.py", "{}"), ("guard.py", "{}"),
    ("indicators.py", "{}: {}"), ("newsfeed.py", "Headlines: {}"), ("newsfeed.py", "{}"), ("overnight.py", "{}"),
    ("partscore.py", "{}"), ("pulse.py", "{}"), ("report.py", "Report card: strategies {}"),
    ("tempo.py", "Session tempo: {}"), ("tripwires.py", "Tripwire noted: {}"), ("tripwires.py", "{}"),
}


def test_every_information_alert_is_listed():
    new = soft_titles() - SOFT
    assert not new, f"sent with a soft kind, not decided yet: {sorted(new)}"
