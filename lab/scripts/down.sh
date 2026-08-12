#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")/.."

ENGINE="$(command -v podman >/dev/null 2>&1 && echo podman || echo docker)"

# Note: no -v, so the downloaded model volume survives. Use
#   podman compose down -v
# if you also want to discard the model and start completely fresh.
"${ENGINE}" compose down
echo "==> lab stopped (downloaded model kept)"
