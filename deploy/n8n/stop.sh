#!/usr/bin/env bash
# stop.sh — stop n8n. Flows, credentials and history stay in the n8n_data volume.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")"
docker compose stop
echo "n8n is stopped. Data is kept."
