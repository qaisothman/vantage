#!/usr/bin/env bash
# The second half of a staged deploy (host cron, every 5 minutes).
# During market hours ship.sh doesn't touch the live code (deploy freeze 09:25 to the close + 5 min New York, trading days): it uploads
# to ~/vantage/app/.staged/ and drops a READY file. After the close this script
#   1. runs the full test suite ON THE SERVER against the staged code (inside the `daily` container),
#   2. only if everything passes, copies it over the live code (the watcher and protect restart themselves on the
#      change; the price stream is restarted when its files changed),
#   3. logs the result to ~/vantage/deploys.log and leaves a note in the app's inbox.
# A failed run keeps the live code as it was and renames READY to FAILED-<time>.
# --dry: run the server tests on the staged code and show what would change, any time, without installing.
cd ~/vantage || exit 0
S=~/vantage/app/.staged
DRY=0; [ "${1:-}" = "--dry" ] && DRY=1
[ -f "$S/READY" ] || { [ "$DRY" -eq 1 ] && echo "nothing staged"; exit 0; }
ny_dow=$(TZ=America/New_York date +%u); ny_hm=$(TZ=America/New_York date +%H%M)
# Market open by the calendar (holidays install at once, half days after 13:05); weekday rule as fallback
frozen=$(cd ~/vantage/app && python3 -m ibkr_bridge.mcal freeze 0915 2>/dev/null) || frozen=""
if [ -z "$frozen" ]; then
  frozen=0; [ "$ny_dow" -le 5 ] && [ "$ny_hm" -ge 0915 ] && [ "$ny_hm" -le 1605 ] && frozen=1
fi
if [ "$DRY" -eq 0 ] && [ "$frozen" = "1" ]; then exit 0; fi   # market open
exec 9>~/vantage/.apply-staged.lock
flock -n 9 || exit 0
log() { echo "$(date -u +%FT%TZ) $*" >> ~/vantage/deploys.log; }
note() {   # $1 title, $2 body — silent row in the app's inbox (kind system)
  docker compose exec -T -w /app daily python -c "
import sys
from ibkr_bridge.config import load_config
from ibkr_bridge.remote import load_remote
r = load_remote(load_config())
r and r.alert(sys.argv[1], sys.argv[2], 'SYSTEM', 'normal', kind='system', push=False)
" "$1" "$2" >/dev/null 2>&1
}
meta=$(head -c 300 "$S/READY")
out=$(docker compose exec -T -w /app/.staged daily env PYTHONPATH=/app/.staged \
      python -m pytest ibkr_bridge/tests -q -p no:cacheprovider 2>&1 | tail -3)
passed=$(echo "$out" | grep -Eo '[0-9]+ passed' | head -1)
if [ "$DRY" -eq 1 ]; then
  echo "server tests: $(echo "$out" | tail -1)"
  echo "would change: $(rsync -ain --exclude __pycache__ --exclude tests "$S/ibkr_bridge/" ~/vantage/app/ibkr_bridge/ | awk '/^>f/ {print $2}' | tr '\n' ' ')"
  exit 0
fi
if [ -z "$passed" ] || echo "$out" | grep -Eq '[0-9]+ (failed|error)'; then
  mv "$S/READY" "$S/FAILED-$(date -u +%Y%m%dT%H%M)"
  log "staged deploy NOT applied — server tests failed: $(echo "$out" | tr '\n' ' ' | head -c 300) [$meta]"
  note "Deploy held back" "The update staged during market hours failed its tests on the server, so the running code was left as it was. $(echo "$out" | tail -1)"
  exit 1
fi
# What Claude reads, its cases and its models must have passed all cases (trial_gate.py) before they are installed.
# rc 0 = passed (now or before) · 1 = a case failed · 3 = no valid result. Only 0 installs.
gout=$(docker compose exec -T -w /app/.staged daily env PYTHONPATH=/app/.staged python -m ibkr_bridge replay gate 2>&1); grc=$?
gline=$(echo "$gout" | grep 'replay gate:' | tail -1)
if [ "$grc" -ne 0 ]; then
  what="Claude gave no valid result on its cases"; mark=HELD
  [ "$grc" -eq 1 ] && what="Claude failed a case" && mark=FAILED
  mv "$S/READY" "$S/$mark-$(date -u +%Y%m%dT%H%M)"
  log "staged deploy NOT applied: $what: $(echo "$gout" | grep -E 'FAIL|n/a|- ' | tr '\n' ' ' | head -c 500) [$meta]"
  note "Deploy held back" "$what, so the running code was left as it was. $gline"
  exit 1
fi
log "${gline:-replay gate: passed}"
changed=$(rsync -ai --delete --exclude __pycache__ --exclude tests "$S/ibkr_bridge/" ~/vantage/app/ibkr_bridge/ |
          awk '/^>f|^.deleting/ {print $2}' | tr '\n' ' ')
if echo "$changed" | grep -Eq 'stream.py|liveview.py|mcal.py'; then
  docker compose restart stream >/dev/null 2>&1
fi
rm -f "$S/READY"
log "staged deploy applied after the close: tests=$passed files: ${changed:-none} [$meta]"
note "Update installed after the close" "Files: ${changed:-none}. Server tests: $passed."
