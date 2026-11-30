# Changelog

All notable changes are recorded here. The format follows [Keep a Changelog](https://keepachangelog.com/), and the project follows [Semantic Versioning](https://semver.org/) once it reaches `0.1.0`.

## [Unreleased]

### Added
- Phase 0: architecture, ADRs 0001-0016, API contracts and data model (`docs/`).
- Phase 1 (Foundation): shared kernel, layered settings with secret references, `ClusterProfile` schema and validator, management API and inference gateway skeletons (health, readiness, metrics, structured errors and access logs), PostgreSQL schema and migrations, Postgres-backed job queue, leader election, `neuronix` CLI, Docker image, Docker Compose stack, CI workflow (lint, types, import boundaries, unit, integration, Compose smoke, full-history secret scan).
- Phase 2 (Model management): API keys and project-scoped RBAC with audit log, model and version catalog, direct-to-S3 presigned multipart uploads with size and SHA-256 verification, Hugging Face import and optional MLflow mirror as background jobs, `neuronix bootstrap-admin`, `/api/v1/models`, `/api/v1/api-keys`, `/api/v1/audit-logs`, `/api/v1/me`.
