"""The agent team: several specialists look at a big decision, not one reviewer.

One reviewer who reads everything tends to anchor on the first story it builds. For a buy that is over a soft limit, and when
the owner asks for it, four specialists look at it in parallel, each with only their own evidence:
  technician   the chart: trend, levels, the distance to the stop
  analyst      the business, reports, headlines (with a web search)
  risk         the whole account: open risk, what moves together, Greeks, size against stop and gap, market status
  quant        how similar past cases ended, the real record of the strategies, the indicators
Each answers for / against / neutral with a confidence and its points. Then a red team argues the strongest case against the
majority. The decider (the usual review, ai.review_pending) gets the whole case file with each specialist's graded record: a
specialist whose stance was right more often weighs more (calib.weight). Every stance is recorded in decisions.py as role
team:<name>, so the team is graded like everything else.
"""
from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

LEAN = 0.2                  # a weighted score this far from zero is a lean; closer is a split

ROLE = {
    "technician": "the technician: price structure, trend on every timeframe, levels, gaps, the distance to the stop",
    "analyst": "the business and news analyst: the business (growth, margins, cash, debt, valuation), reports and other "
               "dated events ahead, the last days' news (search to verify)",
    "risk": "the risk manager: the whole account — the loss if every stop is hit, stocks that move together, exposure to "
            "the S&P 500, size against the stop and against a gap through it, market status. You care about survival first, "
            "not about the idea",
    "quant": "the quant: how the most similar past cases ended, the real record of the strategies, the indicators. Numbers "
             "over stories",
}
SPEC_SYSTEM = """You are {role} on the owner's trading desk (Vantage, an account at IBKR). A real-money order is on the
table. Judge it only from your angle and the evidence given: the other specialists cover the rest. Be specific, use
numbers, no boilerplate. Your stance is graded later (the stock against SPY over 10 sessions), so say what you really
think, with an honest confidence (0.5 = a coin flip, 0.9 = rarely wrong).
Answer ONLY with JSON: {{"stance":"for|against|neutral","confidence":0.5,"points":["max 3 short points with numbers"],
"killer":"the one fact that would prove you wrong"}}"""
RED_SYSTEM = """You are the red team on the owner's trading desk. The specialists lean {lean}. Your only job: build the
strongest honest case for the other side from the evidence given. What are they missing, and what would make them wrong?
If the other side is truly weak, say so and give a low strength.
Answer ONLY with JSON: {{"case":"3-4 sentences with numbers","strength":0.5,"wouldChangeIf":"what fact flips it"}}"""


def is_big(ps: list[dict]) -> str | None:
    """Why these orders need the team, or None. Five extra calls are worth it where a limit is about to be waived."""
    over = any(((p.get("intent") or {}).get("meta") or {}).get("over_limit") for p in ps)
    return "over a soft limit" if over else None


def _load(p: Path) -> dict:
    try:
        return json.loads(p.read_text())
    except Exception:  # noqa: BLE001
        return {}


def _evidence(state: Path, ctx: dict, mk: dict) -> dict:
    heat, live = _load(state / "heat.json"), _load(state / "scorecard_live.json")
    return {
        "technician": dict(technical=ctx.get("technical"), index=mk.get("index")),
        "analyst": dict(business=ctx.get("business"), earnings=ctx.get("earnings"), headlines=ctx.get("headlines")),
        "risk": dict(totalRisk={k: heat.get(k) for k in ("total", "totalPct", "held", "working", "waiting", "gap",
                                                          "gapPct", "caps", "headline", "greeks", "unprotected")
                                if k in heat},
                     youHold=ctx.get("youHold"), marketStatus=mk.get("status"), sleeves=mk.get("sleeves"),
                     account=mk.get("realAccount"), heatLine=mk.get("totalRisk"), greeks=mk.get("bookGreeks")),
        "quant": dict(similarPastCases=ctx.get("similarPastCases"), realRecord=live.get("summary") or live.get("groups"),
                      indicators=mk.get("indicators"), economy=mk.get("economy")),
    }


def _ask(cfg, name: str, system: str, user: str, searches: int = 0, post=None) -> dict:
    from .ai import call, parse_json
    try:
        r = call(cfg, f"team_{name}", cfg.ai.review_model, system, user, searches=searches, max_tokens=1600, post=post)
        v = parse_json(r["text"], dict) or {}
        v["usd"] = r.get("usd", 0.0)
        return v
    except Exception as e:  # noqa: BLE001
        return dict(error=str(e)[:200])


def convene(cfg, sym: str, ps: list[dict], ctx: dict, mk: dict, proposal_text: str, why_big: str = "",
            post=None, log=print) -> dict:
    """Run the four specialists in parallel, then the red team. -> case file dict (+ text for the decider)."""
    state = Path(cfg.state_path)
    ev = _evidence(state, ctx, mk)
    jobs = {}
    with ThreadPoolExecutor(max_workers=4) as ex:
        for name, role in ROLE.items():
            user = (f"PROPOSAL\n{proposal_text}\n\nYOUR EVIDENCE ({name})\n"
                    + json.dumps(ev[name], default=str)[:9000] + "\n\nYour call.")
            jobs[name] = ex.submit(_ask, cfg, name, SPEC_SYSTEM.format(role=role), user,
                                   2 if name == "analyst" else 0, post)
    from .calib import weight
    specs, score, usd = {}, 0.0, 0.0
    for name, fut in jobs.items():
        v = fut.result()
        usd += float(v.get("usd") or 0)
        if v.get("error"):
            specs[name] = dict(error=v["error"])
            continue
        st = v.get("stance") if v.get("stance") in ("for", "against", "neutral") else "neutral"
        cf = min(0.99, max(0.5, float(v.get("confidence") or 0.5)))
        w = weight(state, f"team:{name}")
        sign = 1 if st == "for" else -1 if st == "against" else 0
        score += sign * (cf - 0.5) * 2 * w
        specs[name] = dict(stance=st, confidence=round(cf, 2), points=(v.get("points") or [])[:3],
                           killer=v.get("killer"), trust=w)
        try:
            from .decisions import record
            record(state, f"team:{name}", sym, "buy" if st == "for" else "no" if st == "against" else "note",
                   "; ".join(specs[name]["points"])[:400], refs=[p["id"] for p in ps], usd=v.get("usd"), conf=cf)
        except Exception:  # noqa: BLE001
            pass
    lean = "FOR the trade" if score > LEAN else "AGAINST the trade" if score < -LEAN else "split"
    red = {}
    if any("stance" in v for v in specs.values()):
        red = _ask(cfg, "redteam", RED_SYSTEM.format(lean=lean),
                   f"PROPOSAL\n{proposal_text}\n\nSPECIALISTS\n{json.dumps(specs, default=str)}\n\n"
                   f"EVIDENCE\n{json.dumps(ev, default=str)[:12000]}", 0, post)
        usd += float(red.get("usd") or 0)
        try:
            from .decisions import record
            if lean != "split" and not red.get("error"):
                record(state, "team:redteam", sym, "no" if score > 0 else "buy", str(red.get("case", ""))[:400],
                       refs=[p["id"] for p in ps], usd=red.get("usd"),
                       conf=0.5 + 0.5 * min(1.0, max(0.0, float(red.get("strength") or 0.5))))
        except Exception:  # noqa: BLE001
            pass
    lines = [f"AGENT TEAM CASE FILE ({why_big}) — weighted lean: {lean} (score {score:+.2f}; trust = each "
             "specialist's graded record, 1 = no record yet)"]
    for n, v in specs.items():
        if v.get("error"):
            lines.append(f"- {n}: (no answer: {v['error'][:80]})")
        else:
            lines.append(f"- {n} [{v['stance']}, {v['confidence']:.0%} sure, trust {v['trust']}]: "
                         + " | ".join(str(x) for x in v["points"])
                         + (f" — wrong if: {v['killer']}" if v.get("killer") else ""))
    if red and not red.get("error"):
        lines.append(f"- RED TEAM (strength {float(red.get('strength') or 0):.0%}): {red.get('case')} "
                     f"Would change if: {red.get('wouldChangeIf')}")
    lines.append("You decide. Weigh the specialists by their trust, take the red team seriously, and say in your note "
                 "which argument decided it.")
    log(f"team {sym}: {lean} ({score:+.2f}) ${usd:.3f}")
    return dict(lean=lean, score=round(score, 3), specialists=specs, red=red, usd=round(usd, 4),
                text="\n".join(lines))
