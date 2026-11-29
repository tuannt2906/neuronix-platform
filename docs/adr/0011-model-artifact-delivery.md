# ADR-0011: Model artifact delivery to inference pods

**Status:** Accepted · **Date:** 2026-11-29

## Context
Weights must get from S3 to the engine's local filesystem. This step dominates time-to-ready and is a common failure point: credentials, network, disk size. Clusters differ in storage: some have fast local NVMe, some only network PVCs, some are air-gapped with an internal S3.

## Decision
- **An init container `model-fetcher`** (the platform image, or a tiny dedicated image) downloads `artifact_uri` into a **cache volume** mounted at `/models/<version-id>`. The engine reads that path read-only. On completion it writes a marker file with the artifact digest. If the marker matches, the download is skipped.
- The **cache volume type comes from the cluster profile** (`modelStorage.cache.type`):
  - `emptyDir` (with `sizeLimit`) is simple and isolated, and re-downloads on every pod start.
  - `pvc` (with `storageClassName`) persists across restarts of the same pod.
  - `hostPath` is a node-local shared cache, the fastest on repeated starts. It requires a trusted node setup and is opt-in.
- S3 endpoint and credentials come from `modelStorage.artifactEndpoint` and a Secret in the workloads namespace. They are never baked into images.
- Failures appear as the normalised condition `ArtifactFetchError` → `FAILED`.
- **Direct streaming from S3 by the engine** (engine-native loaders) can be enabled per runtime adapter as an optimisation later, once verified for the pinned engine version.

## Consequences
- Engine-agnostic and testable with MinIO in kind.
- Cold starts for large models are bounded by S3 bandwidth, so `hostPath` or `pvc` caching and long `loading_timeout` values are recommended for large models.
- Disk sizing is explicit per GPU class.

## Alternatives considered
- **Baking weights into images.** Huge images, and it ties model and engine release cycles together. Rejected.
- **A shared RWX filesystem (NFS) for all models.** Fine where it exists. It can be supported as cache `type: pvc` with an RWX class, but it is not required.
