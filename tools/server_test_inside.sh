#!/bin/bash
# Inside the container of tools/server_test.sh.
set -uo pipefail
export HOME=/home/ubuntu
V=$HOME/vantage; ST=$V/app/.state; ASKED=/tmp/asked
mkdir -p "$V" "$ST/stream" /etc/cron.d "$V/backups"; cp /deploy/*.sh /deploy/docker-compose.yml "$V"; : > "$ASKED"
cat > /usr/local/bin/docker <<'EOF'
#!/bin/bash
echo "$*" >> /tmp/asked
case "$*" in
  *"--status running --services"*) cat /tmp/running ;;
  *"config --services"*|*"ps --services"*) printf '%s\n' ib-gateway watch protect stream daily ;;
  *"ibkr_bridge health"*) echo "${HEALTH:-OK paper=up live=up}" ;;
  *"ibkr_bridge jobhealth"*) echo "${JOBS:-ok}" ;;
  *serverstatus*) echo "  ok    IBKR paper       connected"; exit "${INSIDE:-0}" ;;
esac
EOF
printf '#!/bin/bash\nexit 0\n' > /usr/local/bin/systemctl
chmod +x /usr/local/bin/*
printf '%s\n' ib-gateway watch protect stream daily > /tmp/running

n=0 bad=0
is() { n=$((n + 1)); if [ "$2" = "$3" ]; then echo "ok  $1"; else bad=1; echo "NOT OK  $1"; echo "    expected: $3"; echo "    got:      $2"; fi; }
restarts() { grep -E '^compose restart' "$ASKED" | sort | tr '\n' ';'; }
run() { : > "$ASKED"; "$V/$1" > /tmp/out 2>&1; rc=$?; }
fresh() { touch "$ST/watch_heartbeat" "$ST/protect_heartbeat" "$ST/stream/quotes.json"; }

run sentinel.sh;                       is "before the first login nothing is restarted" "$(restarts)" ""
echo TRADING_MODE=paper > "$V/gateway.env"
fresh; run sentinel.sh;                is "fresh heartbeats: nothing is restarted" "$(restarts)" ""
touch -d '4 minutes ago' "$ST/protect_heartbeat"
run sentinel.sh;                       is "protect is restarted after 3 minutes" "$(restarts)" "compose restart protect;"
run sentinel.sh;                       is "and not again within 15 minutes" "$(restarts)" ""
fresh; touch -d '7 minutes ago' "$ST/watch_heartbeat"
run sentinel.sh;                       is "the watcher is restarted after 6 minutes" "$(restarts)" "compose restart watch;"
fresh; echo '{}' > "$ST/gateway_login_request.json"
run sentinel.sh;                       is "a Log in tap restarts the Gateway" "$(restarts)" "compose restart ib-gateway;"
is "and the request is used up" "$(ls "$ST/gateway_login_request.json" 2>/dev/null)" ""

run watchdog.sh;                       is "healthy: the watchdog restarts nothing" "$(restarts)" ""
HEALTH="RESTART paper=down" run watchdog.sh; is "no IBKR connection: the Gateway is restarted" "$(restarts)" "compose restart ib-gateway;"
echo '{"part": "ib-gateway"}' > "$ST/restart_request.json"
run watchdog.sh;                       is "Claude can't restart the Gateway" "$(restarts)" ""

echo data > "$ST/orders.json"; run backup.sh
is "the daily copy has the data" "$(tar -tzf "$V"/backups/state-*.tar.gz 2>/dev/null | grep -c orders.json)" "1"
for i in $(seq 1 20); do touch -d "$i days ago" "$V/backups/state-2026-01-$(printf %02d "$i").tar.gz"; done
run backup.sh;                         is "14 daily copies stay" "$(ls "$V"/backups/state-*.tar.gz | wc -l | tr -d ' ')" "14"

run status.sh;                         is "status: without the timed jobs it fails" "$rc $(grep -c 'FAIL  Timed jobs' /tmp/out)" "1 1"
touch /etc/cron.d/vantage; run status.sh
is "status: everything is fine" "$rc $(grep -c FAIL /tmp/out)" "0 0"
grep -v stream /tmp/running > /tmp/r2; cp /tmp/r2 /tmp/running
run status.sh;                         is "status: names the part that stopped" "$rc $(grep -c 'FAIL  stream' /tmp/out)" "1 1"
INSIDE=1 run status.sh;                is "status: a failed connection fails it" "$rc" "1"

echo "$n checks"; exit $bad
