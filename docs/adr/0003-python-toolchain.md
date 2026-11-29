# ADR-0003: Python toolchain and core libraries

**Status:** Accepted · **Date:** 2026-11-29

## Context
The spec mandates Python, FastAPI, Pydantic, type hints, structured logging and async where beneficial. The project needs reproducible environments locally (Windows via WSL2), in CI and in images.

## Decision

| Concern | Choice |
|---|---|
| Python | 3.12 (pinned in `.python-version` and the Dockerfile) |
| Dependency and env management | `uv` with `uv.lock` committed |
| Lint and format | `ruff` (lint + format) |
| Types | `mypy`, strict for `*/domain.py`, `*/ports.py` and `router/`, standard elsewhere |
| Architecture lint | `import-linter` |
| Web | FastAPI and Uvicorn. `uvloop` and `httptools` in images |
| Validation and config | Pydantic v2 and `pydantic-settings` |
| DB | SQLAlchemy 2.x async, `asyncpg` and Alembic |
| HTTP client | `httpx` (async, streaming). `respx` for tests |
| Redis | `redis-py` (asyncio) |
| Logging | `structlog`, JSON in production and console in development |
| CLI | Typer |
| Tests | `pytest`, `pytest-asyncio`, `testcontainers`, `hypothesis` (for policies and the state machine) |
| Load tests | Locust, with custom TTFT and TPOT measurement |
| Secrets scanning | `gitleaks` (pre-commit and CI) |

Library choices for S3 (`aioboto3`, or `boto3` in a thread), Kubernetes (`kubernetes_asyncio` or `lightkube`) and MLflow (REST through `httpx` vs the `mlflow` client) are made **inside their adapter** in the relevant phase. Each is recorded as a note on this ADR.

## Consequences
Fast and reproducible installs. One linter. The async stack is end-to-end, with no sync DB calls on the gateway path.

## Alternatives considered
Poetry and pip-tools (slower, and more tools to manage), black with flake8 (replaced by ruff), and Django (too heavy, and its async story is weaker).
