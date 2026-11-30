#!/usr/bin/env bash
# Check the alert rules and Prometheus config with promtool, and the Compose profile, in throwaway
# containers (nothing is installed). Needs Docker. Run it with `make observability-check`.
set -euo pipefail
cd "$(dirname "$0")/.."
PROM="${PROMETHEUS_IMAGE:-prom/prometheus:v3.0.1}"
run() { docker run --rm -v "${PWD}/deploy/observability:/obs:ro" --entrypoint promtool "$PROM" "$@"; }

run check rules /obs/prometheus/rules/neuronix.rules.yml
run check config /obs/prometheus/prometheus.yml
docker compose -f deploy/compose/compose.yaml --profile observability --env-file .env.example config --quiet
echo "observability assets are valid"
