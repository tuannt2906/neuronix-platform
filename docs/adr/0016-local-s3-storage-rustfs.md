# ADR-0016: RustFS replaces MinIO as the local S3-compatible store

**Status:** Accepted · **Date:** 2026-11-29

## Context
ADR-0006 and the spec name MinIO as the local and on-prem S3 store. When the Compose stack was first run (Phase 1), `minio/minio` and `minio/mc` could no longer be pulled from Docker Hub, and the quay.io repositories required authentication: the official MinIO community images are no longer published.

## Decision
- The local Compose stack uses **RustFS** (`rustfs/rustfs`, an S3-compatible server) as the `s3` service, and the `amazon/aws-cli` image to create the bucket. Both are pinned by tag and overridable (`S3_IMAGE`, `S3_CLI_IMAGE`).
- The platform stays vendor-neutral: it depends on **an S3 API endpoint, a bucket and credentials** (`storage.*` settings), not on MinIO. ADR-0006's design is unchanged; only the local default server differs.
- Production uses whatever S3 the operator has (cloud S3, Ceph RGW, an internally hosted MinIO build, and so on).
- Presigned multipart upload, which Phase 2 relies on, must be **verified against RustFS** in Phase 2. If it is not compatible, switch the local default to another server (Garage, SeaweedFS) through the same two variables.

## Consequences
Phase 1 does not exercise S3 from code, so the swap is low risk now. The `MINIO_*` variables became `S3_*`. Documents that say "MinIO" describe the S3 role generically; read them as "the S3-compatible store".

## Alternatives considered
Pinning an old MinIO image from a mirror (supply-chain and maintenance risk), Garage (needs layout initialisation before use), SeaweedFS, and an S3 mock (does not exercise real multipart and presign behaviour).
