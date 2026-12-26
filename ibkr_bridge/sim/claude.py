"""Claude in the simulation: a fixed answer, or the real model.

`scripted` returns one fixed answer to each request it knows. The answers are written by hand and say so. Every other
request gets an error, as when Claude is down. `real` sends the request to Claude with a note about the made-up market.
"""
from __future__ import annotations

import json

SYMBOL = "MSFT"
PLAN = {
    "market": "Scripted answer. The market data is made up.",
    "updates": [], "watch": [],
    "plans": [{
        "symbol": SYMBOL, "grade": "B", "why": "Scripted answer: a close above the 20-day high.", "confirmations": [],
        "risks": "none given"}],
}
BRIEF = {
    "date": "2026-12-22", "headline": "Scripted brief: a quiet session, no reports from your names", "mood": "mixed",
    "sections": [
        {"key": "us_macro", "title": "Economy", "items": [
            {"title": "Factory orders", "summary": "Made up: orders grew for a third month.", "impact": "medium",
             "direction": "bullish", "tickers": [], "sectors": ["industrials"], "source": "Made up", "url": ""}]},
        {"key": "companies", "title": "Companies", "items": [
            {"title": "Microsoft raises its outlook", "summary": "Made up: cloud spending grows faster than planned.",
             "impact": "high", "direction": "bullish", "tickers": [SYMBOL], "sectors": ["technology"], "source": "Made up",
             "url": ""}]}],
    "forYourPositions": [],
    "watchToday": ["The swing desk looks for trades at 10:15 New York"], "notes": []}
WEEKLY = {
    "weekOf": "2026-12-14", "headline": "Scripted review: too few trades to judge a strategy", "overall": "keep",
    "sampleNote": "Under 15 closed trades a result says nothing.",
    "strategies": [{"name": "Swing", "verdict": "watch", "note": "No closed trades yet."}],
    "reviewerNote": "No reviews to compare with results yet.",
    "actions": ["Keep the size small until there are 15 closed trades."]}
NEWS = [{"i": i, "material": False, "direction": "neutral", "why": "Scripted answer: does not change a trade",
         "scope": "stock",
         "urgency": "fyi", "affects": []} for i in range(40)]
ANSWERS = {"SWING DESK": PLAN, "news desk": BRIEF, "weekly evaluator": WEEKLY,
           "filter headlines": NEWS}                             # words of the request -> its answer
NOTE = ("This is a simulation. The prices, volumes and history in the request are made up and don't match the real "
        "market: judge only what the request shows.")


def scripted(body: dict, key: str, timeout: float = 240) -> dict:
    system = body["system"][0]["text"]
    answer = next((a for words, a in ANSWERS.items() if words in system[:400]), None)
    if answer is None:
        raise RuntimeError(f"no scripted answer for: {system[:60]}")
    return {"content": [{"type": "text", "text": json.dumps(answer)}], "stop_reason": "end_turn",
            "usage": {"input_tokens": 0, "output_tokens": 0}}


def real(post):
    """-> `post` with the note added and web search removed: a search would find the real prices."""
    def send(body: dict, key: str, timeout: float = 240) -> dict:
        body = {k: v for k, v in body.items() if k != "tools"}
        return post({**body, "system": [*body["system"], {"type": "text", "text": NOTE}]}, key, timeout)
    return send
