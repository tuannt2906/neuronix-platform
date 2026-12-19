# Neuronix developer entry point. Run from Linux, macOS or WSL2 (see docs/development/local-environment.md).
# On Windows, clone inside WSL2 for speed. If the checkout is on /mnt/c anyway, the virtualenv is
# kept in the Linux home directory so that dependency installs stay fast.

SHELL := /bin/bash
.DEFAULT_GOAL := help

ifneq (,$(findstring /mnt/,$(CURDIR)))
export UV_PROJECT_ENVIRONMENT ?= $(HOME)/.venvs/neuronix-platform
export UV_LINK_MODE ?= copy
endif
export PATH := $(HOME)/.local/bin:$(PATH)

UV      ?= uv
RUN     := $(UV) run --frozen
COMPOSE := docker compose -f deploy/compose/compose.yaml $(if $(wildcard .env),--env-file .env,)
LONG_RUNNING := postgres redis s3 api gateway worker
# The worker starts model containers through the host's Docker socket, so its user needs the
# socket's group (compose.yaml: group_add). Falls back to 0, which works on Docker Desktop.
export DOCKER_GID ?= $(shell stat -c %g /var/run/docker.sock 2>/dev/null || echo 0)
PROFILES ?=
COMPOSE_PROFILES_ARGS := $(foreach p,$(PROFILES),--profile $(p))

.PHONY: help setup up down logs ps bootstrap fmt lint typecheck imports test test-integration test-all \
        check schema schema-check db-upgrade db-downgrade smoke-serving helm-check observability-check clean

help: ## Show this help
	@grep -E '^[a-zA-Z_-]+:.*?## ' $(MAKEFILE_LIST) | awk 'BEGIN{FS=":.*?## "}{printf "  \033[36m%-18s\033[0m %s\n",$$1,$$2}'

setup: ## Check tools, install dependencies, create .env
	@bash scripts/setup.sh

up: ## Build and start the core stack (PROFILES="registry observability" for extras)
	@test -f .env || cp .env.example .env
	# Name the long-running services: `--wait` fails on one-shot containers (migrate, s3-init) that exit 0.
	$(COMPOSE) $(COMPOSE_PROFILES_ARGS) up -d --build --wait $(LONG_RUNNING)

down: ## Stop the stack (data volumes are kept)
	$(COMPOSE) $(COMPOSE_PROFILES_ARGS) down

logs: ## Follow logs (SERVICE=api to filter)
	$(COMPOSE) logs -f $(SERVICE)

ps: ## Show stack status
	$(COMPOSE) ps

bootstrap: ## Create the first project and a platform-admin API key (printed once)
	$(COMPOSE) run --rm migrate bootstrap-admin

fmt: ## Auto-format
	$(RUN) ruff format .
	$(RUN) ruff check --fix .

lint: ## ruff + import-linter (architecture boundaries) + schema freshness
	$(RUN) ruff check .
	$(RUN) ruff format --check .
	$(RUN) lint-imports
	$(MAKE) --no-print-directory schema-check

typecheck: ## mypy
	$(RUN) mypy

test: ## Unit tests (no network, no Docker, no GPU)
	$(RUN) pytest tests/unit tests/contract -m "not integration" --disable-socket --allow-unix-socket -q

# Ryuk (the testcontainers reaper) fails to publish its port on Docker Desktop + WSL2; the fixtures
# stop their containers themselves. Override with TESTCONTAINERS_RYUK_DISABLED=false (CI does).
test-integration: export TESTCONTAINERS_RYUK_DISABLED ?= true
test-integration: ## Integration tests (needs Docker: testcontainers)
	$(RUN) pytest tests/integration tests/contract -m integration -q

test-all: test test-integration ## Unit + integration

check: lint typecheck test ## Fast lane, same as CI (lint + types + unit)

smoke-serving: ## End-to-end check of the running stack (NEURONIX_ADMIN_KEY=... make smoke-serving)
	$(RUN) python scripts/smoke_serving.py

helm-check: ## Lint and render both Helm charts and validate the manifests (needs Docker)
	@bash scripts/helm-check.sh

observability-check: ## promtool on the alert rules and Prometheus config, and the Compose profile (needs Docker)
	@bash scripts/observability-check.sh

schema: ## Regenerate configs/clusters/schema.json from the ClusterProfile model
	$(RUN) neuronix clusters schema --output configs/clusters/schema.json

schema-check:
	@$(RUN) neuronix clusters schema --output configs/clusters/schema.json --check

db-upgrade: ## Apply migrations to the database in NEURONIX_DATABASE_URL
	$(RUN) neuronix db upgrade

db-downgrade: ## Revert one migration
	$(RUN) neuronix db downgrade

clean: ## Remove caches
	rm -rf .pytest_cache .mypy_cache .ruff_cache .hypothesis .coverage htmlcov
