# ADR-0012: API keys, project-scoped RBAC and quotas

**Status:** Accepted · **Date:** 2026-11-29

## Context
The spec requires API keys, RBAC, users and service accounts, quotas, rate limiting and audit logs. The diagram mentions multi-tenancy. Neither defines a tenant.

## Decision
- **Tenancy unit: `Project`.** Models, aliases, deployments, keys and usage belong to a project. An optional platform-wide `public` project can share aliases.
- **Principals** are users (humans) and service accounts (apps). **Roles** are bound per project, or platform-wide: `platform-admin`, `project-admin`, `developer`, `viewer` and `inference`.
- **API keys:**
  - Format: `nx_<env>_<prefix>_<secret>`, with a 256-bit random secret. It is shown once.
  - Stored as `prefix` plus `HMAC-SHA256(pepper, key)`. The pepper is a secret ref.
  - Optional expiry, revocation and scopes (`inference`, `management`).
  - The gateway caches verified keys in Redis (TTL 60s). Revocation publishes an invalidation.
- **Quotas and rate limits** use Redis token buckets per key and per project: requests per minute, tokens per minute (estimated at admission and corrected after the response), and maximum concurrent requests. The defaults come from the project's `quota_policy`, and a key can override them.
- **Audit:** every management mutation and every key create or revoke is written to `audit_logs` in the same transaction as the change. Inference calls are recorded as `usage_records`, not as audit entries.
- **OIDC** for human users is deferred to Phase 6 behind the `Authenticator` port. API keys keep working.

## Consequences
- Simple, testable auth with no external IdP needed for v1.
- If Redis is unavailable, the gateway **fails closed** for quota-limited keys by default. This is configurable, and the trade-off is documented.

## Alternatives considered
- **Delegating keys to Kong or LiteLLM.** That splits the identity store (ADR-0004). Rejected.
- **bcrypt or argon2 for keys.** Unnecessary for high-entropy random keys, and too slow on the hot path. HMAC with a pepper is the standard practice here.
