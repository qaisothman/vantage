#!/usr/bin/env bash
# Fast watchdog (cron every minute on the server, outside every container). It checks:
#   watcher heartbeat (.state/watch_heartbeat, written every loop) older than 6 min  -> restart `watch`
#   protect heartbeat (.state/protect_heartbeat, every 5-15 s) older than 3 min       -> restart `protect`
#   live prices (.state/stream/quotes.json) older than 4 min in regular hours        -> restart `stream`
# Each at most once per 15 minutes; everything is logged to ~/vantage/sentinel.log. jobhealth.py (every 10 min)
# still reports the problem and Claude's dispatcher sees it (get_system).
cd ~/vantage || exit 0
[ -s gateway.env ] || exit 0          # nothing runs before the first login.sh
STATE=~/vantage/app/.state
now=$(date +%s)
ny_dow=$(TZ=America/New_York date +%u)          # 1..7 (Mon..Sun)
ny_hm=$(TZ=America/New_York date +%H%M)
log() { echo "$(date -u +%FT%TZ) $*" >> ~/vantage/sentinel.log; }

age() { [ -f "$1" ] && echo $(( now - $(stat -c %Y "$1") )) || echo 999999; }

restart() {   # $1 = service
  local mark="$STATE/.sentinel-$1"
  if [ -f "$mark" ] && [ $(( now - $(stat -c %Y "$mark") )) -lt 900 ]; then return; fi
  touch "$mark"
  docker compose restart "$1" >/dev/null 2>&1
  log "restarted $1 ($2)"
}

# The owner's "Log in to IBKR" tap in the app (health.request_login): restart the gateway -> IBKR sends the
# approval to the owner's phone. The request file is removed either way; once per 10 minutes.
LREQ="$STATE/gateway_login_request.json"
if [ -f "$LREQ" ]; then
  if [ $(( now - $(stat -c %Y "$LREQ") )) -lt 900 ]; then
    docker compose restart ib-gateway >/dev/null 2>&1
    echo "{\"ts\": $now, \"at\": \"$(date -u +%FT%TZ)\"}" > "$STATE/gateway_login_done.json"
    log "restarted ib-gateway (Log in tap in the app)"
  fi
  rm -f "$LREQ"
fi

# the watcher runs every day, all day (it idles at night but still writes its heartbeat each loop)
hb=$(age "$STATE/watch_heartbeat")
if [ "$hb" -gt 360 ]; then restart watch "heartbeat ${hb}s old"; fi

# the protect process (protect.py): 5-15 s tick, heartbeat every tick. A frozen protect still holds
# its lock, so the watcher can't take over — restart it after 3 min (each pass refreshes the heartbeat) (only when the service exists).
if docker compose ps --services 2>/dev/null | grep -qx protect; then
  ph=$(age "$STATE/protect_heartbeat")
  if [ "$ph" -gt 180 ]; then restart protect "heartbeat ${ph}s old"; fi
fi

# live prices: weekdays 09:31-16:00 New York (holidays: the stream itself stays quiet, quotes may age — skip on
# IBKR-closed days via the calendar file written by the stream)
if [ "$ny_dow" -le 5 ] && [ "$ny_hm" -ge 0931 ] && [ "$ny_hm" -le 1600 ]; then
  today=$(TZ=America/New_York date +%F)
  if ! grep -q "\"$today\": \"closed\"" "$STATE/calendar/ibkr.json" 2>/dev/null; then
    q=$(age "$STATE/stream/quotes.json")
    if [ "$q" -gt 240 ]; then restart stream "quotes ${q}s old"; fi
  fi
fi
