# Data Model (PostgreSQL)

**Status:** Draft schema. Columns are indicative. The authoritative schema will be the Alembic migrations written in Phases 1–2.

Conventions:

- IDs are prefixed ULID strings, such as `mdl_01J…` and `dep_01J…`.
- Every table has `created_at` and `updated_at` as `timestamptz`.
- Deletes are soft (`archived_at`) for anything that is referenced historically.
- Enums are Postgres `text` columns with `CHECK` constraints, which are easier to migrate than native enums.

```mermaid
erDiagram
    PROJECTS ||--o{ ROLE_BINDINGS : scopes
    PRINCIPALS ||--o{ ROLE_BINDINGS : has
    PRINCIPALS ||--o{ API_KEYS : owns
    PROJECTS ||--o{ API_KEYS : scopes
    PROJECTS ||--o{ MODELS : owns
    MODEL_VERSIONS ||--o{ MODEL_UPLOADS : uploaded_by
    MODELS ||--o{ MODEL_VERSIONS : has
    MODEL_VERSIONS ||--o{ MODEL_VERSIONS : "base_of (fine-tune / LoRA)"
    MODEL_VERSIONS ||--o{ VERSION_APPROVALS : has
    PROJECTS ||--o{ MODEL_ALIASES : owns
    MODEL_ALIASES ||--o{ ALIAS_TARGETS : routes_to
    DEPLOYMENTS ||--o{ ALIAS_TARGETS : target
    MODEL_VERSIONS ||--o{ DEPLOYMENTS : deployed_as
    CLUSTERS ||--o{ DEPLOYMENTS : hosts
    DEPLOYMENTS ||--o{ DEPLOYMENT_EVENTS : logs
    DEPLOYMENTS ||--o{ DEPLOYMENT_ENDPOINTS : exposes
    API_KEYS ||--o{ USAGE_RECORDS : incurs
    DEPLOYMENTS ||--o{ USAGE_RECORDS : serves
    PRINCIPALS ||--o{ AUDIT_LOGS : acts

    PROJECTS {
        text id PK
        text slug UK
        text name
        jsonb quota_policy
    }
    PRINCIPALS {
        text id PK
        text kind "user | service"
        text name
        text email "nullable"
        text external_subject "OIDC sub, later"
        bool disabled
    }
    ROLE_BINDINGS {
        text principal_id FK
        text project_id FK "null = platform-wide"
        text role "platform-admin | project-admin | developer | viewer | inference"
    }
    API_KEYS {
        text id PK
        text prefix UK "shown in UI"
        text name "optional label"
        bytea key_hmac
        text principal_id FK
        text project_id FK
        text_array scopes
        jsonb rate_limit_override
        timestamptz expires_at
        timestamptz revoked_at
        timestamptz last_used_at
    }
    MODELS {
        text id PK
        text project_id FK
        text name "unique per project"
        text task "chat | completion | embedding | vision-chat"
        text architecture
        text framework
        text description
        timestamptz archived_at
    }
    MODEL_VERSIONS {
        text id PK
        text model_id FK
        text version "unique per model"
        text status "registering | ready | failed | archived"
        text source "upload | hub | mlflow"
        text source_ref "hub repo@revision"
        text artifact_uri
        text artifact_digest
        bigint size_bytes
        text format "safetensors | gguf | onnx | trt"
        text quantization
        int context_length
        numeric required_gpu_memory_gib
        text_array supported_engines
        text base_version_id FK "nullable"
        text adapter_type "null | lora"
        text license
        jsonb registry_ref "mlflow name/version"
        jsonb extra
    }
    MODEL_UPLOADS {
        text id PK
        text version_id FK
        text status "open | completed | aborted | failed"
        jsonb files "announced files and S3 multipart state"
        timestamptz expires_at
        text created_by FK
    }
    VERSION_APPROVALS {
        text version_id FK
        text environment
        text status "pending | approved | rejected"
        text decided_by FK
    }
    MODEL_ALIASES {
        text id PK
        text project_id FK
        text name "public model name on /v1"
        text routing_policy
    }
    ALIAS_TARGETS {
        text alias_id FK
        text deployment_id FK
        int weight
        int priority
    }
    CLUSTERS {
        text id PK
        text name UK
        text adapter_kind "kubernetes | docker | fake"
        text environment
        text status "unknown | ready | unreachable | disabled"
        jsonb profile_snapshot "non-secret profile fields"
        text profile_hash
        jsonb gpu_inventory
        timestamptz last_seen_at
    }
    DEPLOYMENTS {
        text id PK
        text project_id FK
        text slug "unique per project"
        text model_version_id FK
        text cluster_id FK
        text engine
        text gpu_class
        int gpus_per_replica
        int replicas
        int min_ready
        jsonb engine_params
        jsonb timeouts
        text state
        text reason_code
        text message
        bigint generation
        bigint observed_generation
        bigint serving_generation
        text idempotency_key
        text created_by FK
    }
    DEPLOYMENT_EVENTS {
        bigint id PK
        text deployment_id FK
        text from_state
        text to_state
        text reason_code
        text message
        bigint generation
        timestamptz observed_at
    }
    DEPLOYMENT_ENDPOINTS {
        text id PK
        text deployment_id FK
        text url
        text exposure "service-dns | ingress | gateway-api | docker"
        text served_model_name
        bool ready
        timestamptz last_check_at
    }
    USAGE_RECORDS {
        bigint id PK
        timestamptz ts "partition key, monthly"
        text api_key_id FK
        text project_id
        text deployment_id FK
        text model_name
        text endpoint "chat | completion | embedding"
        int prompt_tokens
        int completion_tokens
        bool tokens_estimated
        int status_code
        int ttft_ms
        int duration_ms
        text request_id
    }
    AUDIT_LOGS {
        bigint id PK
        timestamptz ts
        text actor_id FK
        text action "e.g. deployment.create"
        text resource_type
        text resource_id
        text project_id
        text request_id
        inet source_ip
        jsonb details "no secrets"
    }
    JOBS {
        bigint id PK
        text kind
        jsonb payload
        text status "queued | running | succeeded | failed | dead"
        int attempts
        int max_attempts "default 5; dead-letter when attempts reach it"
        timestamptz run_after
        text locked_by
        timestamptz locked_until
        text last_error
    }
```

## Key constraints and indexes

| Table | Constraint / index | Purpose |
|---|---|---|
| `models` | `UNIQUE (project_id, name)` | Readable names inside each project |
| `model_versions` | `UNIQUE (model_id, version)` | Immutable version identifiers |
| `deployments` | `UNIQUE (project_id, slug)`, `UNIQUE (project_id, idempotency_key)` | Stable endpoint names and idempotent POST |
| `deployments` | Partial index on `state NOT IN ('TERMINATED')` | Reconciler scans |
| `deployments` | FK `model_version_id ON DELETE RESTRICT` | You cannot remove a version that is in use (G11) |
| `api_keys` | `UNIQUE (prefix)` | Lookup before the HMAC compare |
| `jobs` | Index `(status, run_after)` | `SKIP LOCKED` claim query |
| `usage_records` | Range partitioned by month on `ts` | Bounded table size and cheap retention |
| `model_aliases` | `UNIQUE (project_id, name)` | The `model` field on `/v1` resolves per project |

## Name resolution on `/v1`

A request's `model` value is resolved inside the API key's project, in this order:

1. An alias name.
2. A deployment slug.
3. A shared alias in a platform-wide `public` project, if one is configured.

`GET /v1/models` lists the names that resolve to at least one `READY` endpoint.

## Things that never go in the database

Kubeconfigs, S3 secret keys, HF tokens, raw API keys and the HMAC pepper. The `clusters` table stores a **non-secret** snapshot of the profile plus `credentials_ref` (ADR-0010).

**Phase 2 notes.** `models` has a partial unique index on `(project_id, name) WHERE archived_at IS NULL`, so an archived model frees its name. `model_uploads` (added in migration 0002) persists an upload session; `version_approvals` exists but is only used from Phase 6. `model_versions.extra` carries `error` (why a version failed) and `pending_verification` (files awaiting a checksum check).
