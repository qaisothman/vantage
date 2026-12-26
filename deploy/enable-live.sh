#!/usr/bin/env bash
# Turns the REAL account on for the server — only you run this. Nothing else can change it.
#   shield : read the real account, guard it every 2 minutes, push alerts, prepare closes (you tap each one). No new trades.
#   full   : shield + the strategy's trades on the real account, sized by the live rules (a trade loses at most 1% at its
#            stop, income up to 25%, no new trades after a 20% loss). Every new trade waits for your tap unless its kind
#            is allowed in standing.sh.
#   off    : back to paper only.
set -euo pipefail
cd ~/vantage
read -rp "Mode (shield / full / off): " MODE
case "$MODE" in shield|full|off) ;; *) echo "type shield, full or off"; exit 1;; esac
ACCT=""
if [ "$MODE" != "off" ]; then
  grep -qx 'TRADING_MODE=both' gateway.env || { echo "First the real account's login: ~/vantage/login.sh --real"; exit 1; }
  docker compose up -d --no-deps daily >/dev/null 2>&1 || true      # so it names the Gateway version of the current setup
  ./paper-check.sh --valid || { echo "First the paper check has to pass: ~/vantage/paper-check.sh"; exit 1; }
  read -rp "Your REAL IBKR account id (starts with U): " ACCT
  [[ "$ACCT" =~ ^U[0-9]+$ ]] || { echo "That isn't a real-account id (U1234567)"; exit 1; }
  python3 - <<'PY'
import json
on = [k for k, v in (json.load(open("ibkr.json")).get("standing") or {}).items() if v is True]
print("Orders that go out without your tap (standing.sh): " + (", ".join(on) or "none"))
PY
  read -rp "Type YES to let Vantage connect to real account $ACCT in '$MODE' mode: " OK
  [ "$OK" = "YES" ] || { echo "cancelled"; exit 1; }
fi
python3 - "$MODE" "$ACCT" <<'PY'
import json, sys
mode, acct = sys.argv[1], sys.argv[2]
p = "ibkr.json"
cfg = json.load(open(p))
if mode == "off":
    cfg.pop("live", None)
else:
    cfg["live"] = {"enabled": True, "account": acct, "host": "ib-gateway", "port": 4003, "client_id": 27,
                   "sleeve_enabled": mode == "full"}
json.dump(cfg, open(p, "w"), indent=2)
print("live:", cfg.get("live", "off"))
PY
docker compose restart watch protect stream daily >/dev/null
echo "Done — Vantage restarted in '$MODE' mode."
