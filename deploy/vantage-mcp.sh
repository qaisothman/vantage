#!/usr/bin/env bash
# Vantage tools for any Claude on this Mac (MCP over SSH stdio — no public endpoint; this SSH key is the only way in).
#   Claude Code:     claude mcp add vantage -- /path/to/vantage/deploy/vantage-mcp.sh
#   Claude Desktop:  Settings -> Developer -> Edit Config -> "mcpServers": {"vantage": {"command": "<this file>"}}
# Read everything + prepare proposals / alerts / tripwires that wait for the owner's tap (mcp_server.py).
DIR="$(cd "$(dirname "$0")/.." && pwd)"
exec ssh -F "$DIR/.state/ssh_config" -o StrictHostKeyChecking=yes -o BatchMode=yes -o LogLevel=ERROR vantage \
     'cd ~/vantage && exec docker compose exec -T daily python -m ibkr_bridge mcp'
