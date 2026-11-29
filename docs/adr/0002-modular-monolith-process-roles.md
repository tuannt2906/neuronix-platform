# ADR-0002: Modular monolith with ports and adapters, three process roles

**Status:** Accepted · **Date:** 2026-11-29

## Context
The spec lists ten modules and forbids premature microservices (§2.4, §11.15). The diagram draws `services/gateway`, `services/router` and `services/model-service`. The modules have different runtime profiles: the inference path is latency-critical, the controller must be a singleton, and the management API has low traffic.

## Decision
- **One Python package** (`neuronix`) and **one container image**.
- **Three production process roles** selected by CLI subcommand: `api`, `gateway` and `worker`. There is also `mock-runtime` for dev and test, and `db upgrade` as a job.
- **Ports and adapters inside each module:** `domain.py` (pure), `ports.py` (Protocols), `service.py` (use cases) and `adapters/` (I/O). Boundaries are enforced with `import-linter`.
- **Dependency injection by an explicit composition root** (`bootstrap/container.py`) with FastAPI `Depends`. There is no DI framework.

## Consequences
- The roles scale independently and fail independently, with no network hop between modules inside a role.
- A module can be extracted into a service later by swapping an in-process port for an HTTP adapter.
- One image means one version to deploy and scan. The image carries code for all roles, which is acceptable at this size.
- Discipline is needed so modules do not reach into each other's internals. CI enforces this.

## Alternatives considered
- **Microservice per module.** More deployables, network failure modes and contract versioning, without independent teams to justify them. Rejected.
- **A single process for everything.** The controller singleton and the gateway's latency needs conflict, and a bug in the management API could starve inference. Rejected.
- **DI frameworks** (dependency-injector, lagom). They add indirection, and explicit wiring is enough. Rejected.
