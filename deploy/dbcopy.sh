#!/bin/bash
# Weekly copy of the Vantage Supabase database (the Free plan has no automatic backups). Host cron, Sundays 05:00 UTC
# (Sunday 00:00 New York, markets closed; before the 06:00 UTC Lightsail snapshot, so the snapshot carries it too).
#
#   1. three files with Supabase's own CLI (`supabase db dump`, the method its docs give for moving a project):
#      roles.sql, schema.sql (tables, functions, RPCs, policies, triggers of public) and data.sql (every row,
#      incl. auth = the owner's sign-in account and cron = the scheduled database jobs; not public.bridge_backups, which
#      only holds copies of the server's own files that backup.sh already keeps here)
#   2. checks the copy is complete: the rows of the main tables in data.sql vs a live count taken just before
#   3. test restore: loads the three files into a throwaway local Supabase Postgres (same image the CLI used,
#      memory-capped so it can never push the trading containers out) and counts the same tables again
#   4. keeps 8 weekly copies in ~/vantage/backups/db (readable by ubuntu only), and writes the result to
#      .state/dbcopy/last.json -> the System check (jobhealth 'backup:db') says when a copy failed or is late
#
# The database address + password live ONLY in ~/vantage/db.env (chmod 600), written by ~/vantage/set-db-url.sh,
# typed by the owner. Nothing in this script prints them. To restore, see RESTORE.txt inside each copy.
set -uo pipefail
V=${VANTAGE_DIR:-$HOME/vantage}      # VANTAGE_DIR / DBCOPY_TEST: only for testing the script on a scratch folder
cd "$V" || exit 1
umask 077
mkdir -p backups/db
LOG=backups/dbcopy.log
CLI=${DBCOPY_CLI:-$HOME/vantage/bin/supabase}
KEEP=8
TABLES="bridge_proposals bridge_docs bridge_reviews trade_notifications journal_notes money_settings claude_decisions audit_events"
export DO_NOT_TRACK=1 SUPABASE_TELEMETRY_DISABLED=1

ts() { date -u +%FT%TZ; }
log() { echo "$(ts) $*" >> "$LOG"; }
hide() { sed -E 's#://[^@/ ]*@#://***@#g'; }        # never let an address with a password reach the log

# one copy at a time
exec 9>/tmp/vantage-dbcopy.lock
flock -n 9 || { log "already running"; exit 0; }

day=$(date -u +%Y-%m-%d)
W="backups/db/work-$day"
RC=""                                                # restore-test container, cleaned up on any exit
cleanup() {
  [ -n "$RC" ] && docker rm -f "$RC" >/dev/null 2>&1
  rm -rf "$W"
}
trap cleanup EXIT

# result -> host copy (backups/db/last.json) + the System check's copy (.state/dbcopy/last.json in the daily
# container; .state belongs to the container user, so it is written through docker)
mark() {   # mark ok|failed "why" [restore] [file] [sizeMb] [countsJson]
  python3 - "$@" <<'PY' > backups/db/last.json.new && mv backups/db/last.json.new backups/db/last.json
import json, sys, datetime
ok, why = sys.argv[1], sys.argv[2]
restore = sys.argv[3] if len(sys.argv) > 3 else ""
f = sys.argv[4] if len(sys.argv) > 4 else ""
size = float(sys.argv[5]) if len(sys.argv) > 5 and sys.argv[5] else None
counts = json.loads(sys.argv[6]) if len(sys.argv) > 6 and sys.argv[6] else {}
try:
    prev = json.load(open("backups/db/last.json"))
except Exception:
    prev = {}
now = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")
out = dict(at=now, ok=(ok == "ok"), why=why, restore=restore, file=f, sizeMb=size, counts=counts,
           okAt=now if ok == "ok" else prev.get("okAt"), okFile=f if ok == "ok" else prev.get("okFile"))
print(json.dumps(out, indent=1))
PY
  [ -n "${DBCOPY_TEST:-}" ] && return 0
  docker compose exec -T daily sh -c 'mkdir -p /app/.state/dbcopy && cat > /app/.state/dbcopy/last.json.tmp && mv /app/.state/dbcopy/last.json.tmp /app/.state/dbcopy/last.json' \
    < backups/db/last.json >/dev/null 2>&1 || log "couldn't hand the result to the System check (daily container down?)"
}
fail() { log "FAILED: $1"; mark failed "$1"; exit 1; }

[ -x "$CLI" ] || fail "the Supabase CLI is missing at $CLI"
[ -f db.env ] || { log "not set up yet: run ~/vantage/set-db-url.sh"; mark failed "not set up yet: run ~/vantage/set-db-url.sh on the server"; exit 0; }
chmod 600 db.env
# shellcheck disable=SC1091
. ./db.env
[ -n "${DB_URL:-}" ] || fail "db.env has no DB_URL: run ~/vantage/set-db-url.sh again"

rm -rf "$W"; mkdir -p "$W"
log "start"

dump() {   # dump <file> [flags...]  — Supabase CLI, read-only on the hosted database
  local f="$1"; shift
  ( cd "$W" && timeout 1800 "$CLI" db dump --remote="$DB_URL" "$@" -f "$f" ) > "$W/cli.out" 2>&1
  local rc=$?
  grep -v "new version\|recommend updating" "$W/cli.out" | hide | tail -5 | sed 's/^/    /' >> "$LOG"
  [ $rc -eq 0 ] && [ -s "$W/$f" ]
}

dump roles.sql --role-only || fail "roles dump didn't work (wrong password or address? see $LOG)"
dump schema.sql || fail "schema dump didn't work (see $LOG)"
grep -q 'CREATE TABLE IF NOT EXISTS "public"."bridge_proposals"' "$W/schema.sql" \
  || fail "schema.sql has no bridge_proposals table — the copy would be useless"

# the Postgres image the CLI used: also gives psql for the live count and the test restore
IMG=$(docker images --format '{{.Repository}}:{{.Tag}}' | grep -E 'supabase/postgres:[0-9]' | sort -V | tail -1)
[ -n "$IMG" ] || fail "can't find the Supabase Postgres image the CLI pulled"

COUNT_SQL="select t || ' ' || (xpath('/row/c/text()', query_to_xml(format('select count(*) as c from public.%I', t), false, true, '')))[1]::text
from unnest(string_to_array('$TABLES', ' ')) t where to_regclass('public.' || quote_ident(t)) is not null order by t;"

# live rows just before the data dump (new rows keep arriving, old ones get trimmed: judged with 3% room)
docker run --rm "$IMG" psql "$DB_URL" -X -At -v ON_ERROR_STOP=1 -c "$COUNT_SQL" > "$W/live.txt" 2> "$W/live.err" \
  || { hide < "$W/live.err" | tail -3 | sed 's/^/    /' >> "$LOG"; fail "couldn't count the live tables"; }

dump data.sql --data-only --use-copy -x public.bridge_backups || fail "data dump didn't work (see $LOG)"
grep -q '^COPY "public"."bridge_proposals"' "$W/data.sql" || fail "data.sql has no bridge_proposals rows"

# rows per table in data.sql (COPY blocks end with a line holding only \.)
awk '/^COPY "/ { split($2, p, "."); gsub(/"/, "", p[1]); gsub(/"/, "", p[2]); tb = p[1] "." p[2]; n = 0; inb = 1; next }
     inb && $0 == "\\." { print tb, n; inb = 0; next }
     inb { n++ }' "$W/data.sql" > "$W/file.txt"

short=""
while read -r t n; do
  f=$(awk -v k="public.$t" '$1 == k { print $2 }' "$W/file.txt"); f=${f:-0}
  if [ $(( f * 100 )) -lt $(( n * 97 )) ]; then short="$short $t($f of $n)"; fi
done < "$W/live.txt"
[ -z "$short" ] || fail "the copy is missing rows:$short"

# ---- test restore into a throwaway local Supabase Postgres (memory-capped; trading containers keep their memory)
restore="not run"
PW=$(python3 -c 'import secrets; print(secrets.token_hex(16))')
RC="vantage-dbcopy-test-$$"
if docker run -d --name "$RC" --memory 768m --memory-swap 1g -e POSTGRES_PASSWORD="$PW" \
     -v "$PWD/$W:/dump:ro" "$IMG" >/dev/null 2>"$W/restore.err"; then
  up=0
  for _ in $(seq 1 90); do
    if docker exec -e PGPASSWORD="$PW" "$RC" psql -h 127.0.0.1 -U postgres -d postgres -X -At -c 'select 1' >/dev/null 2>&1; then up=1; break; fi
    sleep 2
  done
  if [ $up -eq 1 ]; then
    sleep 5   # the image finishes its own setup scripts right after the first connection works
    # -u root: the copy's files are readable by ubuntu only (umask 077); psql reads them as the container's root
    docker exec -u root -e PGPASSWORD="$PW" "$RC" sh -c 'psql -h 127.0.0.1 -U postgres -d postgres -X -q -f /dump/roles.sql -f /dump/schema.sql -f /dump/data.sql' \
      > "$W/restore.out" 2>&1
    errs=$(grep -c 'ERROR' "$W/restore.out")
    docker exec -e PGPASSWORD="$PW" "$RC" psql -h 127.0.0.1 -U postgres -d postgres -X -At -c "$COUNT_SQL" > "$W/restored.txt" 2>>"$W/restore.out"
    bad=""
    while read -r t n; do
      f=$(awk -v k="public.$t" '$1 == k { print $2 }' "$W/file.txt"); f=${f:-0}
      r=$(awk -v k="$t" '$1 == k { print $2 }' "$W/restored.txt"); r=${r:-0}
      [ "$r" = "$f" ] || bad="$bad $t($r of $f)"
    done < "$W/live.txt"
    if [ -z "$bad" ]; then
      restore="ok"
      [ "$errs" -gt 0 ] && restore="ok ($errs errors in other tables, e.g. auth or cron parts a fresh test image lacks)"
    else
      restore="FAILED: restored rows differ:$bad ($errs errors)"
      grep 'ERROR' "$W/restore.out" | sort | uniq -c | sort -rn | head -5 | hide | sed 's/^/    /' >> "$LOG"
    fi
  else
    restore="FAILED: the test database didn't start"
    docker logs --tail 5 "$RC" 2>&1 | hide | sed 's/^/    /' >> "$LOG"
  fi
else
  restore="FAILED: couldn't start the test database ($(head -c 200 "$W/restore.err"))"
fi
docker rm -f "$RC" >/dev/null 2>&1; RC=""

# ---- package + keep 8
cat > "$W/RESTORE.txt" <<'TXT'
Vantage Supabase database copy (supabase db dump: roles, schema, data).

To restore into a NEW Supabase project (the project's own address and keys will be new):
  1. Create the project (same region). Database -> Extensions: turn on pg_cron, pg_net
     (and any other extension schema.sql creates).
  2. Dashboard -> Connect -> Session pooler: copy the connection string (with the new password), then:
       psql --single-transaction --variable ON_ERROR_STOP=1 \
            --file roles.sql --file schema.sql \
            --command 'SET session_replication_role = replica' --file data.sql \
            --dbname "<connection string>"
     (psql comes with any Postgres 17 install; on the server: docker run --rm -it -v "$PWD:/d" <supabase/postgres image> ...)
  3. Edge functions: deploy supabase/functions/* from the repo again and set their secrets.
  4. Auth: Authentication -> Providers -> Email on; the owner's account and its id come back with data.sql.
  5. Point the server (.state/remote.json: supabase_url, publishable_key) and the app (SupabaseConfig.swift,
     VantageShared.swift) at the new project's address and publishable key.
data.sql leaves out public.bridge_backups (copies of the server's own files, kept on the server anyway).
TXT
{ echo "live rows before the dump:"; cat "$W/live.txt"; echo; echo "rows in data.sql:"; cat "$W/file.txt"; } > "$W/counts.txt"
OUT="backups/db/vantage-db-$day.tar.gz"
tar -czf "$OUT" -C "$W" roles.sql schema.sql data.sql counts.txt RESTORE.txt || fail "couldn't pack the copy"
chmod 600 "$OUT"
ls -1t backups/db/vantage-db-*.tar.gz 2>/dev/null | tail -n +$((KEEP + 1)) | xargs -r rm -f
size=$(python3 -c "import os,sys; print(round(os.path.getsize(sys.argv[1]) / 1e6, 1))" "$OUT")
counts=$(python3 -c "
import json, sys
print(json.dumps({l.split()[0]: int(l.split()[1]) for l in open(sys.argv[1]) if len(l.split()) == 2}))" "$W/live.txt")

if [ "${restore#ok}" != "$restore" ]; then
  log "ok $OUT ${size} MB · test restore $restore"
  mark ok "copy made and test-restored" "$restore" "$OUT" "$size" "$counts"
else
  log "copy made $OUT ${size} MB but the test restore didn't pass: $restore"
  mark failed "copy made, but the test restore didn't pass: $restore" "$restore" "$OUT" "$size" "$counts"
  exit 1
fi
