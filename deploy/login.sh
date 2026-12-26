#!/usr/bin/env bash
# The IBKR login of the server. Run it on the server, as often as needed:
#   ~/vantage/login.sh           paper account (the setup needs only this one)
#   ~/vantage/login.sh --real    adds the real account's login. It is read by the gateway only; trading there stays off until
#                                enable-live.sh turns it on.
# The passwords go to ~/vantage/secrets, which only this user can read. They are in no setting, log or image.
set -euo pipefail
cd "$(dirname "$0")"
umask 077
mkdir -p secrets gateway
chmod 700 secrets gateway
REAL=0; [ "${1:-}" = "--real" ] && REAL=1

setting() { [ -f gateway.env ] && sed -n "s/^$1=//p" gateway.env || true; }
ask() {   # $1 = which account -> U, P
  read -rp "IBKR $1 username: " U
  [[ "$U" =~ ^[A-Za-z0-9._-]+$ ]] || { echo "That isn't a username. Nothing was changed."; exit 1; }
  read -rsp "IBKR $1 password (not shown): " P; echo
  [ -n "$P" ] || { echo "No password typed. Nothing was changed."; exit 1; }
}

if [ "$REAL" = 1 ]; then
  PU=$(setting TWS_USERID_PAPER)
  [ -n "$PU" ] || { echo "First the paper login: ~/vantage/login.sh"; exit 1; }
  ask REAL-account
  printf '%s' "$P" > secrets/ibkr_password
  printf 'TRADING_MODE=both\nTWS_USERID=%s\nTWS_USERID_PAPER=%s\n' "$U" "$PU" > gateway.env
  echo 'GATEWAY_MEMORY=2200m' > .env                # a second gateway runs next to the paper one
  echo "Approve the login on your phone (IBKR Mobile) within 3 minutes."
elif [ "$(setting TRADING_MODE)" = both ]; then      # the real account's login stays as it is
  ask PAPER
  RU=$(setting TWS_USERID); REAL=1
  printf '%s' "$P" > secrets/ibkr_password_paper
  printf 'TRADING_MODE=both\nTWS_USERID=%s\nTWS_USERID_PAPER=%s\n' "$RU" "$U" > gateway.env
  echo "Approve the real account's login on your phone (IBKR Mobile) within 3 minutes."
else
  ask PAPER
  printf '%s' "$P" > secrets/ibkr_password_paper
  printf '%s' "$P" > secrets/ibkr_password
  printf 'TRADING_MODE=paper\nTWS_USERID=%s\nTWS_USERID_PAPER=%s\n' "$U" "$U" > gateway.env
fi
unset P
chmod 600 gateway.env secrets/*

since=$(date -u +%Y-%m-%dT%H:%M:%SZ)
docker compose up -d --force-recreate ib-gateway
echo "Waiting for IBKR (up to 4 minutes) ..."
want=$((1 + REAL))
for _ in $(seq 1 "${LOGIN_TRIES:-48}"); do
  log=$(docker compose logs --no-log-prefix --since "$since" ib-gateway 2>&1 || true)
  got=$(grep -c "Login has completed" <<<"$log" || true)
  [ "$got" -ge "$want" ] && { ok=1; break; }
  sleep 5
done
if [ -z "${ok:-}" ]; then
  echo "The login is not complete. The last lines of the gateway:"
  grep -iE "login|second factor|password|failed|error" <<<"$log" | tail -5 || true
  if [ "$REAL" = 0 ]; then                            # no more tries with a wrong password: IBKR locks the user after a few
    docker compose stop ib-gateway
    : > gateway.env                                   # "not logged in": the timed jobs leave the gateway alone
  fi
  echo "Run this again if the username or password was wrong."
  exit 1
fi
docker compose up -d
echo "Logged in. Checking how IBKR treats orders, on the paper account (about a minute):"
./paper-check.sh || { echo "Run ~/vantage/paper-check.sh again when that is solved."; exit 1; }
echo "Everything at a glance: ~/vantage/status.sh"
