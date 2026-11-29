# Testing

Spec §9 and ADR-0014: the core suite runs on a laptop without a GPU, without Kubernetes and without internet.

## Layers

| Layer | Location | Needs | Command | CI job |
|---|---|---|---|---|
| Unit | `tests/unit/<module>/` | nothing | `make test` | `unit` |
| Contract | `tests/contract/` (from Phase 3: one suite run against every adapter) | nothing, or Docker for real-backend variants | `make test` | `unit` |
| Integration | `tests/integration/` | Docker (Postgres 16 and Redis 7 via testcontainers) | `make test-integration` | `integration` |
| Compose smoke | `deploy/compose/` | Docker | `make up` and `curl` | `compose-smoke` |
| e2e on kind | `tests/e2e/` (Phase 4) | kind, Helm | `make e2e` | `e2e` |
| GPU | `tests/gpu/` (`@pytest.mark.gpu`) | a real GPU | manual | none |

## Rules

- **Unit tests run with sockets disabled** (`pytest-socket`, `--disable-socket --allow-unix-socket`). A unit test that opens a network connection fails, which keeps the "no network" promise honest.
- Every `NEURONIX*` environment variable is removed for each test (`tests/conftest.py`). Tests that need settings set them explicitly.
- Time is injected (`Clock`, `FrozenClock`). Tests never `sleep` to advance time; the few `asyncio.sleep` calls only yield to the event loop.
- **Shared fakes live in `tests/fakes/`** (`FakeJobRepository`, `FakeJobUnitOfWork`, `FakeLock`, and from Phase 3 `FakeClusterAdapter`). A fake must mirror the real adapter's semantics, and the integration tests assert those semantics against Postgres.
- Architecture boundaries are enforced by `import-linter` contracts in `pyproject.toml` (`make lint`). When a module is added, add or extend a contract in the same change.
- The committed cluster profile JSON Schema (`configs/clusters/schema.json`) must match the model: `make schema` regenerates it, `make lint` checks it.

## What the integration suite proves

- Migrations apply, revert to base and re-apply, and match the ORM models (`alembic` `compare_metadata`).
- Database constraints (unique, check, `NULLS NOT DISTINCT`, cascades).
- The job queue under real concurrency: `SKIP LOCKED` hands each job to exactly one worker, expired leases are recovered, stale workers cannot finish a job they lost, and exhausted jobs are dead-lettered.
- Leader election with real Postgres advisory locks: exclusivity, takeover after release, takeover after the connection is killed.
- The real composition root (`build_api_app`, `build_gateway_app`) against real Postgres and Redis, including degraded dependencies.

## Debugging

```bash
make test ARGS=   # unit tests
uv run pytest tests/unit/workers -k leader -x -vv
uv run pytest tests/integration -m integration -k advisory -x -vv
```

If Docker is not running, integration tests error out at container start. They are never silently skipped.

### Without Docker

Point the suite at an existing PostgreSQL >= 15 server (the tests create and drop their own databases) and optionally Redis:

```bash
export NEURONIX_TEST_POSTGRES_URL='postgresql+asyncpg://user:pass@localhost:5432/postgres'
export NEURONIX_TEST_REDIS_URL='redis://localhost:6379/0'
make test-integration
```

CI can use the same variables with service containers.
