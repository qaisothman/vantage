#!/usr/bin/env bash
# Claude on the server (ibkr_bridge/ai.py). Run ON THE SERVER: ~/vantage/set-ai-key.sh
# Paste your Anthropic API key (platform.claude.com > API keys). It is stored only in ~/vantage/ai.env, which only this user can
# read. Claude starts when the installed version has passed its cases: test-claude.sh, which comes next.
set -euo pipefail
cd ~/vantage
read -rsp "Anthropic API key (not shown): " KEY; echo
[[ "$KEY" == sk-ant-* ]] || { echo "That doesn't look like an Anthropic key (sk-ant-...). Nothing was changed."; exit 1; }
umask 077
{ grep -sv '^ANTHROPIC_API_KEY=' ai.env || true; printf 'ANTHROPIC_API_KEY=%s\n' "$KEY"; } > ai.env.new     # keeps set-aws-key.sh's lines
mv ai.env.new ai.env
unset KEY
docker compose up -d --force-recreate watch protect daily
echo "Saved."
./test-claude.sh
