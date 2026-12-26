#!/bin/sh
# The second route to Claude (ibkr_bridge/ai.py route()): when the main Anthropic API is down or its
# monthly limit is used up, requests go through Claude Platform on AWS instead (same models, billed through AWS).
# Run ON THE SERVER: ~/vantage/set-aws-key.sh        (typed by the owner; nothing here is stored in the repo)
# You need, from the AWS console: an access key of an IAM user/role allowed to call Claude Platform on AWS, the
# region (e.g. us-east-1) and your Claude workspace id. They are stored only in ~/vantage/ai.env (mode 600).
# What it does: 1) saves the four values  2) adds the Anthropic SDK with AWS support to the image and rebuilds the
# Vantage services (never the IB Gateway)  3) turns the route on (ai.fallback = aws)  4) tests it.
set -e
cd "$(dirname "$0")"
printf "AWS access key id: "; read AKID
case "$AKID" in A???????????????*) ;; *) echo "That doesn't look like an AWS access key id."; exit 1;; esac
printf "AWS secret access key (input hidden): "; stty -echo; read ASEC; stty echo; echo
[ -n "$ASEC" ] || { echo "No secret entered."; exit 1; }
printf "AWS region (e.g. us-east-1): "; read AREG
[ -n "$AREG" ] || { echo "No region entered."; exit 1; }
printf "Claude workspace id: "; read AWSP
[ -n "$AWSP" ] || { echo "No workspace id entered."; exit 1; }
umask 077
touch ai.env
grep -v -E '^(AWS_ACCESS_KEY_ID|AWS_SECRET_ACCESS_KEY|AWS_REGION|ANTHROPIC_AWS_WORKSPACE_ID)=' ai.env > ai.env.new || true
{
  printf 'AWS_ACCESS_KEY_ID=%s\n' "$AKID"
  printf 'AWS_SECRET_ACCESS_KEY=%s\n' "$ASEC"
  printf 'AWS_REGION=%s\n' "$AREG"
  printf 'ANTHROPIC_AWS_WORKSPACE_ID=%s\n' "$AWSP"
} >> ai.env.new
mv ai.env.new ai.env
chmod 600 ai.env
unset ASEC
grep -q '^anthropic\[aws\]' image/requirements.txt || echo 'anthropic[aws]>=1.0' >> image/requirements.txt
SERVICES=$(docker compose config --services | grep -v '^ib-gateway$' | tr '\n' ' ')
echo "Rebuilding: $SERVICES(the IB Gateway is not touched)"
docker compose build daily
docker compose up -d --no-deps --force-recreate $SERVICES
sleep 5
docker compose exec -T daily python - <<'PY'
import json
from pathlib import Path
from ibkr_bridge.config import load_config
p = Path(load_config().state_path) / "overrides.json"
d = json.loads(p.read_text()) if p.exists() else {}
d.setdefault("ai", {})["fallback"] = "aws"
p.write_text(json.dumps(d, indent=1))
from ibkr_bridge import ai
cfg = load_config()
print("second route:", ai.fallback_ready(cfg) or "ready")
try:
    r = ai._post_aws(cfg, {"model": cfg.ai.fast_model, "max_tokens": 16, "messages": [{"role": "user", "content": "ping"}]})
    print("AWS route test: OK —", "".join(b.get("text", "") for b in r.get("content") or [])[:40])
except Exception as e:
    print("AWS route test FAILED:", str(e)[:300])
    print("The route stays configured; fix the credentials / IAM policy / workspace id and run this script again,")
    print("or turn it off: remove \"fallback\" from ~/vantage/app/.state/overrides.json")
PY
echo "Done. Vantage -> System check shows 'claude:down' only when BOTH routes fail."
