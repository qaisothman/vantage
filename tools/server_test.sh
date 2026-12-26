#!/bin/bash
# Runs the timed jobs and the status check on Linux, in a throwaway container without network. `docker` and `systemctl` in there
# are stand-ins that write down what they were asked. Any Debian with bash, flock and free will do; this one has them all. Needs
# Docker. No server is used, and nothing is left behind.
set -euo pipefail
cd "$(dirname "$0")/.."
exec docker run --rm --network none -v "$PWD/deploy:/deploy:ro" -v "$PWD/tools/server_test_inside.sh:/test.sh:ro" --entrypoint bash \
  "${LINUX_IMAGE:-postgres:16}" /test.sh
