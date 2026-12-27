"""SQLAlchemy model for content-free model invocation telemetry."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from yuki.persistence.models import Base


class ModelInvocationModel(Base):
    """One model request without prompt, user, tool payload, or reasoning text."""

    __tablename__ = "model_invocations"
    __table_args__ = (
        CheckConstraint("latency_seconds >= 0", name="ck_model_invocations_latency"),
        Index("ix_model_invocations_task_created", "task", "created_at"),
        Index("ix_model_invocations_profile_created", "profile_id", "created_at"),
        Index(
            "ix_model_invocations_plan_created",
            "plan_account",
            "created_at",
            sqlite_where=text("plan_account != ''"),
        ),
        Index("ix_model_invocations_created", "created_at"),
        Index("ix_model_invocations_runtime_turn", "runtime_turn_id"),
        Index("ix_model_invocations_canonical_conversation_id", "canonical_conversation_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    # Opaque whole-turn correlation id (3.6.0-R1); NULL outside a bound turn.
    runtime_turn_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    task: Mapped[str] = mapped_column(String(64), nullable=False)
    profile_id: Mapped[str] = mapped_column(String(64), nullable=False)
    provider: Mapped[str] = mapped_column(String(64), nullable=False)
    model: Mapped[str] = mapped_column(String(256), nullable=False)
    success: Mapped[bool] = mapped_column(Boolean, nullable=False)
    # The head in force for this request, including a Work pinned across a hot reload.
    route_head_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    reported_cost: Mapped[float | None] = mapped_column(Float, nullable=True)
    # Subscription label at dispatch. Empty for API calls, NULL for older records.
    plan_account: Mapped[str | None] = mapped_column(String, nullable=True)
    # Estimate at the rate in force for this call. NULL when unknown.
    plan_credits: Mapped[float | None] = mapped_column(Float, nullable=True)
    prompt_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    completion_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    total_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    cached_prompt_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    cache_creation_input_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    cache_creation_5m_input_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    cache_creation_1h_input_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # NULL marks historical/uninstrumented rows; zero means no HTTP dispatch.
    physical_request_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    unknown_usage_request_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    native_search_requested: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    latency_seconds: Mapped[float] = mapped_column(Float, nullable=False)
    error_category: Mapped[str | None] = mapped_column(String(128), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    canonical_conversation_id: Mapped[str | None] = mapped_column(
        String(36),
        ForeignKey("canonical_conversations.id", onupdate="RESTRICT", ondelete="RESTRICT"),
        nullable=True,
    )
    # Main / execution_compact / public_compact of a Main chain; NULL for other
    # task requests and for rows written before 0161 (unknown, not backfilled).
    request_kind: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # The ChatRequest.request_chain_id, or the drawing run ID for image_generation.
    # A compact request carries the chain it compacts, the following Main request the new chain.
    request_chain_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
