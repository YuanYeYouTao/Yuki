"""Trusted model-context observation sources (dispatched, paid evidence)."""

from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, Index, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from yuki.persistence.models import Base


class ContextObservationModel(Base):
    __tablename__ = "model_context_observations"
    __table_args__ = (
        UniqueConstraint("source_key", name="uq_context_observation_source"),
        Index(
            "ix_context_observation_scope",
            "conversation_id",
            "generation",
            "actor_id",
            "read_scope",
            "created_at",
            "id",
        ),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    conversation_id: Mapped[str] = mapped_column(
        ForeignKey("canonical_conversations.id", ondelete="CASCADE"), nullable=False
    )
    generation: Mapped[int] = mapped_column(Integer, nullable=False)
    actor_id: Mapped[str] = mapped_column(String(128), nullable=False)
    read_scope: Mapped[str] = mapped_column(Text, nullable=False)
    source_key: Mapped[str] = mapped_column(String(256), nullable=False)
    source_work_id: Mapped[str | None] = mapped_column(
        ForeignKey("runtime_work.id", ondelete="SET NULL")
    )
    source_event_id: Mapped[int | None] = mapped_column(
        ForeignKey("chat_events.id", ondelete="CASCADE")
    )
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    privacy_generation: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    payload_json: Mapped[str] = mapped_column(Text, nullable=False)
    parent_sources_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    summary_view_key: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
