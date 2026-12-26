#!/usr/bin/env bash
# Standing approvals — only you run this. Lets Vantage approve THESE kinds of real-money orders without your tap.
# Every one still runs the full risk re-check on fresh account data and is logged as "standing approval (<rule>)".
# New risky ideas (swings, option buys, anything over a limit) always wait for your tap.
#   exits    closes that reduce risk: profit-taking buy-backs, spread closes, plan/stop exits (not guard panic closes, not rolls)
#   ladders  the other rungs of a buy ladder once YOU approved one rung of it
#   claude   the system's buys that Claude reviewed today and said OK (or fixed) — Claude decides, you get a push
set -euo pipefail
cd ~/vantage
ask() { local a; read -rp "$1 [y/n]: " a; [[ "$a" =~ ^[Yy] ]] && echo true || echo false; }
echo "Standing approvals for the real account. Answer y/n for each rule."
EXITS=$(ask "exits   — auto-approve risk-reducing closes")
LADDERS=$(ask "ladders — auto-approve the other rungs of a ladder you approved")
CLAUDE=$(ask "claude  — let Claude approve the system's buys it reviewed as OK (daily limit below applies)")
read -rp "Max NEW money auto-approved per day in USD [5000]: " DAY; DAY=${DAY:-5000}
[[ "$DAY" =~ ^[0-9]+$ ]] || { echo "numbers only"; exit 1; }
read -rp "Type YES to save these standing approvals: " OK
[ "$OK" = "YES" ] || { echo "cancelled"; exit 1; }
python3 - "$EXITS" "$LADDERS" "$CLAUDE" "$DAY" <<'PY'
import json, sys
e, l, c, day = sys.argv[1:]
p = "ibkr.json"
cfg = json.load(open(p))
b = lambda x: x == "true"
cfg["standing"] = {"exits": b(e), "ladders": b(l), "claude": b(c), "day_usd": float(day)}
json.dump(cfg, open(p, "w"), indent=2)
print("standing:", cfg["standing"])
PY
docker compose restart watch protect stream daily >/dev/null
echo "Done — Vantage restarted with these standing approvals. Run this again any time to change or turn them off."
