#!/usr/bin/env bash
# Create the sandbox network (no route to the internet) and start the
# allow-list proxy on it, also attached to the default bridge for its own
# egress. Idempotent. Then set, for the bot:
#   ARCHBOT_AGENT_CONTAINER_NETWORK=archbot-sandbox
#   ARCHBOT_SANDBOX_EGRESS_PROXY=http://archbot-egress:3128
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
docker build -q --build-arg REGISTRY="${REGISTRY:-}" -t archbot-egress:latest "$HERE" >/dev/null
docker network inspect archbot-sandbox >/dev/null 2>&1 || docker network create --internal archbot-sandbox >/dev/null
if ! docker ps --format '{{.Names}}' | grep -qx archbot-egress; then
  docker rm -f archbot-egress >/dev/null 2>&1 || true
  docker run -d --name archbot-egress --restart unless-stopped --network bridge archbot-egress:latest >/dev/null
  docker network connect archbot-sandbox archbot-egress
fi
echo "egress proxy up: http://archbot-egress:3128 on network archbot-sandbox"
