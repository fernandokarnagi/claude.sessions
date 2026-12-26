#!/usr/bin/env bash
# start.sh — start n8n in Docker and wait until it answers. Safe to run twice.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")"
URL="http://127.0.0.1:5678"

if ! docker info >/dev/null 2>&1; then
    echo "Docker is not running. Start Docker Desktop, then try again." >&2
    exit 1
fi
# Never generate a key here: a new key over existing data breaks n8n.
if ! grep -q '^N8N_ENCRYPTION_KEY=.' .env 2>/dev/null; then
    echo "deploy/n8n/.env has no N8N_ENCRYPTION_KEY. Restore it from your password manager." >&2
    exit 1
fi

docker compose up -d
# /healthz says yes before the webhooks are loaded; readiness waits for them.
for _ in $(seq 60); do
    if curl -fs --noproxy '*' -m 2 "$URL/healthz/readiness" >/dev/null 2>&1; then
        echo "n8n is running → $URL"
        exit 0
    fi
    sleep 1
done
echo "n8n did not answer within 60 seconds. Last log lines:" >&2
docker compose logs --tail 20 >&2
exit 1
