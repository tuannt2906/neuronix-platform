"""Serving: clusters, deployments, deployment events and endpoints, aliases, usage records.

Revision ID: 0003
Revises: 0002
Create Date: 2026-11-30
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0003"
down_revision: str | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

STATES = (
    "('PENDING', 'SCHEDULING', 'LOADING', 'READY', 'DEGRADED', 'FAILED', 'TERMINATING',"
    " 'TERMINATED')"
)


def _ts(name: str, *, nullable: bool = False, default: bool = True) -> sa.Column:  # type: ignore[type-arg]
    return sa.Column(
        name,
        sa.DateTime(timezone=True),
        nullable=nullable,
        server_default=sa.func.now() if default else None,
    )


def _fk(col: str, ref: str, table: str, name_ref: str, ondelete: str) -> sa.ForeignKeyConstraint:
    return sa.ForeignKeyConstraint(
        [col], [ref], name=op.f(f"fk_{table}_{col}_{name_ref}"), ondelete=ondelete
    )


def upgrade() -> None:
    op.create_table(
        "clusters",
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("adapter_kind", sa.String(), nullable=False),
        sa.Column("environment", sa.String(), nullable=False),
        sa.Column("status", sa.String(), server_default="unknown", nullable=False),
        sa.Column("status_detail", sa.Text(), nullable=True),
        sa.Column("profile_snapshot", postgresql.JSONB(), nullable=False),
        sa.Column("profile_hash", sa.String(), nullable=False),
        sa.Column("gpu_inventory", postgresql.JSONB(), nullable=True),
        _ts("last_seen_at", nullable=True, default=False),
        _ts("created_at"),
        _ts("updated_at"),
        sa.CheckConstraint(
            "status IN ('unknown', 'ready', 'unreachable', 'disabled')",
            name=op.f("ck_clusters_status"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_clusters")),
    )

    op.create_table(
        "deployments",
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("project_id", sa.String(), nullable=False),
        sa.Column("slug", sa.String(), nullable=False),
        sa.Column("model_version_id", sa.String(), nullable=False),
        sa.Column("cluster_id", sa.String(), nullable=False),
        sa.Column("engine", sa.String(), nullable=False),
        sa.Column("gpu_class", sa.String(), nullable=False),
        sa.Column("gpus_per_replica", sa.Integer(), nullable=False),
        sa.Column("replicas", sa.Integer(), nullable=False),
        sa.Column("min_ready", sa.Integer(), nullable=False),
        sa.Column(
            "engine_params",
            postgresql.JSONB(),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "timeouts", postgresql.JSONB(), server_default=sa.text("'{}'::jsonb"), nullable=False
        ),
        sa.Column("state", sa.String(), nullable=False),
        _ts("state_since"),
        sa.Column("reason_code", sa.String(), nullable=True),
        sa.Column("message", sa.Text(), nullable=True),
        sa.Column("generation", sa.BigInteger(), server_default=sa.text("1"), nullable=False),
        sa.Column(
            "observed_generation", sa.BigInteger(), server_default=sa.text("0"), nullable=False
        ),
        sa.Column(
            "serving_generation", sa.BigInteger(), server_default=sa.text("0"), nullable=False
        ),
        sa.Column("idempotency_key", sa.String(), nullable=True),
        sa.Column("created_by", sa.String(), nullable=True),
        _ts("created_at"),
        _ts("updated_at"),
        sa.CheckConstraint(f"state IN {STATES}", name=op.f("ck_deployments_state")),
        sa.CheckConstraint(
            "replicas >= 0 AND min_ready >= 0 AND gpus_per_replica >= 0",
            name=op.f("ck_deployments_counts"),
        ),
        _fk("project_id", "projects.id", "deployments", "projects", "CASCADE"),
        _fk("model_version_id", "model_versions.id", "deployments", "model_versions", "RESTRICT"),
        _fk("cluster_id", "clusters.id", "deployments", "clusters", "RESTRICT"),
        _fk("created_by", "principals.id", "deployments", "principals", "SET NULL"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_deployments")),
    )
    op.create_index(
        "uq_deployments_project_id_slug_live",
        "deployments",
        ["project_id", "slug"],
        unique=True,
        postgresql_where=sa.text("state <> 'TERMINATED'"),
    )
    op.create_index(
        "uq_deployments_project_id_idempotency_key",
        "deployments",
        ["project_id", "idempotency_key"],
        unique=True,
        postgresql_where=sa.text("idempotency_key IS NOT NULL"),
    )
    op.create_index("ix_deployments_state", "deployments", ["state"])
    op.create_index("ix_deployments_model_version_id", "deployments", ["model_version_id"])

    op.create_table(
        "deployment_events",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("deployment_id", sa.String(), nullable=False),
        sa.Column("from_state", sa.String(), nullable=True),
        sa.Column("to_state", sa.String(), nullable=False),
        sa.Column("reason_code", sa.String(), nullable=True),
        sa.Column("message", sa.Text(), nullable=True),
        sa.Column("generation", sa.BigInteger(), nullable=False),
        _ts("observed_at"),
        _fk("deployment_id", "deployments.id", "deployment_events", "deployments", "CASCADE"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_deployment_events")),
    )
    op.create_index(
        "ix_deployment_events_deployment_id_id", "deployment_events", ["deployment_id", "id"]
    )

    op.create_table(
        "deployment_endpoints",
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("deployment_id", sa.String(), nullable=False),
        sa.Column("replica", sa.String(), nullable=False),
        sa.Column("url", sa.String(), nullable=False),
        sa.Column("exposure", sa.String(), nullable=False),
        sa.Column("served_model_name", sa.String(), nullable=False),
        sa.Column("ready", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        _ts("last_check_at", nullable=True, default=False),
        _ts("created_at"),
        _ts("updated_at"),
        _fk("deployment_id", "deployments.id", "deployment_endpoints", "deployments", "CASCADE"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_deployment_endpoints")),
        sa.UniqueConstraint(
            "deployment_id", "replica", name=op.f("uq_deployment_endpoints_deployment_id_replica")
        ),
    )

    op.create_table(
        "model_aliases",
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("project_id", sa.String(), nullable=False),
        sa.Column("name", sa.String(), nullable=False),
        sa.Column("routing_policy", sa.String(), server_default="round_robin", nullable=False),
        _ts("created_at"),
        _ts("updated_at"),
        sa.CheckConstraint(
            "routing_policy IN ('round_robin', 'least_connections', 'weighted', 'priority')",
            name=op.f("ck_model_aliases_routing_policy"),
        ),
        _fk("project_id", "projects.id", "model_aliases", "projects", "CASCADE"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_model_aliases")),
        sa.UniqueConstraint("project_id", "name", name=op.f("uq_model_aliases_project_id_name")),
    )

    op.create_table(
        "alias_targets",
        sa.Column("alias_id", sa.String(), nullable=False),
        sa.Column("deployment_id", sa.String(), nullable=False),
        sa.Column("weight", sa.Integer(), server_default=sa.text("1"), nullable=False),
        sa.Column("priority", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.CheckConstraint(
            "weight >= 0 AND priority >= 0", name=op.f("ck_alias_targets_non_negative")
        ),
        _fk("alias_id", "model_aliases.id", "alias_targets", "model_aliases", "CASCADE"),
        _fk("deployment_id", "deployments.id", "alias_targets", "deployments", "CASCADE"),
        sa.PrimaryKeyConstraint("alias_id", "deployment_id", name=op.f("pk_alias_targets")),
    )

    op.create_table(
        "usage_records",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("ts", sa.DateTime(timezone=True), nullable=False),
        sa.Column("api_key_id", sa.String(), nullable=True),
        sa.Column("project_id", sa.String(), nullable=True),
        sa.Column("deployment_id", sa.String(), nullable=True),
        sa.Column("model_name", sa.String(), nullable=False),
        sa.Column("endpoint", sa.String(), nullable=False),
        sa.Column("prompt_tokens", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("completion_tokens", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column(
            "tokens_estimated", sa.Boolean(), server_default=sa.text("false"), nullable=False
        ),
        sa.Column("status_code", sa.Integer(), nullable=False),
        sa.Column("ttft_ms", sa.Integer(), nullable=True),
        sa.Column("duration_ms", sa.Integer(), nullable=False),
        sa.Column("request_id", sa.String(), nullable=True),
        _fk("api_key_id", "api_keys.id", "usage_records", "api_keys", "SET NULL"),
        _fk("deployment_id", "deployments.id", "usage_records", "deployments", "SET NULL"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_usage_records")),
    )
    op.create_index("ix_usage_records_ts", "usage_records", ["ts"])
    op.create_index("ix_usage_records_project_id_ts", "usage_records", ["project_id", "ts"])


def downgrade() -> None:
    op.drop_index("ix_usage_records_project_id_ts", table_name="usage_records")
    op.drop_index("ix_usage_records_ts", table_name="usage_records")
    op.drop_table("usage_records")
    op.drop_table("alias_targets")
    op.drop_table("model_aliases")
    op.drop_table("deployment_endpoints")
    op.drop_index("ix_deployment_events_deployment_id_id", table_name="deployment_events")
    op.drop_table("deployment_events")
    op.drop_index("ix_deployments_model_version_id", table_name="deployments")
    op.drop_index("ix_deployments_state", table_name="deployments")
    op.drop_index("uq_deployments_project_id_idempotency_key", table_name="deployments")
    op.drop_index("uq_deployments_project_id_slug_live", table_name="deployments")
    op.drop_table("deployments")
    op.drop_table("clusters")
