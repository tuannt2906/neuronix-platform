#!/usr/bin/env bash
# Same checks as CI's fast lane.
set -euo pipefail
cd "$(dirname "$0")/.."
exec make check
