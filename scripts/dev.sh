#!/usr/bin/env bash
# Convenience wrapper: start the local stack and print the endpoints.
set -euo pipefail
cd "$(dirname "$0")/.."
make up PROFILES="${PROFILES:-}"
api_port="$(grep -E '^API_PORT=' .env 2>/dev/null | cut -d= -f2 || true)"
gw_port="$(grep -E '^GATEWAY_PORT=' .env 2>/dev/null | cut -d= -f2 || true)"
echo
echo "api      http://localhost:${api_port:-8000}/health   docs: /api/v1/docs"
echo "gateway  http://localhost:${gw_port:-8080}/health    docs: /v1/docs"
