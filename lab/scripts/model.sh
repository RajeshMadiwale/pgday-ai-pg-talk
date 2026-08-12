#!/usr/bin/env bash
# Pull the demo model into the lab's Ollama service.
#
# Run this once, well before the talk: it downloads a couple of gigabytes.
# The model is kept in a named volume, so it survives ./scripts/down.sh only
# if you drop the -v flag there; re-run this script if it disappears.
set -euo pipefail

cd "$(dirname "$0")/.."

ENGINE="$(command -v podman >/dev/null 2>&1 && echo podman || echo docker)"
MODEL="${OLLAMA_MODEL:-llama3.2:3b}"

echo "==> starting the ollama service"
"${ENGINE}" compose up -d ollama

echo "==> pulling ${MODEL}"
"${ENGINE}" exec pgday-evidence-ollama ollama pull "${MODEL}"

echo "==> restarting the agent so it picks the model up"
"${ENGINE}" compose up -d agent

echo "==> done"
curl -fsS "http://127.0.0.1:${AGENT_PORT:-8797}/api/health" || true
echo
