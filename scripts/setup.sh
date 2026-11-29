#!/usr/bin/env bash
# Check prerequisites, install dependencies and prepare local configuration.
set -euo pipefail
cd "$(dirname "$0")/.."

export PATH="$HOME/.local/bin:$PATH"
missing=0
need() {
  if ! command -v "$1" >/dev/null 2>&1; then
    echo "MISSING  $1  -  $2" >&2
    missing=1
  else
    echo "ok       $1"
  fi
}

need git "https://git-scm.com"
need make "sudo apt install make   (WSL2/Ubuntu)"
need docker "Docker Desktop with the WSL2 backend (Windows) or Docker Engine (Linux)"
need uv "pipx install uv   or   pip install --user uv   or   https://docs.astral.sh/uv/"
if [ "$missing" -ne 0 ]; then
  echo "Install the missing tools, then re-run: make setup" >&2
  exit 1
fi

if docker compose version >/dev/null 2>&1; then
  echo "ok       docker compose"
else
  echo "MISSING  docker compose v2" >&2
  exit 1
fi

case "$PWD" in
  /mnt/*)
    echo "note     checkout is on /mnt/*: the virtualenv will live in \$HOME/.venvs/neuronix-platform." >&2
    echo "         For best performance clone into the WSL filesystem (for example ~/src)." >&2
    ;;
esac

uv sync --frozen 2>/dev/null || uv sync
[ -f .env ] || { cp .env.example .env; echo "created  .env (local-only values)"; }

if [ -d .git ]; then
  uv run pre-commit install
fi

echo
echo "Setup complete. Next: make check   then   make up"
