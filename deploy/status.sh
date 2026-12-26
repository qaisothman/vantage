#!/usr/bin/env bash
# One look at everything:  ~/vantage/status.sh   (from your machine: ssh -F .state/ssh_config vantage vantage/status.sh)
# It reads only. Exit code 1 = something needs you.
cd ~/vantage || exit 1
bad=0
row() { printf '  %-5s %-16s %s\n' "$1" "$2" "$3"; [ "$1" != FAIL ] || bad=1; }     # ok | off | FAIL

[ -s gateway.env ] || { row FAIL "IBKR login" "not typed yet: ~/vantage/login.sh"; exit 1; }
up=$(docker compose ps --status running --services 2>/dev/null)
for s in $(docker compose config --services 2>/dev/null | sort); do
  if grep -qx "$s" <<<"$up"; then row ok "$s" "running"; else row FAIL "$s" "not running: docker compose logs --tail 50 $s"; fi
done
docker compose exec -T daily timeout 120 python -m ibkr_bridge serverstatus || bad=1

if [ -f /etc/cron.d/vantage ] && systemctl is-active -q cron; then row ok "Timed jobs" "installed"
else row FAIL "Timed jobs" "missing: run deploy/setup.sh again"; fi
last=$(ls -1t backups/state-*.tar.gz 2>/dev/null | head -1)
if [ -z "$last" ]; then row off "Backup" "none yet, the first comes at 04:30 UTC"
elif [ -n "$(find "$last" -mtime +1)" ]; then row FAIL "Backup" "the last one is from $(date -u -r "$last" +%F): backups/backup.log"
else row ok "Backup" "$(date -u -r "$last" +'%F %H:%M') UTC"; fi
if [ -f db.env ]; then row ok "Database copy" "weekly"; else row off "Database copy" "turn on with ~/vantage/set-db-url.sh"; fi

read -r total avail < <(free -m | awk '/^Mem:/ {print $2, $7}')
swap=$(free -m | awk '/^Swap:/ {print $3}')
if [ "$avail" -lt 150 ]; then row FAIL "Memory" "only $avail of $total MB free, $swap MB of swap in use: take the 4 GB server"
else row ok "Memory" "$avail of $total MB free, $swap MB of swap in use"; fi
full=$(df --output=pcent / | tail -1 | tr -dc 0-9)
if [ "$full" -gt 85 ]; then row FAIL "Disk" "$full% full"; else row ok "Disk" "$full% full"; fi
exit $bad
