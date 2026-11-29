# ADR-0007: Declarative reconciliation controller and a Postgres-backed job queue

**Status:** Accepted · **Date:** 2026-11-29

## Context
Deployments must survive pod evictions, node failures, manual `kubectl` edits and controller restarts, and they must report true status. Background work (hub import, MLflow sync, usage aggregation) needs retries. Adding a message broker (RabbitMQ, Kafka) or Celery adds operational weight.

## Decision
- **Desired state** lives in `deployments` with a `generation` counter. The **actual state** is observed through `ClusterAdapter.observe`.
- The **reconciler** runs in `worker`, **leader-elected** through `pg_try_advisory_lock`. It is triggered by Postgres `LISTEN/NOTIFY` on changes and by a periodic resync (default 30s). `reconcile(id)` is idempotent and level-triggered.
- **State transitions** come from a pure function `next_state(current, observation, timeouts, now)`, which is table-tested.
- **Jobs** live in a `jobs` table and are claimed with `SELECT … FOR UPDATE SKIP LOCKED`. They retry with exponential backoff and move to a dead-letter status after N attempts. Handlers must be idempotent. Any number of worker replicas can consume jobs. Only the leader reconciles.
- **Orphan cleanup.** The leader periodically lists objects labelled `managed-by=neuronix` that have no live deployment row, and deletes them after a grace period.

## Consequences
- No broker to operate. The queue is fine at this platform's job rates (well under 100 jobs/s).
- The leader is a single point for reconcile throughput. That is fine for hundreds of deployments. Sharding by cluster ID is possible later.
- NOTIFY is best-effort, and the periodic resync guarantees convergence.

## Alternatives considered
- **Celery or RQ with Redis.** Another runtime, and it overloads Redis as durable storage. Rejected.
- **A Kubernetes Operator with CRDs** as the primary controller. It fits one cluster well, but the platform must also drive Docker and multiple clusters from one place. It remains possible as the future `agent` adapter. Rejected for the core.
- **Temporal.** Powerful, but heavy for v1. Rejected.
