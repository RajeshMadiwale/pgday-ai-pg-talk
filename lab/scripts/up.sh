#!/usr/bin/env bash
# Bring up the live lab: PostgreSQL, the case-file agent, Prometheus, Grafana,
# the slide deck, and the offline backup simulator.
set -euo pipefail

cd "$(dirname "$0")/.."

if command -v podman >/dev/null 2>&1; then
  ENGINE="podman"
elif command -v docker >/dev/null 2>&1; then
  ENGINE="docker"
else
  cat <<'EOF'
No container engine found.

Install Podman (brew install podman && podman machine init && podman machine start)
or Docker, then run this script again.

Slides on their own:  cd ../slides && python3 -m http.server 8795
Backup simulator:     cd simulator && SIM_PORT=8796 python3 server.py
EOF
  exit 1
fi

echo "==> building and starting with ${ENGINE}"
"${ENGINE}" compose up -d --build

echo "==> waiting for PostgreSQL"
for _ in $(seq 1 40); do
  if "${ENGINE}" exec pgday-evidence-pg pg_isready -U postgres -d pgday >/dev/null 2>&1; then
    break
  fi
  sleep 1
done

echo "==> waiting for the case-file agent"
for _ in $(seq 1 40); do
  if curl -fsS "http://127.0.0.1:${AGENT_PORT:-8797}/api/health" >/dev/null 2>&1; then
    break
  fi
  sleep 1
done

MODEL_STATE=$(curl -fsS "http://127.0.0.1:${AGENT_PORT:-8797}/api/health" 2>/dev/null || echo '{}')

cat <<EOF

  Live console (demo here) → http://127.0.0.1:${AGENT_PORT:-8797}
  Grafana dashboard        → http://127.0.0.1:${GRAFANA_PORT:-3001}/d/pgai
  Prometheus               → http://127.0.0.1:${PROM_PORT:-9091}
  Slides                   → http://127.0.0.1:${SLIDES_PORT:-8795}
  Offline backup simulator → http://127.0.0.1:${SIM_PORT:-8796}
  PostgreSQL               → postgres://postgres:pgday@127.0.0.1:${PG_PORT:-55432}/pgday

  Agent health: ${MODEL_STATE}

  If the model shows offline, either:
    ollama serve && ollama pull ${OLLAMA_MODEL:-llama3.2:3b}      (on this machine)
    ./scripts/model.sh                                            (in a container)
  The demo still works without it, using the deterministic fallback.

EOF
