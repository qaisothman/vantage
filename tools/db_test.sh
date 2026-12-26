#!/bin/bash
# Builds the database from nothing in a throwaway container with Supabase's own Postgres, and runs supabase/tests.
# Needs Docker. No Supabase project or account is used, and nothing is left behind.
set -euo pipefail
cd "$(dirname "$0")/.."
IMG=${DB_IMAGE:-public.ecr.aws/supabase/postgres:17.6.1.127}
C=vantage-dbtest-$$
trap 'docker rm -f "$C" "$C-api" >/dev/null 2>&1 || true' EXIT
docker run -d --name "$C" --network none -e POSTGRES_PASSWORD=test "$IMG" >/dev/null
sql() { docker exec -i "$C" psql -h 127.0.0.1 -U "${AS:-postgres}" -d postgres -X -q -v ON_ERROR_STOP=1 "$@"; }
# the image restarts once after its own setup: wait until its health check and a query both pass
for _ in $(seq 1 60); do
  [ "$(docker inspect -f '{{.State.Health.Status}}' "$C" 2>/dev/null)" = healthy ] && sql -c 'select 1' >/dev/null 2>&1 && break
  sleep 1
done
AS=supabase_admin sql < supabase/tests/stand_in.sql                        # what the other Supabase services add to a project
for f in supabase/migrations/*.sql; do sql -1 < "$f"; done
fail=0
for t in supabase/tests/database/*.test.sql; do
  out=$(sql -At < "$t" 2>&1) || { echo "$out" | tail -5; fail=1; }
  bad=$(grep -E '^(not ok|# |ERROR|Bail)' <<<"$out" || true)
  echo "$(basename "$t"): $(grep -cE '^ok' <<<"$out" || true) passed"
  [ -z "$bad" ] || { echo "$bad"; fail=1; }
done
# what the functions do, called by the server's own client
VANTAGE_TEST_DB="$C" "${PYTHON:-.venv/bin/python}" -m pytest -q -p no:cacheprovider ibkr_bridge/tests/test_database.py || fail=1
# the access rules, tried through Supabase's API server
AS=supabase_admin sql -c "alter role authenticator login password 'test'"
sql -c "select private.set_bridge_secret(email, repeat('s', 40)) from auth.users limit 1" >/dev/null
docker run -d --name "$C-api" --network "container:$C" -e PGRST_DB_URI=postgres://authenticator:test@127.0.0.1/postgres \
  -e PGRST_DB_SCHEMAS=public -e PGRST_DB_ANON_ROLE=anon "${API_IMAGE:-public.ecr.aws/supabase/postgrest:v14.5}" >/dev/null
for _ in $(seq 1 30); do [ "$(docker exec "$C" curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1:3000/)" = 200 ] && break; sleep 0.5; done
VANTAGE_TEST_API="$C" "${PYTHON:-.venv/bin/python}" -m pytest -q -p no:cacheprovider ibkr_bridge/tests/test_setup_database.py || fail=1
exit $fail
