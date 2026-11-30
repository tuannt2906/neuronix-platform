"""Phase 3 tables: clusters, deployments (+events, endpoints), aliases and usage records."""

from datetime import datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Identity,
    Index,
    Integer,
    PrimaryKeyConstraint,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from neuronix.database.orm.base import Base

_TS = DateTime(timezone=True)
STATES = (
    "('PENDING', 'SCHEDULING', 'LOADING', 'READY', 'DEGRADED', 'FAILED', 'TERMINATING',"
    " 'TERMINATED')"
)


def _created() -> Mapped[datetime]:
    return mapped_column(_TS, server_default=func.now(), nullable=False)


def _updated() -> Mapped[datetime]:
    return mapped_column(_TS, server_default=func.now(), onupdate=func.now(), nullable=False)


class ClusterRow(Base):
    """Declared by profile files; synced by the worker so the API can show status and inventory."""

    __tablename__ = "clusters"
    __table_args__ = (
        CheckConstraint("status IN ('unknown', 'ready', 'unreachable', 'disabled')", name="status"),
    )

    id: Mapped[str] = mapped_column(String, primary_key=True)  # the profile name
    adapter_kind: Mapped[str] = mapped_column(String, nullable=False)
    environment: Mapped[str] = mapped_column(String, nullable=False)
    status: Mapped[str] = mapped_column(String, nullable=False, server_default="unknown")
    status_detail: Mapped[str | None] = mapped_column(Text, nullable=True)
    profile_snapshot: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    profile_hash: Mapped[str] = mapped_column(String, nullable=False)
    gpu_inventory: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    last_seen_at: Mapped[datetime | None] = mapped_column(_TS, nullable=True)
    created_at: Mapped[datetime] = _created()
    updated_at: Mapped[datetime] = _updated()


class DeploymentRow(Base):
    __tablename__ = "deployments"
    __table_args__ = (
        CheckConstraint(f"state IN {STATES}", name="state"),
        CheckConstraint(
            "replicas >= 0 AND min_ready >= 0 AND gpus_per_replica >= 0", name="counts"
        ),
        # A slug is reusable once its previous deployment is TERMINATED.
        Index(
            "uq_deployments_project_id_slug_live",
            "project_id",
            "slug",
            unique=True,
            postgresql_where=text("state <> 'TERMINATED'"),
        ),
        Index(
            "uq_deployments_project_id_idempotency_key",
            "project_id",
            "idempotency_key",
            unique=True,
            postgresql_where=text("idempotency_key IS NOT NULL"),
        ),
        Index("ix_deployments_state", "state"),
        Index("ix_deployments_model_version_id", "model_version_id"),
    )

    id: Mapped[str] = mapped_column(String, primary_key=True)
    project_id: Mapped[str] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), nullable=False
    )
    slug: Mapped[str] = mapped_column(String, nullable=False)
    model_version_id: Mapped[str] = mapped_column(
        ForeignKey("model_versions.id", ondelete="RESTRICT"), nullable=False
    )
    cluster_id: Mapped[str] = mapped_column(
        ForeignKey("clusters.id", ondelete="RESTRICT"), nullable=False
    )
    engine: Mapped[str] = mapped_column(String, nullable=False)
    gpu_class: Mapped[str] = mapped_column(String, nullable=False)
    gpus_per_replica: Mapped[int] = mapped_column(Integer, nullable=False)
    replicas: Mapped[int] = mapped_column(Integer, nullable=False)
    min_ready: Mapped[int] = mapped_column(Integer, nullable=False)
    engine_params: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    timeouts: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    state: Mapped[str] = mapped_column(String, nullable=False)
    state_since: Mapped[datetime] = mapped_column(_TS, server_default=func.now(), nullable=False)
    reason_code: Mapped[str | None] = mapped_column(String, nullable=True)
    message: Mapped[str | None] = mapped_column(Text, nullable=True)
    generation: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default=text("1"))
    observed_generation: Mapped[int] = mapped_column(
        BigInteger, nullable=False, server_default=text("0")
    )
    serving_generation: Mapped[int] = mapped_column(
        BigInteger, nullable=False, server_default=text("0")
    )
    idempotency_key: Mapped[str | None] = mapped_column(String, nullable=True)
    created_by: Mapped[str | None] = mapped_column(
        ForeignKey("principals.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = _created()
    updated_at: Mapped[datetime] = _updated()


class DeploymentEventRow(Base):
    __tablename__ = "deployment_events"
    __table_args__ = (Index("ix_deployment_events_deployment_id_id", "deployment_id", "id"),)

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    deployment_id: Mapped[str] = mapped_column(
        ForeignKey("deployments.id", ondelete="CASCADE"), nullable=False
    )
    from_state: Mapped[str | None] = mapped_column(String, nullable=True)
    to_state: Mapped[str] = mapped_column(String, nullable=False)
    reason_code: Mapped[str | None] = mapped_column(String, nullable=True)
    message: Mapped[str | None] = mapped_column(Text, nullable=True)
    generation: Mapped[int] = mapped_column(BigInteger, nullable=False)
    observed_at: Mapped[datetime] = mapped_column(_TS, server_default=func.now(), nullable=False)


class DeploymentEndpointRow(Base):
    __tablename__ = "deployment_endpoints"
    __table_args__ = (UniqueConstraint("deployment_id", "replica"),)

    id: Mapped[str] = mapped_column(String, primary_key=True)
    deployment_id: Mapped[str] = mapped_column(
        ForeignKey("deployments.id", ondelete="CASCADE"), nullable=False
    )
    replica: Mapped[str] = mapped_column(String, nullable=False)
    url: Mapped[str] = mapped_column(String, nullable=False)
    exposure: Mapped[str] = mapped_column(String, nullable=False)
    served_model_name: Mapped[str] = mapped_column(String, nullable=False)
    ready: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("false"))
    last_check_at: Mapped[datetime | None] = mapped_column(_TS, nullable=True)
    created_at: Mapped[datetime] = _created()
    updated_at: Mapped[datetime] = _updated()


class ModelAliasRow(Base):
    __tablename__ = "model_aliases"
    __table_args__ = (
        UniqueConstraint("project_id", "name"),
        CheckConstraint(
            "routing_policy IN ('round_robin', 'least_connections', 'weighted', 'priority')",
            name="routing_policy",
        ),
    )

    id: Mapped[str] = mapped_column(String, primary_key=True)
    project_id: Mapped[str] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), nullable=False
    )
    name: Mapped[str] = mapped_column(String, nullable=False)
    routing_policy: Mapped[str] = mapped_column(
        String, nullable=False, server_default="round_robin"
    )
    created_at: Mapped[datetime] = _created()
    updated_at: Mapped[datetime] = _updated()


class AliasTargetRow(Base):
    __tablename__ = "alias_targets"
    __table_args__ = (
        PrimaryKeyConstraint("alias_id", "deployment_id"),
        CheckConstraint("weight >= 0 AND priority >= 0", name="non_negative"),
    )

    alias_id: Mapped[str] = mapped_column(
        ForeignKey("model_aliases.id", ondelete="CASCADE"), nullable=False
    )
    deployment_id: Mapped[str] = mapped_column(
        ForeignKey("deployments.id", ondelete="CASCADE"), nullable=False
    )
    weight: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("1"))
    priority: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))


class UsageRecordRow(Base):
    """One row per inference request. Month partitioning is a Phase 6 retention concern."""

    __tablename__ = "usage_records"
    __table_args__ = (
        Index("ix_usage_records_ts", "ts"),
        Index("ix_usage_records_project_id_ts", "project_id", "ts"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    ts: Mapped[datetime] = mapped_column(_TS, nullable=False)
    api_key_id: Mapped[str | None] = mapped_column(
        ForeignKey("api_keys.id", ondelete="SET NULL"), nullable=True
    )
    project_id: Mapped[str | None] = mapped_column(String, nullable=True)
    deployment_id: Mapped[str | None] = mapped_column(
        ForeignKey("deployments.id", ondelete="SET NULL"), nullable=True
    )
    model_name: Mapped[str] = mapped_column(String, nullable=False)
    endpoint: Mapped[str] = mapped_column(String, nullable=False)
    prompt_tokens: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    completion_tokens: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0")
    )
    tokens_estimated: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false")
    )
    status_code: Mapped[int] = mapped_column(Integer, nullable=False)
    ttft_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    duration_ms: Mapped[int] = mapped_column(Integer, nullable=False)
    request_id: Mapped[str | None] = mapped_column(String, nullable=True)
