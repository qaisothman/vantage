#!/bin/bash
# Vantage: save the Supabase database connection for the weekly database copy (dbcopy.sh). Run by the owner on the server:
#   ~/vantage/set-db-url.sh
# Writes ~/vantage/db.env (chmod 600, readable by this user only). The password is typed here and never shown.
set -euo pipefail
cd ~/vantage
umask 077
echo "Supabase dashboard -> the Vantage project -> Connect (top of the page) -> Session pooler."
echo "Copy the connection string shown there (it has [YOUR-PASSWORD] in it; that's fine)."
read -r -p "Paste it here: " URI
read -r -s -p "Database password (not shown while you type): " PW; echo
[ -n "$PW" ] || { echo "No password typed — nothing saved."; exit 1; }
URI="$URI" PW="$PW" python3 - <<'PY' > db.env.new
import os, sys, urllib.parse as u
raw = os.environ["URI"].strip().strip('"').strip("'")
# split by hand: the dashboard's "[YOUR-PASSWORD]" placeholder has brackets, which urlsplit reads as an IPv6 host
scheme, _, rest = raw.partition("://")
userinfo, at, hostpart = rest.rpartition("@")
if not at:
    userinfo, hostpart = "", rest
p = u.urlsplit("x://" + hostpart)
host = p.hostname or ""
if scheme not in ("postgres", "postgresql") or not (host.endswith(".supabase.com") or host.endswith(".supabase.co")):
    sys.exit("That doesn't look like a Supabase connection string (postgresql://...supabase.com:5432/postgres).")
if not host.endswith(".pooler.supabase.com"):
    sys.exit("That's the direct address (IPv6 only, which the copy's containers can't reach). "
             "Pick 'Session pooler' under Connect and copy that string instead.")
user =u.unquote(userinfo.split(":", 1)[0])
if not user:
    sys.exit("The connection string has no user name (it should start postgresql://postgres.<project>:...).")
pw = u.quote(os.environ["PW"], safe="")
port = p.port or 5432
db = (p.path or "/postgres").lstrip("/") or "postgres"
url = f"postgresql://{u.quote(user, safe='.')}:{pw}@{host}:{port}/{db}?sslmode=require"
print("# written by set-db-url.sh — read by dbcopy.sh. Never share this file.")
print(f"DB_URL='{url}'")
sys.stderr.write(f"Address: {host}:{port}, user {user}\n")
PY
chmod 600 db.env.new
mv db.env.new db.env
unset PW URI
echo "Saved ~/vantage/db.env (only this user can read it). Testing the connection..."
T=$(mktemp -d)
# shellcheck disable=SC1091
. ./db.env
if ( cd "$T" && DO_NOT_TRACK=1 timeout 600 ~/vantage/bin/supabase db dump --remote="$DB_URL" --role-only -f roles.sql ) > "$T/out" 2>&1 \
   && [ -s "$T/roles.sql" ]; then
  echo "Connection works."
else
  echo "The connection didn't work:"
  grep -v "new version\|recommend updating" "$T/out" | sed -E 's#://[^@/ ]*@#://***@#g' | tail -5
  echo "Check the password (Supabase -> Database -> Settings -> Reset database password if you don't have it;"
  echo "nothing else in Vantage uses it) and run ~/vantage/set-db-url.sh again."
  rm -rf "$T"; exit 1
fi
rm -rf "$T"
read -r -p "Make the first full copy now (a few minutes)? [Y/n] " go
if [ "${go:-Y}" != "n" ] && [ "${go:-Y}" != "N" ]; then
  ~/vantage/dbcopy.sh && echo "Done:" || echo "It didn't pass:"
  tail -3 ~/vantage/backups/dbcopy.log
fi
echo "From now on it runs every Sunday at 05:00 UTC by itself."
