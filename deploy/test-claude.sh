#!/usr/bin/env bash
# Claude's 30 cases, three times each, with the real Claude on a simulated IBKR. Claude is off on this server until the installed
# version has passed them. An update runs them by itself (ship.sh); a version that passed is never tested again.
cd ~/vantage || exit 1
echo "This runs Claude's 30 cases, three times each. Your Anthropic account pays for it, and it stops at \$24."
read -rp "Type YES to run them now: " OK
[ "$OK" = "YES" ] || { echo "Nothing was run. Claude stays off until ~/vantage/test-claude.sh has passed."; exit 1; }
docker compose exec -T daily python -m ibkr_bridge replay gate || { echo "Claude stays off. The cases that didn't pass are above."; exit 1; }
why=$(docker compose exec -T daily python -c 'from ibkr_bridge import ai, config; print(ai.why_off(config.load_config()) or "")')
[ -z "$why" ] || { echo "Claude is off: $why"; exit 1; }
echo "Claude is on."
