# Contributing

Read the [roadmap](docs/roadmap.md) and the [architecture overview](docs/architecture/overview.md) first.

## Setup

```bash
make setup     # Linux, macOS or WSL2. Windows: clone inside WSL2 (see docs/development/local-environment.md)
make check     # must be green before every commit: lint, import boundaries, mypy, unit tests
```

## Rules of the road

1. **Respect module boundaries.** `domain.py` stays pure, `ports.py` holds Protocols, adapters hold I/O, and only `bootstrap` wires them together. `make lint` runs `import-linter` and fails on violations.
2. **Never hardcode environment-specific values**: hosts, IPs, namespaces, GPU resource names, registries, model paths. They belong in configuration. Never commit secrets: use `env://`, `file://` or `k8s-secret://` references. `gitleaks` runs in pre-commit and CI.
3. **Tests come with the code.** New logic needs unit tests. New adapters need contract tests. Unit tests must not touch the network, Docker or a GPU.
4. **Architecture changes need an ADR** (`docs/adr/NNNN-title.md`) in the same change. Do not edit an Accepted ADR; supersede it.
5. **Do not assert external behaviour from memory** (engine flags, health endpoints, label names). Check the pinned version's documentation and record what you verified.
6. Public contracts (`docs/api/contracts.md`, the cluster profile schema) change deliberately: update the document and regenerate generated files (`make schema`).

## Commit and review

- Small, focused commits following [Conventional Commits](https://www.conventionalcommits.org/) (`feat(workers): recover expired job leases`). Types in use: `feat`, `fix`, `docs`, `test`, `build`, `ci`, `chore`, `refactor`.
- Open a pull request against `main`. CI must be green. Describe what changed, how it was tested and what is left open.
- Each roadmap phase ends with a review gate: do not start the next phase before the previous one is approved.
