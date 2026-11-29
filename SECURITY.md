# Security policy

Neuronix is pre-release software (see the [roadmap](docs/roadmap.md)). It is not yet suitable for exposing to untrusted networks: API authentication and RBAC arrive in Phases 2 and 5.

## Reporting a vulnerability

Please **do not open a public issue** for a security problem. Use GitHub's private vulnerability reporting for this repository (Security tab, "Report a vulnerability"). Include the affected version or commit, reproduction steps and the impact you expect. You will get an acknowledgement within a few days.

## Handling of secrets

- Secrets are never stored in the repository, in configuration files or in the database; configuration only holds references (`env://`, `file://`, `k8s-secret://`). See [ADR-0010](docs/adr/0010-configuration-and-secrets.md).
- `gitleaks` runs in pre-commit and CI. If you find a committed secret, report it privately and rotate it.
- The values in `.env.example` and `deploy/compose/` are development-only defaults and must never be used outside a local machine.
