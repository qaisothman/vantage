#!/usr/bin/env bash
# The one way to put code on the live server.
#   1. runs the whole test suite; any failure = nothing is shipped
#   2. market hours (09:25 to the close + 5 min New York, trading days by ibkr_bridge.mcal) = deploy freeze: the code is STAGED in ~/vantage/app/.staged and
#      the server's apply-staged.sh (cron, every 5 min) runs the tests again there and installs it after the close.
#      --force installs at once (a fix that can't wait). It never skips Claude's cases, see below.
#   3. otherwise rsyncs ibkr_bridge/ (no tests / caches) + the server scripts (watchdog, sentinel, backup, apply-staged)
#   4. restarts `stream` when stream.py / liveview.py / mcal.py changed (the watcher + protect restart themselves)
#   5. writes ~/vantage/deploys.log on the server (who, when, files changed, test count)
# Usage: deploy/ship.sh [--force] [--skip-tests]   (after deploy/setup.sh, which wrote .state/ssh_config)
set -euo pipefail
cd "$(dirname "$0")/.."
SSH="ssh -F ${VANTAGE_STATE:-.state}/ssh_config"
PY=.venv/bin/python; [ -x "$PY" ] || PY=python3
FORCE=0; SKIP=0
for a in "$@"; do case "$a" in --force) FORCE=1 ;; --skip-tests) SKIP=1 ;; esac; done
[ -f "${VANTAGE_STATE:-.state}/ssh_config" ] || { echo "First install the server: deploy/setup.sh"; exit 1; }

tests="skipped"
if [ "$SKIP" -eq 0 ]; then
  out=$("$PY" -m pytest ibkr_bridge/tests -q -p no:cacheprovider 2>&1 | tail -3) || { echo "$out"; echo "Tests failed — nothing shipped."; exit 1; }
  tests=$(echo "$out" | grep -Eo '[0-9]+ passed' | head -1)
  echo "tests: $tests"
fi

# Order / stop code that changed since the last INDEPENDENT review is not shipped (reviewgate.py): tests written by
# the code's author share the author's blind spots. --force skips the check and the log says so.
review="ok"
if [ "$FORCE" -eq 0 ]; then
  "$PY" ibkr_bridge/reviewgate.py check || { echo "Nothing shipped. (--force ships without the review.)"; exit 4; }
else
  "$PY" ibkr_bridge/reviewgate.py check >/dev/null 2>&1 || review="SKIPPED"
  [ "$review" = "SKIPPED" ] && echo "--force: shipping order / stop code WITHOUT an independent review"
fi

# host scripts: not trading code, always current
rsync -a -e "$SSH" deploy/{install,login,paper-check,status,enable-live,standing}.sh deploy/{set-ai-key,set-aws-key,set-db-url,test-claude}.sh \
  deploy/{sentinel,watchdog,backup,dbcopy,apply-staged}.sh vantage:vantage/

ny_dow=$(TZ=America/New_York date +%u); ny_hm=$(TZ=America/New_York date +%H%M)
# The freeze follows the market calendar (holidays not frozen, half days end 13:05); the weekday rule applies only
# if the calendar can't be read
frozen=$("$PY" -m ibkr_bridge.mcal freeze 0925 2>/dev/null) || frozen=""
if [ -z "$frozen" ]; then
  frozen=0; [ "$ny_dow" -le 5 ] && [ "$ny_hm" -ge 0925 ] && [ "$ny_hm" -le 1605 ] && frozen=1
fi
if [ "$FORCE" -eq 0 ] && [ "$frozen" = "1" ]; then
  $SSH vantage 'mkdir -p ~/vantage/app/.staged/ibkr_bridge'
  rsync -az --delete --exclude __pycache__ -e "$SSH" ibkr_bridge/ "vantage:vantage/app/.staged/ibkr_bridge/"
  $SSH vantage "echo \"$(date -u +%FT%TZ) by=$(whoami) local-tests=$tests\" > ~/vantage/app/.staged/READY"
  echo "Deploy freeze (New York $ny_hm): staged — the server tests it again and installs it after the close."
  exit 0
fi

# What Claude reads, its cases and its models must have passed all cases (trial_gate.py) before they are installed. The
# cases run on the server, where the Claude key lives, on the code uploaded to ~/vantage/app/.gate (nothing runs from
# there). A version that passed before costs nothing. --force does not skip this.
# rc 0 = passed · 1 = a case failed · 3 = no valid result (Claude unreachable, budget used). Only 0 installs.
$SSH vantage 'mkdir -p ~/vantage/app/.gate/ibkr_bridge'
rsync -az --delete --exclude __pycache__ --exclude tests -e "$SSH" ibkr_bridge/ "vantage:vantage/app/.gate/ibkr_bridge/"
set +e
gout=$($SSH vantage 'cd ~/vantage && docker compose exec -T -w /app/.gate daily env PYTHONPATH=/app/.gate python -m ibkr_bridge replay gate' 2>&1); grc=$?
set -e
echo "$gout" | tail -40
if [ "$grc" -ne 0 ]; then
  what="no valid result from Claude's cases"; [ "$grc" -eq 1 ] && what="Claude failed a case"
  $SSH vantage "echo \"$(date -u +%FT%TZ) by=$(whoami) NOT shipped: $what\" >> ~/vantage/deploys.log"
  echo "Nothing shipped: $what."; exit "$grc"
fi

changed=$(rsync -azi --delete --exclude __pycache__ --exclude tests -e "$SSH" ibkr_bridge/ "vantage:vantage/app/ibkr_bridge/" |
          awk '/^<f|^.deleting/ {print $2}' | tr '\n' ' ')
$SSH vantage 'rm -f ~/vantage/app/.staged/READY'      # this ship is newer than anything staged
if echo "$changed" | grep -Eq 'stream.py|liveview.py|mcal.py'; then
  $SSH vantage 'cd ~/vantage && docker compose restart stream >/dev/null 2>&1' && echo "restarted stream"
fi
$SSH vantage "echo \"$(date -u +%FT%TZ) by=$(whoami) tests=$tests force=$FORCE review=$review files: ${changed:-none}\" >> ~/vantage/deploys.log"
echo "shipped: ${changed:-no changes}"
