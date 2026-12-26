#!/usr/bin/env bash
# Installs Vantage on a new server, from your machine. Run it once, after tools/setup_database.py:
#   deploy/setup.sh <server address> <SSH key file>
#
# The server: AWS Lightsail, Ubuntu 24.04, 2 GB ($12 a month). In its firewall (Networking, IPv4 and IPv6) delete the rule
# for HTTP and limit SSH to your own address. Nothing here needs another open port.
#
# Run it again any time: it renews the scripts, the timed jobs and the Docker setup. It never replaces the server's data or
# settings, nor the trading code after the first time (deploy/ship.sh does that, with the tests and Claude's cases).
set -euo pipefail
cd "$(dirname "$0")/.."
STATE=${VANTAGE_STATE:-.state}
HOST=${1:?usage: deploy/setup.sh <server address> <SSH key file>}
KEY=${2:?usage: deploy/setup.sh <server address> <SSH key file>}
[[ "$HOST" =~ ^[A-Za-z0-9.:-]+$ ]] || { echo "That is not a server address."; exit 1; }
[ -f "$KEY" ] || { echo "No SSH key at $KEY (Lightsail: Account > SSH keys > Download)."; exit 1; }
[ -f "$STATE/remote.json" ] || { echo "First the database: python3 tools/setup_database.py"; exit 1; }

umask 077
STATE=$(cd "$STATE" && pwd)
KEY=$(cd "$(dirname "$KEY")" && pwd)/$(basename "$KEY")
chmod 600 "$KEY"
# ship.sh, vantage-mcp.sh and you use it: ssh -F .state/ssh_config vantage
cat > "$STATE/ssh_config" <<EOF
Host vantage
  HostName $HOST
  User ubuntu
  IdentityFile "$KEY"
  IdentitiesOnly yes
  UserKnownHostsFile "$STATE/known_hosts"
  StrictHostKeyChecking accept-new
  ServerAliveInterval 30
EOF
on_server() { ssh -F "$STATE/ssh_config" vantage "$@"; }
export RSYNC_RSH="ssh -F '$STATE/ssh_config'"

on_server 'mkdir -p vantage/app/.state vantage/image && chmod 700 vantage'
rsync -a deploy/docker-compose.yml deploy/vantage.cron deploy/ibkr.cloud.json deploy/{install,login,paper-check,status,enable-live,standing}.sh \
  deploy/{set-ai-key,set-aws-key,set-db-url,test-claude}.sh deploy/{sentinel,watchdog,backup,dbcopy,apply-staged}.sh vantage:vantage/
rsync -a deploy/Dockerfile ibkr_bridge/requirements.txt vantage:vantage/image/
on_server 'test -s vantage/app/.state/remote.json' || rsync -a "$STATE/remote.json" vantage:vantage/app/.state/
if on_server 'test ! -f vantage/app/.installed'; then
  rsync -a --exclude __pycache__ ibkr_bridge vantage:vantage/app/
  python3 ibkr_bridge/reviewgate.py baseline
  on_server 'touch vantage/app/.installed'        # last, so an interrupted install is completed by the next run
else
  echo "The trading code on the server stays as it is (deploy/ship.sh updates it)."
fi
on_server 'bash vantage/install.sh'
touch "$STATE/RUNS_ON_SERVER"             # this machine leaves the work to the server from now on
on_server 'test -s vantage/gateway.env' && exit 0
echo
echo "Next, type the IBKR paper login on the server:"
echo "  ssh -t -F .state/ssh_config vantage vantage/login.sh"
