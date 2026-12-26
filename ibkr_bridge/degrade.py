"""The degrade ladder: what the system does when Claude cannot be reached.

Claude checks every automatic real-money order (autojudge.gate). When every call fails (for example, the API's monthly limit
is used up), the system follows the ladder below. tests/test_degrade.py holds one test per rung, so the ladder cannot drift
from the code.

  ACTS    protection keeps working on rules, and says so ("Claude unavailable — emergency rule acted")
  WAITS   anything that opens risk, or is a judgement call, waits for the owner's tap; nothing is hidden
  SKIPPED Claude's own texts don't appear until it is back

With a second route set up (AIConfig.fallback = aws, ai.route) none of this happens while that route answers.
"""
from __future__ import annotations

ACTS, WAITS, SKIPPED = "acts", "waits", "skipped"

LADDER = [
    dict(id="ibkr_stops", level=ACTS, what="Stops resting at IBKR",
         how="They live at the broker. No part of Vantage, and no Claude call, is needed for them to fire."),
    dict(id="emergency_exits", level=ACTS, what="Emergency exits: the crash protocol, the night stop, a stop that "
                                                "gapped through its limit, a plan's exit rule",
         how="autojudge.judge: an emergency rule with Claude unreachable is approved by the rule itself; the order "
             "says 'Claude unavailable — emergency rule acted'."),
    dict(id="crash_plan", level=ACTS, what="The crash protocol's plan",
         how="crash.run: no answer from Claude's crash plan -> the rules decide, and the push says the rules "
             "acted."),
    dict(id="raise_stop", level=ACTS, what="A plan's stop raised to its exit line",
         how="autojudge.judge_adjust with an emergency rule: the raise goes through; stops still only move up."),
    dict(id="restore_stop", level=ACTS, what="A missing stop put back (shares held with no stop at IBKR)",
         how="executor.cycle proposes the planned stop; rule 'executor_restore' is an emergency at the last check, so it "
             "is placed (standing 'exits' on) even when Claude can't be reached. Never on top of a working sale, never "
             "after the owner's Reject or Claude's no that day, never lower than the stop that was resting."),
    dict(id="auto_orders", level=WAITS, what="Every other automatic order: new buys, option trades, "
                                             "ordinary sales and stop moves",
         how="autojudge.gate in Bridge.approve refuses them: 'Claude unavailable — waits for your "
             "tap'. The owner's tap sends any of them."),
    dict(id="reviews", level=WAITS, what="Order reviews",
         how="ai.review_pending stops at the first failure; with no review 'ok' from today the standing rules place "
             "nothing new (standing.sure_gate). The orders stay in Orders for the owner's tap."),
    dict(id="desk", level=WAITS, what="Ideas on Claude's desk",
         how="desk.run: Claude failing releases every idea to Orders — never hidden."),
    dict(id="alerts", level=WAITS, what="Alerts Claude would have acted on (tripwires, news, guard)",
         how="agentic.dispatch falls back to plain pushes, each labelled with why Claude didn't act."),
    dict(id="chat", level=SKIPPED, what="The chat and Claude's part of a trade check",
         how="ai.ask raises a plain error the owner sees in the app; the checks made by code still show."),
    dict(id="products", level=SKIPPED, what="Briefs, the weekly review, headline triage",
         how="Each job logs the failure and runs again at its next slot; headlines fall back to keyword rules."),
]


def rungs(level: str | None = None) -> list[dict]:
    return [r for r in LADDER if level is None or r["level"] == level]


def text() -> str:
    """The ladder in plain words (system check, chat, the prompt of whoever asks 'what if Claude is down')."""
    out = ["WHEN CLAUDE CANNOT BE REACHED:"]
    for level, title in ((ACTS, "Still acts (rules)"), (WAITS, "Waits for your tap"), (SKIPPED, "Skipped until it is back")):
        out.append(title + ":")
        out += [f"- {r['what']}" for r in rungs(level)]
    return "\n".join(out)


def push_text(error: str | None, second_route: str | None) -> str:
    """Body of the 'Claude is unreachable' push."""
    acts = "; ".join(r["what"].split(":")[0].lower() for r in rungs(ACTS))
    return (f"Claude did not answer ({str(error or 'no detail')[:160]}).\n"
            f"Still protected by rules: {acts}.\n"
            "Everything that opens risk now waits for your tap in Orders; briefs and the chat are off "
            "until it answers.\n"
            + ("Second route: " + second_route + "." if second_route else "The second route (AWS) is being tried.")
            + "\nOut of credit: console.anthropic.com → Plans & Billing. Monthly limit used up: Settings → Limits.")
