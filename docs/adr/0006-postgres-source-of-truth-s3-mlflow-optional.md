# ADR-0006: Postgres as the source of truth, S3 artifacts, MLflow as an optional mirror

**Status:** Accepted · **Date:** 2026-11-29

## Context
The spec requires MLflow and MinIO/S3 integration and asks for model metadata to be kept separate from artifacts. Both Postgres (platform metadata) and MLflow (registered models and versions, tags, aliases) can store versions and metadata. Two writable registries diverge. Model artifacts are often 10–200 GB. Pushing them through the MLflow tracking server's artifact proxy, or through our API, is slow and fragile.

## Decision
- **PostgreSQL is authoritative** for models, versions, lifecycle status, approvals, deployments and aliases.
- **Artifacts go directly to S3** (MinIO locally) under `models/{project}/{model}/{version}/`. They are uploaded with **presigned multipart URLs** and verified on `finalize`, using size and SHA-256 per file. Artifacts are immutable after finalize.
- The **`RegistryBackend` port** has two implementations, `none` (the default) and `mlflow`. With `mlflow`, a `registry_sync` job **mirrors** each version into the MLflow Model Registry, with `source` set to the S3 URI and tags carrying the platform IDs. Promotions are mirrored too. MLflow is never read to make platform decisions.
- A failure to sync with MLflow never fails the user operation. The job is retried and shows up in status.

## Consequences
- The platform works without MLflow. MLflow adds lineage and UI when enabled.
- Models imported from an existing MLflow instance (`source=mlflow`) are copied or referenced into our layout by an import job (Phase 2+).
- Fine-tuned and LoRA lineage is modelled in Postgres through `base_version_id`, and mirrored as MLflow tags.

## Alternatives considered
- **MLflow as the source of truth, with Postgres as a cache.** It couples deployment logic to MLflow's API and availability, and its stage and alias semantics have changed across versions. Rejected.
- **Uploads through the API.** Memory and timeout risks at multi-GB sizes. Rejected.
