"""Phase 2 tables: models, model_versions, model_uploads, version_approvals."""

from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    ARRAY,
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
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
TASKS = "('chat', 'completion', 'embedding', 'vision-chat')"


def _created() -> Mapped[datetime]:
    return mapped_column(_TS, server_default=func.now(), nullable=False)


def _updated() -> Mapped[datetime]:
    return mapped_column(_TS, server_default=func.now(), onupdate=func.now(), nullable=False)


class ModelRow(Base):
    __tablename__ = "models"
    __table_args__ = (
        CheckConstraint(f"task IN {TASKS}", name="task"),
        # An archived model frees its name for a new model in the same project.
        Index(
            "uq_models_project_id_name_active",
            "project_id",
            "name",
            unique=True,
            postgresql_where=text("archived_at IS NULL"),
        ),
    )

    id: Mapped[str] = mapped_column(String, primary_key=True)
    project_id: Mapped[str] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), nullable=False
    )
    name: Mapped[str] = mapped_column(String, nullable=False)
    task: Mapped[str] = mapped_column(String, nullable=False)
    architecture: Mapped[str | None] = mapped_column(String, nullable=True)
    framework: Mapped[str | None] = mapped_column(String, nullable=True)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    archived_at: Mapped[datetime | None] = mapped_column(_TS, nullable=True)
    created_at: Mapped[datetime] = _created()
    updated_at: Mapped[datetime] = _updated()


class ModelVersionRow(Base):
    __tablename__ = "model_versions"
    __table_args__ = (
        CheckConstraint("status IN ('registering', 'ready', 'failed', 'archived')", name="status"),
        CheckConstraint("source IN ('upload', 'hub', 'mlflow')", name="source"),
        CheckConstraint("adapter_type IS NULL OR adapter_type = 'lora'", name="adapter_type"),
        UniqueConstraint("model_id", "version"),
        Index("ix_model_versions_model_id", "model_id"),
    )

    id: Mapped[str] = mapped_column(String, primary_key=True)
    model_id: Mapped[str] = mapped_column(
        ForeignKey("models.id", ondelete="CASCADE"), nullable=False
    )
    version: Mapped[str] = mapped_column(String, nullable=False)
    status: Mapped[str] = mapped_column(String, nullable=False)
    source: Mapped[str] = mapped_column(String, nullable=False)
    source_ref: Mapped[str | None] = mapped_column(String, nullable=True)
    artifact_uri: Mapped[str | None] = mapped_column(String, nullable=True)
    artifact_digest: Mapped[str | None] = mapped_column(String, nullable=True)
    size_bytes: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    format: Mapped[str | None] = mapped_column(String, nullable=True)
    quantization: Mapped[str | None] = mapped_column(String, nullable=True)
    context_length: Mapped[int | None] = mapped_column(Integer, nullable=True)
    required_gpu_memory_gib: Mapped[Decimal | None] = mapped_column(Numeric(8, 2), nullable=True)
    supported_engines: Mapped[list[str]] = mapped_column(
        ARRAY(Text), nullable=False, server_default=text("'{}'::text[]")
    )
    base_version_id: Mapped[str | None] = mapped_column(
        ForeignKey("model_versions.id", ondelete="SET NULL"), nullable=True
    )
    adapter_type: Mapped[str | None] = mapped_column(String, nullable=True)
    license: Mapped[str | None] = mapped_column(String, nullable=True)
    registry_ref: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    extra: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    created_at: Mapped[datetime] = _created()
    updated_at: Mapped[datetime] = _updated()


class ModelUploadRow(Base):
    """An upload session: the files announced for a version and their S3 multipart state."""

    __tablename__ = "model_uploads"
    __table_args__ = (
        CheckConstraint("status IN ('open', 'completed', 'aborted', 'failed')", name="status"),
        Index("ix_model_uploads_version_id", "version_id"),
    )

    id: Mapped[str] = mapped_column(String, primary_key=True)
    version_id: Mapped[str] = mapped_column(
        ForeignKey("model_versions.id", ondelete="CASCADE"), nullable=False
    )
    status: Mapped[str] = mapped_column(String, nullable=False)
    files: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB, nullable=False, server_default=text("'[]'::jsonb")
    )
    expires_at: Mapped[datetime] = mapped_column(_TS, nullable=False)
    created_by: Mapped[str | None] = mapped_column(
        ForeignKey("principals.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = _created()
    updated_at: Mapped[datetime] = _updated()


class VersionApprovalRow(Base):
    """Schema only in Phase 2; the promotion workflow arrives in Phase 6."""

    __tablename__ = "version_approvals"
    __table_args__ = (
        PrimaryKeyConstraint("version_id", "environment"),
        CheckConstraint("status IN ('pending', 'approved', 'rejected')", name="status"),
    )

    version_id: Mapped[str] = mapped_column(
        ForeignKey("model_versions.id", ondelete="CASCADE"), nullable=False
    )
    environment: Mapped[str] = mapped_column(String, nullable=False)
    status: Mapped[str] = mapped_column(String, nullable=False)
    decided_by: Mapped[str | None] = mapped_column(
        ForeignKey("principals.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = _created()
    updated_at: Mapped[datetime] = _updated()
