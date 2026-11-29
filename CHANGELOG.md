# Changelog

All notable changes are recorded here. The format follows [Keep a Changelog](https://keepachangelog.com/), and the project follows [Semantic Versioning](https://semver.org/) once it reaches `0.1.0`.

## [Unreleased]

### Added
- Phase 0: architecture, ADRs 0001-0016, API contracts and data model (`docs/`).
- Phase 1 (Foundation): shared kernel, layered settings with secret references, `ClusterProfile` schema and validator, management API and inference gateway skeletons (health, readiness, metrics, structured errors and access logs), PostgreSQL schema and migrations, Postgres-backed job queue, leader election, `neuronix` CLI, Docker image, Docker Compose stack, CI workflow (lint, types, import boundaries, unit, integration, Compose smoke, full-history secret scan).
