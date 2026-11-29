# ADR-0005: Edge: Kubernetes Gateway API or Ingress for TLS only, no Kong

**Status:** Accepted · **Date:** 2026-11-29

## Context
The spec lists "Nginx / Kong / Envoy" as the API gateway. Two facts change the picture.

1. The community **ingress-nginx** project was retired in March 2026, with no further releases or security fixes. Kubernetes recommends migrating to Gateway API.
2. **RKE2** makes Traefik the default ingress controller for new clusters from v1.36, and removes ingress-nginx for new clusters in v1.37 (per the SUSE RKE2 docs).

Different target clusters will therefore run different controllers. Auth and rate limiting are owned by the `gateway` process (ADR-0004).

## Decision
- The edge layer **only** terminates TLS and does host and path routing to `api` and `gateway`, plus request size and timeout limits where the controller supports them portably.
- The Helm chart supports `edge.mode: gatewayApi` (an `HTTPRoute` attached to a configured `Gateway`), `edge.mode: ingress` (a standard `networking.k8s.io/v1` Ingress with a configurable `ingressClassName`) or `none`.
- **No controller-specific annotations** in the default templates. An `extraAnnotations` value is available for cluster-specific tuning, set in the cluster's values overlay.
- Long-lived SSE streams need a generous read timeout at the edge. This is documented per controller in `docs/deployment/` and set in values, not in code.
- Local Compose exposes `api` and `gateway` ports directly. A reverse proxy is not needed for development.

## Consequences
The platform works with Traefik (RKE2 default), Envoy Gateway, NGINX Gateway Fabric, cloud load balancers and others. Advanced edge features such as WAF and global rate limiting are environment responsibilities.

## Alternatives considered
- **Kong.** It duplicates auth and rate limiting, and adds its own DB or config. Rejected.
- **Bundling a specific controller in our chart.** It conflicts with the cluster's existing controller. Rejected.
- **Community ingress-nginx.** Retired. Rejected.

## References
- Kubernetes blog, *Ingress NGINX Retirement: What You Need to Know* (2025-11-11): https://kubernetes.io/blog/2025/11/11/ingress-nginx-retirement/
- Kubernetes blog, *Ingress NGINX: Statement from the Steering and Security Response Committees* (2026-01-29): https://kubernetes.io/blog/2026/01/29/ingress-nginx-statement/
- RKE2 docs, *Ingress NGINX to Traefik Migration Guide*: https://docs.rke2.io/reference/ingress_migration
