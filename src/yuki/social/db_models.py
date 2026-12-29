"""Content-free durable receipts for non-idempotent social effects."""

from datetime import datetime

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from yuki.persistence.models import Base


class SocialOperationModel(Base):
    __tablename__ = "social_operation_receipts"
    __table_args__ = (
        UniqueConstraint("source_turn_id", "tool_call_id", name="uq_social_operation_call"),
        CheckConstraint(
            "status IN ('prepared','executing','succeeded','failed','uncertain')",
            name="ck_social_operation_status",
        ),
        CheckConstraint("target_kind IN ('person','space')", name="ck_social_target_kind"),
        Index("ix_social_operation_target_time", "target_id", "created_at"),
        Index("ix_social_operation_event_id", "event_id"),
        Index("ix_social_dispatch_ready", "id", sqlite_where=text("next_part IS NOT NULL")),
        Index("ix_social_dispatch_claims", "status", sqlite_where=text("status='executing'")),
        Index("ix_social_operation_scope_updated", "source_conversation_id", "updated_at"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    source_turn_id: Mapped[str] = mapped_column(String(128), nullable=False)
    tool_call_id: Mapped[str] = mapped_column(String(128), nullable=False)
    source_conversation_id: Mapped[str] = mapped_column(String(36), nullable=False)
    action: Mapped[str] = mapped_column(String(32), nullable=False)
    payload_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    target_kind: Mapped[str] = mapped_column(String(16), nullable=False)
    target_id: Mapped[str] = mapped_column(String(36), nullable=False)
    presence_id: Mapped[str | None] = mapped_column(
        ForeignKey("account_assignments.id", ondelete="RESTRICT"), nullable=True
    )
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    platform_reference: Mapped[str | None] = mapped_column(String(255), nullable=True)
    error_category: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    event_id: Mapped[int | None] = mapped_column(
        ForeignKey("chat_events.id", onupdate="RESTRICT", ondelete="SET NULL"), nullable=True
    )
    # Original receipt facts outlive the source row; event_id remains its live FK.
    original_event_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    original_conversation_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    # Only new split-send parents record a plan. Historical NULL is unknowable.
    planned_parts: Mapped[int | None] = mapped_column(Integer, nullable=True)
    prepared_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Child -> frozen plan. A layout alone grants no dispatch authority. Only
    # a validated claim keeps its original source until settled or revoked.
    parent_operation_id: Mapped[str | None] = mapped_column(String(36))
    dispatch_source_json: Mapped[str | None] = mapped_column(Text)
    # A successful predecessor publishes its successor in the same transaction.
    next_part: Mapped[int | None] = mapped_column(Integer)


class SocialEmojiIntentModel(Base):
    """Recoverable selection input; delivery facts remain Social operation receipts."""

    __tablename__ = "social_emoji_intents"
    __table_args__ = (
        UniqueConstraint("source_turn_id", "tool_call_id", name="uq_social_emoji_call"),
        Index("ix_social_emoji_pending", "closed", "created_at", "id"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    source_turn_id: Mapped[str] = mapped_column(String(128), nullable=False)
    tool_call_id: Mapped[str] = mapped_column(String(128), nullable=False)
    source_conversation_id: Mapped[str] = mapped_column(
        ForeignKey("canonical_conversations.id", ondelete="CASCADE"), nullable=False
    )
    payload_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    target_kind: Mapped[str] = mapped_column(String(16), nullable=False)
    target_id: Mapped[str] = mapped_column(String(36), nullable=False)
    source_json: Mapped[str] = mapped_column(Text, nullable=False)
    intent_json: Mapped[str] = mapped_column(Text, nullable=False)
    selected_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Closed means selection has ended or the effect was handed to Social.
    # It never proves that a network send succeeded.
    closed: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("0"))
    error_category: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
