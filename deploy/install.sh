#!/usr/bin/env bash
# On the server, started by deploy/setup.sh. Installs what is missing: Docker, swap, the Supabase CLI, the images and the timed
# jobs. Safe to run again.
set -euo pipefail
cd ~/vantage
[ "$(id -u)" = 1000 ] || { echo "Log in as the server's first user (ubuntu). The containers run with its number, 1000."; exit 1; }
umask 077
chmod 700 ./*.sh
mkdir -p app/.state bin backups secrets gateway
chmod 600 app/.state/remote.json

if ! docker compose version >/dev/null 2>&1; then       # from Ubuntu's own packages, so the system keeps them up to date
  for _ in $(seq 1 10); do sudo apt-get update -q && break; sleep 20; done      # a new server is still updating itself
  sudo apt-get -o DPkg::Lock::Timeout=600 install -yq docker.io docker-compose-v2 docker-buildx rsync
fi
sudo usermod -aG docker "$(id -un)"
if [ -z "$(swapon --show --noheadings)" ]; then         # 2 GB of memory is enough on a normal day; this is the reserve
  sudo fallocate -l 2G /swapfile && sudo chmod 600 /swapfile && sudo mkswap /swapfile >/dev/null && sudo swapon /swapfile
  grep -q '^/swapfile' /etc/fstab || echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab >/dev/null
fi

[ -f ibkr.json ] || cp ibkr.cloud.json ibkr.json         # port, risk limits. The real account is not in it, so it is off.
[ -f gateway.env ] || touch gateway.env                  # empty until login.sh: the timed jobs wait for it
for f in ibkr_password ibkr_password_paper; do [ -f "secrets/$f" ] || touch "secrets/$f"; done

# The weekly copy of the database uses Supabase's CLI. One exact version, checked against its published checksum.
CLI=3.8.0
case "$(uname -m)" in
  x86_64) A=amd64 SUM=2400039a779e802bd6b347e153162b6bc22e9961d160e3fabe14d032a9dffc96 ;;
  *) A=arm64 SUM=d2486d8b98861b051b54a68f6e8dfa79248d30eb3cf4902f6e980749324abe90 ;;
esac
if [ "$(bin/supabase --version 2>/dev/null)" != "$CLI" ]; then
  T=$(mktemp -d bin/new.XXXXXX)
  curl -fsSL -o "$T/cli.tgz" "https://github.com/supabase/cli/releases/download/v$CLI/supabase_${CLI}_linux_$A.tar.gz"
  echo "$SUM  $T/cli.tgz" | sha256sum -c --quiet || { echo "The Supabase CLI's checksum is wrong. Nothing was installed from it."; exit 1; }
  tar -xzf "$T/cli.tgz" -C bin
  rm -rf "$T"
fi

if grep -qs '^AWS_ACCESS_KEY_ID=' ai.env; then echo 'anthropic[aws]>=1.0' >> image/requirements.txt; fi      # set-aws-key.sh was used
sudo docker compose build --quiet daily                  # the four parts share this image
sudo docker compose pull --quiet ib-gateway
sudo install -m 644 -o root -g root vantage.cron /etc/cron.d/vantage
if [ -s gateway.env ]; then
  sudo docker compose up -d --no-deps watch protect stream daily
  echo "Renewed. The parts run with the new setup. The IB Gateway was not touched: login.sh starts a new version of it."
else
  echo "Installed. Nothing trades yet: the services start with the IBKR paper login."
fi
