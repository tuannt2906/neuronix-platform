# Operations runbooks

Short procedures for the situations an operator meets. Each step names the command or API call; nothing here needs source changes. Items that are only verified offline are marked, see [server-verification.md](server-verification.md).

## Who can do what

Roles are `platform-admin`, `project-admin`, `developer`, `viewer` and `inference` (see the permission matrix in `src/neuronix/security/domain.py`, covered by `tests/unit/api/test_security_controls.py`). A key also has **scopes** (`management`, `inference`) that narrow its role. Delegation never escalates: a key can only grant roles whose permissions its holder already has.

Every refused action (403) is written to the audit log as `access.denied`, with the actor, the attempted action and the project:

```bash
curl -H "Authorization: Bearer $ADMIN_KEY" 'http://api/api/v1/audit-logs?action=access.denied&limit=50'
```

The gateway does not write a row per rejection (an attacker controls the volume); it counts them: `neuronix_gateway_auth_rejections_total{code}` and `neuronix_quota_rejections_total{kind}`.

## Issue, rotate and revoke API keys

| Task | Call |
|---|---|
| New service key with quotas | `POST /api/v1/api-keys` `{"service_account": "app-x", "role": "inference", "expires_in_days": 90, "quota": {"rpm": 60, "tpm": 100000, "concurrency": 4}}` |
| Rotate (no downtime) | `POST /api/v1/api-keys/{id}/rotate` `{"grace_hours": 24}`: the response holds the new key; the old one keeps working until the grace period ends. `grace_hours: 0` revokes it immediately |
| Revoke now | `DELETE /api/v1/api-keys/{id}` |
| Find who used what | `GET /api/v1/audit-logs?action=api_key.rotate` and `GET /api/v1/usage?group_by=key` |

The gateway caches successful authentications for `gateway.auth_cache_seconds` (default 30), so a revoked or rotated-out key can keep working for that long on a gateway replica that already saw it. For an emergency, set `gateway.auth_cache_seconds: 0` (every request then verifies the key against Postgres) and roll the gateway.

Quotas: `rpm` is counted per minute when a request arrives; `tpm` refuses a request when the key has *already* used its tokens in the current minute (the real tokens are added when the request ends, so one large request can overshoot once); `concurrency` is a lease that expires on its own if a gateway dies. A refused request gets `429` with `Retry-After`, code `rate_limit_exceeded`, `tokens_per_minute_exceeded` or `concurrency_limit_exceeded`. Defaults for every key are `gateway.default_rpm`, `default_tpm` and `default_concurrency` (0 means no limit). If Redis is down the gateway refuses (503) unless `gateway.limiter_fail_open` is true. A concurrency slot is released when its request ends; if a gateway dies it expires after `gateway.request_timeout_seconds` plus a minute, so a stream that runs longer than that can free its slot early and briefly exceed the cap.

## Rotate the API-key pepper

`NEURONIX_API_KEY_PEPPER` is the HMAC secret of every stored key. **Changing it invalidates every key**: there is no dual-pepper period in this release.

1. Announce the outage; pick a new random value (`openssl rand -hex 32`).
2. Update the secret and restart api, gateway and worker together.
3. Create a new administrator key (`neuronix bootstrap-admin`), then issue every service key again.

Do this only after a suspected pepper leak. Rotating individual keys (above) covers routine hygiene.

## Back up and restore PostgreSQL

PostgreSQL is the only source of truth (models, versions, deployments, keys, audit, usage). Redis holds rate-limit windows and the usage stream only: losing it loses at most the unprocessed usage events and resets quota windows. Model files live in S3 and are backed up there.

```bash
pg_dump --format=custom --file=neuronix-$(date +%F).dump "$DATABASE_URL"        # nightly, kept off-cluster
createdb neuronix_restore && pg_restore --dbname=neuronix_restore --no-owner neuronix-2026-01-01.dump
neuronix db upgrade                                                              # with NEURONIX_DATABASE_URL pointing at the restored database
```

After a restore, point the three roles at the restored database. The controller reconciles from the database and the clusters, so deployments converge on their own: a deployment recorded as `READY` whose workload is gone goes back to `PENDING` and is re-applied. Restoring an old backup can reference S3 objects that were deleted since; check `GET /api/v1/models` for versions that fail verification.

## A deployment is stuck

1. `GET /api/v1/deployments/{id}`: the state, `reason_code`, `message` and the last events.
2. `PENDING` or `SCHEDULING` for long: the message is the cluster's own (for example `Unschedulable: 0/3 nodes have enough nvidia.com/gpu`). `GET /api/v1/clusters/{cluster}` shows the GPU inventory.
3. `LOADING` for long: the engine is still loading weights; watch the engine logs. The deployment fails with `LoadTimeout` after `timeouts.loading_seconds` (default 30 minutes).
4. `FAILED`: fix the cause, then `PATCH /api/v1/deployments/{id}` (any change bumps the generation and restarts the controller's attempt), or `DELETE` it.
5. `DEGRADED`: fewer verified replicas than `min_ready`; it becomes `FAILED` after `timeouts.degraded_grace_seconds` with none.
6. Nothing changes at all: `neuronix_worker_is_leader` must be 1 on exactly one worker, and `neuronix_cluster_up{cluster}` must be 1. The alerts `NeuronixNoWorkerLeader` and `NeuronixClusterUnreachable` cover both. A cluster that cannot be reached leaves deployments untouched on purpose (an unreachable cluster says nothing about the workload).

## A cluster is unreachable or its credentials are wrong

`GET /api/v1/clusters/{id}` reports `status: unreachable` with the reason (a missing credentials file, a rejected token, a timeout). Other clusters are unaffected. Fix the Secret or the network; the next sync (`controller.cluster_sync_seconds`, 60 s) recovers it without a restart. `neuronix clusters validate --connect profile.yaml` reproduces the check from a shell.

## Usage records are missing or late

Usage goes gateway, Redis stream `neuronix:usage`, worker consumer, `usage_records`. A growing stream means the worker consumer is down or the database is rejecting rows (check the worker log for `usage_event_dropped`). The stream is capped (about 200 000 events), so a long outage can lose the oldest. Usage events are dropped rather than failing a request when Redis is unavailable.

## Promote a model version to production

1. Deploy and test the version on a non-production cluster (its `environment` is not in `approvals.required_environments`).
2. A project admin approves it: `POST /api/v1/models/{model_id}/versions/{version}/approvals {"environment": "production"}`. The decision is audited (`version.approved`). `decision: "rejected"` blocks it; deciding again replaces the earlier decision.
3. Create the deployment on the production cluster. Without an approval the API answers `422 approval_required`. Existing deployments are not re-checked when an approval is withdrawn: delete or update the deployment as well.

There is no separation of duties yet: whoever holds `project-admin` may approve a version they uploaded.

## High availability and drills

| Role | Replicas | What happens when one dies |
|---|---|---|
| api, gateway | 2 or more (chart defaults; the gateway scales with its HPA) | The load balancer stops sending to the pod. In-flight streams on that pod are cut; clients retry. The gateway keeps no per-request state outside Redis (quotas) and Postgres |
| worker | 2 or more | One holds a Postgres advisory lock (leader election) and reconciles deployments, syncs clusters and runs jobs; if it dies another takes over within `worker.leader_retry_seconds`. Reconciliation is level-triggered, so a missed pass costs at most one `controller.resync_seconds` |
| Redis | 1 (external) | Quotas and usage events stop. Keys without quotas keep working; keys with quotas get 503 unless `gateway.limiter_fail_open` is true; usage events are dropped, never blocking a request |
| PostgreSQL | external, with your own HA | Authentication and routing refresh fail. The gateway keeps routing with its last endpoint snapshot (`neuronix_*` readiness reports the database as failed), new authentications fail after the auth cache expires |
| a model endpoint | per deployment | The proxy retries another endpoint before the first byte and opens a circuit breaker after repeated failures; the controller withdraws the endpoint when the replica stops serving |
| a whole cluster | per alias | Give an alias targets in two clusters with the `priority` policy: traffic fails over to the second (covered by `test_a_priority_alias_fails_over_between_two_clusters`). If the controller can still see the cluster's API it withdraws the endpoints; if it cannot, the proxy's retry and circuit breaker do the work |

Rehearse these before relying on them, and record what you see: kill the leader worker pod; kill an engine pod during a stream; stop Redis; fail over PostgreSQL; make one cluster unreachable. `scripts/loadtest.py` running in a second terminal makes the effect visible (`refused_429`, status counts, latency percentiles). The expected outcomes are in the table above; none of these drills has been run on real infrastructure yet.

## Alerts

`deploy/observability/prometheus/rules/neuronix.rules.yml` (check with `make observability-check`). Thresholds are starting points: record your own baselines with the load test (`scripts/loadtest.py`) before paging anyone.
