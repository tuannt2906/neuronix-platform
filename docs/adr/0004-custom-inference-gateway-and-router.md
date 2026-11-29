# ADR-0004: Custom inference gateway and router (not the LiteLLM proxy)

**Status:** Accepted · **Date:** 2026-11-29

## Context
The spec offers "LiteLLM / Custom Router". The router must work from **our** deployment state (READY endpoints, generations, aliases, per-pod endpoints), enforce **our** API keys, RBAC and quotas, and record usage in **our** database. The LiteLLM proxy is a full gateway with its own concepts of keys, teams, budgets and model lists, and its own storage. *This description of the LiteLLM proxy comes from general knowledge and has to be verified against its current docs in Phase 3. If the verification shows the overlap is smaller, this ADR is revisited.* Running it as the core would create a second source of truth for keys and routing tables, and we would have to keep the two in sync.

## Decision
- Build a focused **`gateway`** module (OpenAI-compatible HTTP, auth, quotas, SSE proxy, usage) and a **`router`** module (pure routing logic: alias resolution, health filter, pluggable `RoutingPolicy`).
- The gateway is the **single owner** of inference auth, rate limiting and usage tracking.
- The router is a library with no I/O of its own. The `EndpointRegistry` is injected, which makes it unit-testable.
- LiteLLM (the library, not the proxy) may be added later as an **upstream provider adapter**, for example to route some aliases to external APIs. That would not change the core.

## Consequences
- We own the code for streaming proxying, timeouts and cancellation. That is roughly a few hundred lines, but it must be tested carefully, so it gets a streaming test suite.
- There is no duplicate key store and no sync jobs between the two.
- Routing integrates tightly with controller state, including per-pod least-connections in `service-dns` mode.

## Alternatives considered
- **The LiteLLM proxy as the gateway.** Fast to start, but it duplicates auth and keys, couples us to its DB schema and release cadence, and makes the "running vs ready" endpoint publishing awkward. Rejected for the core.
- **Envoy or Kong doing routing and auth.** Model-aware routing (aliases, READY state, token quotas) would need plugins in Lua, Go or Wasm. That is harder to test locally and splits logic across languages. Rejected.
