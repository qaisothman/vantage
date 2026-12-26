#!/usr/bin/env bash
# Sends small orders to the PAPER account, cancels them, and checks that IBKR treats them as the order code expects
# (ibkr_bridge/papercheck.py). login.sh runs it. Run it again after a new Gateway version or a change of the order code.
cd ~/vantage || exit 1
exec docker compose exec -T daily python -m ibkr_bridge papercheck "$@"
