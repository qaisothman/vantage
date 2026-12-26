#!/bin/bash
# Daily copy of the system's memory (.state: orders db, alerts, plans, Claude's logs).
# Cron 04:30 server time. Keeps 14 days in ~/vantage/backups, and sends the memory off the box to Supabase
# (`python -m ibkr_bridge offbox`, 7 days; restore with `offbox restore YYYY-MM-DD out.tar.gz`).
set -euo pipefail
cd ~/vantage
[ -s gateway.env ] || exit 0          # nothing to copy before the first login.sh
mkdir -p backups
day=$(date -u +%Y-%m-%d)
# consistent copy of the live SQLite store first (a raw tar of a db being written can be torn)
docker compose exec -T daily python -c "
import sqlite3
for n in ('ibkr.db', 'bridge.db'):
    try:
        s = sqlite3.connect('/app/.state/' + n); d = sqlite3.connect('/app/.state/' + n + '.bak'); s.backup(d); d.close(); s.close()
    except Exception as e:
        print(n, e)
" || true
# tar exits 1 when a live file changes while it reads (the stream writes every 2 s). That is fine for a backup, so the
# exit code is caught: under `set -e` it would stop the script before the local log line and the off-box copy.
rc=0
tar -czf "backups/state-$day.tar.gz" -C app --warning=no-file-changed --exclude='.state/*.db' \
    --exclude='.state/analysis/daily.json' --exclude='.state/*/hist*.pkl' --exclude='.state/*/frames-*.pkl' .state || rc=$?
if [ "$rc" -gt 1 ]; then
  echo "$(date -u +%FT%TZ) backup tar FAILED rc=$rc" >> backups/backup.log
fi
ls -1t backups/state-*.tar.gz | tail -n +15 | xargs -r rm -f
echo "$(date -u +%FT%TZ) backup ok $(du -h backups/state-$day.tar.gz | cut -f1)" >> backups/backup.log
# off-box copy of the memory (orders db + state that can't be rebuilt) to Supabase, 7 days kept (offbox.py)
if docker compose exec -T daily python -m ibkr_bridge offbox >> backups/backup.log 2>&1; then
  echo "$(date -u +%FT%TZ) offbox ok" >> backups/backup.log
else
  echo "$(date -u +%FT%TZ) offbox FAILED" >> backups/backup.log
fi
