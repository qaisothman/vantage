#!/usr/bin/env bash
# cron (every 10 min): restart IB Gateway when the bridge can't reach it twice in a row;
# job health (jobhealth.py, run in the `daily` container so a frozen watcher can't hide it):
# stale jobs + data checks -> push; RESTART_WATCH -> restart the frozen watcher.
cd ~/vantage || exit 0
[ -s gateway.env ] || exit 0          # nothing runs before the first login.sh
out=$(docker compose exec -T watch timeout 120 python -m ibkr_bridge health 2>/dev/null | tail -1)
echo "$(date -u +%FT%TZ) $out" >> ~/vantage/watchdog.log
case "$out" in RESTART*) docker compose restart ib-gateway >/dev/null 2>&1 ;; esac
jh=$(docker compose exec -T daily timeout 150 python -m ibkr_bridge jobhealth 2>&1 | tail -1)
echo "$(date -u +%FT%TZ) jobhealth: $jh" >> ~/vantage/watchdog.log
case "$jh" in RESTART_WATCH*) docker compose restart watch >/dev/null 2>&1 ;; esac
# Claude may ask for a restart of a frozen part (sysctl.request_restart -> .state/restart_request.json):
# only watch / stream / protect, never ib-gateway (its re-login needs the owner's phone). sysctl limits it to once an hour each.
req=~/vantage/app/.state/restart_request.json
if [ -f "$req" ]; then
  for svc in watch stream protect; do
    if grep -q "\"$svc\"" "$req"; then
      docker compose restart "$svc" >/dev/null 2>&1
      echo "$(date -u +%FT%TZ) restarted $svc on Claude's request: $(cat "$req" | head -c 300)" >> ~/vantage/watchdog.log
    fi
  done
  rm -f "$req"
fi
