"""SQLAlchemy schema for the person-centric event ledger and memories."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Connection,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Table,
    Text,
    UniqueConstraint,
    event,
    text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

from yuki.domain.audio import transcript_context
from yuki.identity.sql_constraints import uuid4_text36_sql
from yuki.persistence.artifact_refs import ARTIFACT_REFERENCE_TRIGGERS


class Base(DeclarativeBase):
    """Declarative metadata root."""


class PersonAliasModel(Base):
    """A nickname or group card observed for one canonical Person."""

    __tablename__ = "person_aliases"
    __table_args__ = (
        Index(
            "uq_person_alias_scope",
            "canonical_person_id",
            text("COALESCE(canonical_space_id, '')"),
            "alias",
            unique=True,
        ),
        Index(
            "ix_person_aliases_person_last_seen",
            "canonical_person_id",
            "last_seen_at",
        ),
        Index("ix_person_aliases_canonical_person_id", "canonical_person_id"),
        Index("ix_person_aliases_canonical_space_id", "canonical_space_id"),
        Index(
            "ix_person_aliases_nickname_current",
            "canonical_person_id",
            "last_seen_at",
            "id",
            sqlite_where=text("alias_type = 'nickname' AND canonical_space_id IS NULL"),
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    alias: Mapped[str] = mapped_column(String(128), nullable=False)
    alias_type: Mapped[str] = mapped_column(String(24), nullable=False)
    first_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    canonical_person_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("persons.id", onupdate="RESTRICT", ondelete="RESTRICT"),
        nullable=False,
    )
    canonical_space_id: Mapped[str | None] = mapped_column(
        String(36),
        ForeignKey("spaces.id", onupdate="RESTRICT", ondelete="RESTRICT"),
        nullable=True,
    )


class MembershipModel(Base):
    """Original Person observations inside a Space, independent of account names."""

    __tablename__ = "memberships"
    __table_args__ = (
        Index("ix_memberships_canonical_person_id", "canonical_person_id"),
        Index("ix_memberships_canonical_space_id", "canonical_space_id"),
    )

    first_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    canonical_person_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("persons.id", onupdate="RESTRICT", ondelete="RESTRICT"),
        primary_key=True,
        nullable=False,
    )
    canonical_space_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("spaces.id", onupdate="RESTRICT", ondelete="RESTRICT"),
        primary_key=True,
        nullable=False,
    )


class ChatEventModel(Base):
    """An immutable message or explicitly typed external conversation event."""

    __tablename__ = "chat_events"
    __table_args__ = (
        Index("ix_chat_events_scope_time", "scope_type", "occurred_at"),
        Index(
            "ix_chat_events_conversation_message_sender_time",
            "canonical_conversation_id",
            "sender_user_id",
            "occurred_at",
            "id",
            sqlite_where=text("suppression_status = 'keeper' AND event_kind = 'message'"),
        ),
        Index("ix_chat_events_automation", "automation_id", "automation_run_id"),
        Index(
            "ix_chat_events_bot_scope_group_id",
            "bot_user_id",
            "scope_type",
            "group_id",
            "id",
        ),
        Index(
            "uq_chat_events_external_event_target",
            "source_plugin_id",
            "external_event_key",
            "canonical_conversation_id",
            "scope_type",
            "external_target_id",
            unique=True,
            sqlite_where=text("event_kind = 'external_event'"),
        ),
        Index("ix_chat_events_canonical_event_id", "canonical_event_id"),
        Index(
            "ix_chat_events_native_reference",
            "canonical_conversation_id",
            "native_message_id",
            sqlite_where=text("native_message_id IS NOT NULL AND suppression_status = 'keeper'"),
        ),
        Index(
            # Group file messages have no platform message ID; quotes link by file_id.
            "ix_chat_events_unreferenced_outbound",
            "canonical_conversation_id",
            "id",
            sqlite_where=text(
                "direction = 'outbound' AND native_message_id IS NULL "
                "AND suppression_status = 'keeper'"
            ),
        ),
        Index(
            "ix_chat_events_social_source_author",
            "author_person_id",
            "id",
            sqlite_where=text("direction = 'inbound' AND author_kind = 'person'"),
        ),
        Index("ix_chat_events_canonical_conversation_id", "canonical_conversation_id"),
        Index(
            "ix_chat_events_conversation_author", "canonical_conversation_id", "author_person_id"
        ),
        Index("ix_chat_events_conversation_occurred", "canonical_conversation_id", "occurred_at"),
        Index("ix_chat_events_caused_by_event_id", "caused_by_event_id"),
        Index("ix_chat_events_reply_to_event_id", "reply_to_event_id"),
        Index(
            "uq_chat_events_canonical_event_keeper",
            "canonical_event_id",
            unique=True,
            sqlite_where=text("suppression_status = 'keeper'"),
        ),
        CheckConstraint(
            "(event_kind = 'message' AND source_plugin_id IS NULL "
            "AND external_source IS NULL AND external_event_key IS NULL "
            "AND external_event_type IS NULL AND external_payload_json IS NULL "
            "AND external_target_id IS NULL) OR "
            "(event_kind = 'external_event' AND source_plugin_id IS NOT NULL "
            "AND external_source IS NOT NULL AND external_event_key IS NOT NULL "
            "AND external_event_type IS NOT NULL AND external_payload_json IS NOT NULL "
            "AND external_target_id IS NOT NULL AND origin = 'plugin_background' "
            "AND direction = 'external')",
            name="ck_chat_events_kind_payload",
        ),
        CheckConstraint(
            "author_kind IN ('person', 'yuki', 'external_bot', 'system', 'account')",
            name="ck_chat_events_author_kind",
        ),
        CheckConstraint(
            uuid4_text36_sql("canonical_event_id"),
            name="ck_chat_events_canonical_event_id",
        ),
        CheckConstraint(
            "(author_kind = 'account' AND author_account_id IS NOT NULL "
            "AND author_person_id IS NULL AND author_presence_id IS NULL) OR "
            "(author_kind = 'person' AND author_person_id IS NOT NULL "
            "AND author_presence_id IS NULL AND author_account_id IS NULL) OR "
            "(author_kind = 'yuki' AND author_person_id IS NULL "
            "AND author_presence_id IS NOT NULL AND author_account_id IS NULL) OR "
            "(author_kind IN ('external_bot', 'system') AND author_person_id IS NULL "
            "AND author_presence_id IS NULL AND author_account_id IS NULL)",
            name="ck_chat_events_author",
        ),
        CheckConstraint(
            "canonical_conversation_id IS NOT NULL OR "
            "(author_kind = 'account' AND scope_type = 'private' AND direction = 'inbound')",
            name="ck_chat_events_conversation",
        ),
        CheckConstraint(
            "suppression_status IN ('keeper', 'duplicate')",
            name="ck_chat_events_suppression_status",
        ),
        CheckConstraint(
            "suppression_status != 'duplicate' OR utterance_fingerprint IS NOT NULL",
            name="ck_chat_events_duplicate_fingerprint",
        ),
        {"sqlite_autoincrement": True},
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    bot_user_id: Mapped[str] = mapped_column(String(64), nullable=False)
    origin_key: Mapped[str | None] = mapped_column(String, nullable=True)
    native_message_id: Mapped[str | None] = mapped_column(String, nullable=True)
    scope_type: Mapped[str] = mapped_column(String(16), nullable=False)
    group_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    private_peer_user_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    sender_user_id: Mapped[str] = mapped_column(String(64), nullable=False)
    sender_nickname: Mapped[str] = mapped_column(
        String(128), nullable=False, default="", server_default=text("''")
    )
    sender_group_card: Mapped[str] = mapped_column(
        String(128), nullable=False, default="", server_default=text("''")
    )
    direction: Mapped[str] = mapped_column(String(16), nullable=False)
    event_kind: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default="message",
        server_default=text("'message'"),
    )
    source_plugin_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    external_source: Mapped[str | None] = mapped_column(String(64), nullable=True)
    external_event_key: Mapped[str | None] = mapped_column(String(255), nullable=True)
    external_event_type: Mapped[str | None] = mapped_column(String(128), nullable=True)
    external_resume_wait: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="0"
    )
    external_payload_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    external_target_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    content: Mapped[str] = mapped_column(Text, nullable=False, default="")
    visual_summary: Mapped[str] = mapped_column(Text, nullable=False, default="")
    audio_transcript: Mapped[str] = mapped_column(
        Text, nullable=False, default="", server_default=""
    )

    @property
    def evidence_content(self) -> str:
        if not self.audio_transcript:
            return self.content
        speech = transcript_context(self.audio_transcript, include_replies=False)
        return f"{self.content}\n{speech}".strip()

    segments_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    reply_to_message_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    reply_to_event_id: Mapped[int | None] = mapped_column(
        ForeignKey("chat_events.id", onupdate="RESTRICT", ondelete="RESTRICT"), nullable=True
    )
    origin: Mapped[str] = mapped_column(String(32), nullable=False, default="user_message")
    automation_id: Mapped[int | None] = mapped_column(
        ForeignKey("automations.id", ondelete="SET NULL"), nullable=True
    )
    automation_run_id: Mapped[int | None] = mapped_column(
        ForeignKey("automation_runs.id", ondelete="SET NULL"), nullable=True
    )
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    canonical_event_id: Mapped[str] = mapped_column(String(36), nullable=False)
    canonical_conversation_id: Mapped[str | None] = mapped_column(
        String(36),
        ForeignKey("canonical_conversations.id", onupdate="RESTRICT", ondelete="RESTRICT"),
        nullable=True,
    )
    author_account_id: Mapped[str | None] = mapped_column(
        ForeignKey("accounts.id", ondelete="RESTRICT")
    )
    author_kind: Mapped[str] = mapped_column(String(16), nullable=False)
    author_person_id: Mapped[str | None] = mapped_column(
        String(36),
        ForeignKey("persons.id", onupdate="RESTRICT", ondelete="RESTRICT"),
        nullable=True,
    )
    author_presence_id: Mapped[str | None] = mapped_column(
        String(36),
        ForeignKey("account_assignments.id", onupdate="RESTRICT", ondelete="RESTRICT"),
        nullable=True,
    )
    ingress_presence_id: Mapped[str | None] = mapped_column(
        String(36),
        ForeignKey("account_assignments.id", onupdate="RESTRICT", ondelete="RESTRICT"),
        nullable=True,
    )
    utterance_fingerprint: Mapped[str | None] = mapped_column(String(64), nullable=True)
    suppression_status: Mapped[str] = mapped_column(String(16), nullable=False)
    ingress_provider: Mapped[str | None] = mapped_column(String(32), nullable=True)
    ingress_gateway_instance_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    caused_by_event_id: Mapped[int | None] = mapped_column(
        ForeignKey("chat_events.id", onupdate="RESTRICT", ondelete="RESTRICT"),
        nullable=True,
    )


class ChatEventArtifactRefModel(Base):
    """An original event's artifact/version pairs, with no copied authority or owner."""

    __tablename__ = "chat_event_artifact_refs"
    __table_args__ = (
        Index("ix_chat_event_artifact_refs_artifact_version", "artifact_id", "version", "event_id"),
    )
    event_id: Mapped[int] = mapped_column(
        ForeignKey("chat_events.id", ondelete="CASCADE"), primary_key=True
    )
    artifact_id: Mapped[str] = mapped_column(Text, primary_key=True)
    version: Mapped[str] = mapped_column(Text, primary_key=True)


@event.listens_for(ChatEventArtifactRefModel.__table__, "after_create")
def _install_artifact_references(_table: Table, connection: Connection, **_kwargs: object) -> None:
    for statement in ARTIFACT_REFERENCE_TRIGGERS.values():
        connection.exec_driver_sql(statement)


class CanonicalGenerationResetModel(Base):
    """Idempotent offline administrator reset of one canonical conversation."""

    __tablename__ = "canonical_generation_reset_batches"

    batch_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    conversation_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("canonical_conversations.id", ondelete="CASCADE"), primary_key=True
    )
    prior_generation: Mapped[int] = mapped_column(Integer, nullable=False)
    new_generation: Mapped[int] = mapped_column(Integer, nullable=False)
    floor_event_id: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class ConversationMediaItemModel(Base):
    """An original attachment, or a reply original observed with this receive event."""

    __tablename__ = "conversation_media_items"
    __table_args__ = (
        Index("ix_conversation_media_scope_event", "conversation_id", "source_event_id"),
        Index("ix_conversation_media_expiry", "expires_at"),
        CheckConstraint(
            "attachment_index >= 0 AND segment_index >= 0", name="ck_conversation_media_indices"
        ),
        CheckConstraint(
            "cache_status IN ('uncached', 'cached', 'expired')", name="ck_conversation_media_status"
        ),
    )

    source_event_id: Mapped[int] = mapped_column(
        ForeignKey("chat_events.id", ondelete="CASCADE"), primary_key=True
    )
    attachment_index: Mapped[int] = mapped_column(Integer, primary_key=True)
    conversation_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("canonical_conversations.id", ondelete="CASCADE"), nullable=False
    )
    generation: Mapped[int] = mapped_column(Integer, nullable=False)
    segment_index: Mapped[int] = mapped_column(Integer, nullable=False)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    source_snapshot_json: Mapped[str | None] = mapped_column(Text)
    display_name: Mapped[str] = mapped_column(Text, nullable=False, default="")
    declared_size: Mapped[int | None] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    cache_status: Mapped[str] = mapped_column(String(16), nullable=False, default="uncached")
    content_sha256: Mapped[str | None] = mapped_column(String(64))
    cached_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cache_name: Mapped[str | None] = mapped_column(String(100))


class MediaAnalysisModel(Base):
    """A short-lived structured visual observation without source image data."""

    __tablename__ = "media_analyses"
    __table_args__ = (
        CheckConstraint(
            "analysis_mode IN ('general', 'meme', 'ocr', 'question')",
            name="ck_media_analyses_analysis_mode",
        ),
        CheckConstraint(
            "segment_index >= 0",
            name="ck_media_analyses_segment_index",
        ),
        UniqueConstraint(
            "content_hash",
            "analysis_mode",
            "question_hash",
            "model",
            "prompt_version",
            name="uq_media_analyses_cache_key",
        ),
        Index("ix_media_analyses_content_hash", "content_hash"),
        Index("ix_media_analyses_expires_at", "expires_at"),
        Index(
            "ix_media_analyses_source_event_segment",
            "source_event_id",
            "segment_index",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    source_event_id: Mapped[int | None] = mapped_column(
        ForeignKey("chat_events.id", ondelete="CASCADE"), nullable=True
    )
    segment_index: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    analysis_mode: Mapped[str] = mapped_column(String(16), nullable=False)
    question_hash: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    provider: Mapped[str] = mapped_column(String(32), nullable=False)
    model: Mapped[str] = mapped_column(String(128), nullable=False)
    prompt_version: Mapped[str] = mapped_column(String(64), nullable=False)
    observation_json: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class MemoryFactModel(Base):
    """A versioned fact with a backend-owned person/group scope."""

    __tablename__ = "memory_facts"
    __table_args__ = (
        CheckConstraint(
            "scope_type IN ('person', 'person_group', 'group', 'self')",
            name="ck_memory_facts_scope_type",
        ),
        CheckConstraint(
            "kind IN ('fact', 'preference', 'episode')",
            name="ck_memory_facts_kind",
        ),
        CheckConstraint(
            "source_type IN ('automatic', 'explicit', 'rebuild')",
            name="ck_memory_facts_source_type",
        ),
        CheckConstraint(
            "status IN ('active', 'contested', 'superseded', 'invalidated')",
            name="ck_memory_facts_status",
        ),
        CheckConstraint(
            "review_state IN ('legacy_unreviewed', 'verified', 'quarantined')",
            name="ck_memory_facts_review_state",
        ),
        CheckConstraint(
            "authority IN ('explicit', 'self_report', 'group_report', 'third_party', "
            "'agent_reflection')",
            name="ck_memory_facts_authority",
        ),
        CheckConstraint(
            "authority != 'agent_reflection' OR scope_type = 'self'",
            name="ck_memory_facts_agent_reflection_scope",
        ),
        CheckConstraint(
            "conflict_state IN ('clear', 'contested')",
            name="ck_memory_facts_conflict_state",
        ),
        CheckConstraint(
            "status != 'contested' OR conflict_state = 'contested'",
            name="ck_memory_facts_contested_state",
        ),
        CheckConstraint(
            "(status = 'invalidated' AND invalidated_reason IS NOT NULL) OR "
            "(status != 'invalidated' AND invalidated_reason IS NULL)",
            name="ck_memory_facts_invalidation_reason",
        ),
        CheckConstraint("importance BETWEEN 1 AND 5", name="ck_memory_facts_importance"),
        CheckConstraint("confidence BETWEEN 0 AND 1", name="ck_memory_facts_confidence"),
        CheckConstraint(
            "(scope_type = 'person' AND canonical_subject_person_id IS NOT NULL "
            "AND canonical_subject_space_id IS NULL) OR "
            "(scope_type = 'person_group' AND canonical_subject_person_id IS NOT NULL "
            "AND canonical_subject_space_id IS NOT NULL) OR "
            "(scope_type = 'group' AND canonical_subject_person_id IS NULL "
            "AND canonical_subject_space_id IS NOT NULL) OR "
            "(scope_type = 'self' AND canonical_subject_person_id IS NULL "
            "AND canonical_subject_space_id IS NULL)",
            name="ck_memory_facts_scope_identity",
        ),
        CheckConstraint(
            "(scope_type != 'self' AND visibility_type IS NULL AND "
            "canonical_visibility_person_id IS NULL "
            "AND canonical_visibility_space_id IS NULL) OR "
            "(scope_type = 'self' AND ("
            "(visibility_type = 'global' AND canonical_visibility_person_id IS NULL AND "
            "canonical_visibility_space_id IS NULL) OR "
            "(visibility_type = 'private' AND canonical_visibility_person_id IS NOT NULL AND "
            "canonical_visibility_space_id IS NULL) OR "
            "(visibility_type = 'group' AND canonical_visibility_person_id IS NULL AND "
            "canonical_visibility_space_id IS NOT NULL)))",
            name="ck_memory_facts_self_visibility",
        ),
        Index(
            "ix_memory_facts_scope_status_updated",
            "scope_type",
            "canonical_subject_person_id",
            "canonical_subject_space_id",
            "status",
            "updated_at",
        ),
        Index("ix_memory_facts_canonical_subject_person_id", "canonical_subject_person_id"),
        Index("ix_memory_facts_status_valid_until_id", "status", "valid_until", "id"),
        Index("ix_memory_facts_canonical_subject_space_id", "canonical_subject_space_id"),
        Index(
            "ix_memory_facts_canonical_visibility_person_id",
            "canonical_visibility_person_id",
        ),
        Index("ix_memory_facts_canonical_visibility_space_id", "canonical_visibility_space_id"),
        # Successor lookups ``supersedes_id IN (...)`` (P2.1 §11.1, migration 0165).
        Index(
            "ix_memory_facts_supersedes_id",
            "supersedes_id",
            sqlite_where=text("supersedes_id IS NOT NULL"),
        ),
        Index(
            "ix_memory_facts_prompt_before_title",
            "id",
            sqlite_where=text("prompt_before_title IS NOT NULL"),
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    scope_type: Mapped[str] = mapped_column(String(16), nullable=False)
    visibility_type: Mapped[str | None] = mapped_column(String(16), nullable=True)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    memory_key: Mapped[str] = mapped_column(String(128), nullable=False)
    category: Mapped[str] = mapped_column(String(64), nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    normalized_content: Mapped[str] = mapped_column(Text, nullable=False)
    # Episode title (memory layering P2); every other kind keeps NULL.
    title: Mapped[str | None] = mapped_column(Text, nullable=True)
    importance: Mapped[int] = mapped_column(Integer, nullable=False, default=3)
    confidence: Mapped[float] = mapped_column(Float, nullable=False, default=1.0)
    source_type: Mapped[str] = mapped_column(String(16), nullable=False)
    authority: Mapped[str] = mapped_column(
        String(16), nullable=False, default="self_report", server_default="self_report"
    )
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="active")
    conflict_state: Mapped[str] = mapped_column(
        String(16), nullable=False, default="clear", server_default="clear"
    )
    supersedes_id: Mapped[int | None] = mapped_column(
        ForeignKey("memory_facts.id", ondelete="SET NULL"), nullable=True
    )
    valid_from: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    valid_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_confirmed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("CURRENT_TIMESTAMP")
    )
    invalidated_reason: Mapped[str | None] = mapped_column(String(40), nullable=True)
    validation_version: Mapped[str] = mapped_column(
        String(32), nullable=False, default="memory-v2-quality-v1", server_default="legacy"
    )
    last_audited_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    review_state: Mapped[str] = mapped_column(
        String(24),
        nullable=False,
        default="verified",
        server_default="legacy_unreviewed",
    )
    canonical_subject_person_id: Mapped[str | None] = mapped_column(
        String(36),
        ForeignKey("persons.id", onupdate="RESTRICT", ondelete="RESTRICT"),
        nullable=True,
    )
    canonical_subject_space_id: Mapped[str | None] = mapped_column(
        String(36),
        ForeignKey("spaces.id", onupdate="RESTRICT", ondelete="RESTRICT"),
        nullable=True,
    )
    canonical_visibility_person_id: Mapped[str | None] = mapped_column(
        String(36),
        ForeignKey("persons.id", onupdate="RESTRICT", ondelete="RESTRICT"),
        nullable=True,
    )
    canonical_visibility_space_id: Mapped[str | None] = mapped_column(
        String(36),
        ForeignKey("spaces.id", onupdate="RESTRICT", ondelete="RESTRICT"),
        nullable=True,
    )
    prompt_before_title: Mapped[str | None] = mapped_column(Text)


class MemoryResidentSetModel(Base):
    """A group's or SELF's ordered resident core set: fact IDs only, never memory text.

    A derived view over ``memory_facts``. Rendering re-applies every filter, so
    rows never need syncing when facts change; see the memory layering P1 task book.
    Person core sets were replaced by profiles (0164); ``owner_person_id`` stays
    NULL.
    """

    __tablename__ = "memory_resident_sets"
    __table_args__ = (
        CheckConstraint(
            "(owner_kind = 'space' AND owner_space_id IS NOT NULL AND owner_person_id IS NULL)"
            " OR (owner_kind = 'self' AND owner_person_id IS NULL AND owner_space_id IS NULL)",
            name="ck_memory_resident_sets_owner",
        ),
        CheckConstraint(
            "source IN ('dream', 'owner') AND (owner_kind != 'self' OR source = 'owner')",
            name="ck_memory_resident_sets_source",
        ),
        Index(
            "uq_memory_resident_sets_owner",
            "owner_kind",
            text("COALESCE(owner_person_id, '')"),
            text("COALESCE(owner_space_id, '')"),
            unique=True,
        ),
        Index(
            "ix_memory_resident_sets_prompt_before_json",
            "id",
            sqlite_where=text("prompt_before_json IS NOT NULL"),
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    owner_kind: Mapped[str] = mapped_column(String(16), nullable=False)
    owner_person_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("persons.id", ondelete="CASCADE")
    )
    owner_space_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("spaces.id", ondelete="CASCADE")
    )
    fact_ids_json: Mapped[str] = mapped_column(Text, nullable=False, server_default="[]")
    source: Mapped[str] = mapped_column(String(16), nullable=False)
    considered_through_fact_id: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default="0"
    )
    revision: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    selected_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    prompt_before_json: Mapped[str | None] = mapped_column(Text)


class MemoryEpisodeIndexModel(Base):
    """One conversation audience's episode index: recent list, impressions, month counts.

    A private chat's audience is the counterpart's person root, a group's is its space.
    Fact IDs only, never memory text; a derived view (layered memory P2.1 task book §4):
    rendering re-applies every filter, the nightly Dream step and the owner CLI write it.
    ``memorable_json`` holds ``[{"fact_id", "since", "source"}]``.
    """

    __tablename__ = "memory_episode_indexes"
    __table_args__ = (
        CheckConstraint(
            "(owner_kind = 'private' AND owner_person_id IS NOT NULL AND owner_space_id IS NULL)"
            " OR (owner_kind = 'space' AND owner_space_id IS NOT NULL"
            " AND owner_person_id IS NULL)",
            name="ck_memory_episode_indexes_owner",
        ),
        Index(
            "uq_memory_episode_indexes_private",
            "owner_person_id",
            unique=True,
            sqlite_where=text("owner_kind = 'private'"),
        ),
        Index(
            "uq_memory_episode_indexes_space",
            "owner_space_id",
            unique=True,
            sqlite_where=text("owner_kind = 'space'"),
        ),
        Index(
            "ix_memory_episode_indexes_prompt_before_json",
            "id",
            sqlite_where=text("prompt_before_json IS NOT NULL"),
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    owner_kind: Mapped[str] = mapped_column(String(16), nullable=False)
    owner_person_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("persons.id", ondelete="CASCADE")
    )
    owner_space_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("spaces.id", ondelete="CASCADE")
    )
    recent_fact_ids_json: Mapped[str] = mapped_column(Text, nullable=False, server_default="[]")
    memorable_json: Mapped[str] = mapped_column(Text, nullable=False, server_default="[]")
    month_counts_json: Mapped[str] = mapped_column(Text, nullable=False, server_default="{}")
    through_fact_id: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    locked: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="0")
    revision: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    as_of: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    prompt_before_json: Mapped[str | None] = mapped_column(Text)


class MemoryProfileModel(Base):
    """One person root's public or private profile: the current version pointer.

    Entries live only in ``memory_profile_versions``; the layered memory P4 task book
    (§4) is the contract. A derived view: dropping it loses no fact.
    """

    __tablename__ = "memory_profiles"
    __table_args__ = (
        UniqueConstraint("person_id", "audience", name="uq_memory_profiles_person_audience"),
        CheckConstraint("audience IN ('public', 'private')", name="ck_memory_profiles_audience"),
        CheckConstraint("current_version >= 0", name="ck_memory_profiles_version"),
        Index(
            "ix_memory_profiles_prompt_before_version",
            "id",
            sqlite_where=text("prompt_before_version IS NOT NULL"),
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    person_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("persons.id", ondelete="CASCADE"), nullable=False
    )
    audience: Mapped[str] = mapped_column(String(16), nullable=False)
    current_version: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    considered_signature: Mapped[str | None] = mapped_column(String(64))
    attempted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    locked: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="0")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    prompt_before_version: Mapped[int | None] = mapped_column(Integer)


class MemoryProfileVersionModel(Base):
    """A full snapshot of one profile version; appended, never rewritten."""

    __tablename__ = "memory_profile_versions"
    __table_args__ = (
        UniqueConstraint("profile_id", "version", name="uq_memory_profile_versions_version"),
        CheckConstraint("version >= 1", name="ck_memory_profile_versions_version"),
        CheckConstraint(
            "source IN ('dream', 'owner', 'program')", name="ck_memory_profile_versions_source"
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    profile_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("memory_profiles.id", ondelete="CASCADE"), nullable=False
    )
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    entries_json: Mapped[str] = mapped_column(Text, nullable=False)
    source: Mapped[str] = mapped_column(String(16), nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    dream_run_public_id: Mapped[str | None] = mapped_column(String(36))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    # Up to four topics with their fact IDs; NULL on versions written before 0166.
    topics_json: Mapped[str | None] = mapped_column(Text)


class MemoryPromptMembersModel(Base):
    """A group's published person IDs while its displayed member list has pending edits."""

    __tablename__ = "memory_prompt_members"

    space_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("spaces.id", ondelete="CASCADE"), primary_key=True
    )
    person_ids_json: Mapped[str] = mapped_column(Text, nullable=False)


class MemorySpaceMemberModel(Base):
    """One displayed member of a group: position 1-5 of its list, by person root."""

    __tablename__ = "memory_space_members"
    __table_args__ = (
        UniqueConstraint("space_id", "person_id", name="uq_memory_space_members_person"),
        CheckConstraint("position BETWEEN 1 AND 5", name="ck_memory_space_members_position"),
        CheckConstraint("source IN ('dream', 'owner')", name="ck_memory_space_members_source"),
        Index("ix_memory_space_members_person", "person_id"),
    )

    space_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("spaces.id", ondelete="CASCADE"), primary_key=True
    )
    position: Mapped[int] = mapped_column(Integer, primary_key=True)
    person_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("persons.id", ondelete="CASCADE"), nullable=False
    )
    source: Mapped[str] = mapped_column(String(16), nullable=False)
    dream_run_public_id: Mapped[str | None] = mapped_column(String(36))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class MemoryEvidenceModel(Base):
    """One immutable chat event or trusted tool receipt supporting a fact."""

    __tablename__ = "memory_evidence"
    __table_args__ = (
        UniqueConstraint("fact_id", "event_id", name="uq_memory_evidence_fact_event"),
        UniqueConstraint("fact_id", "tool_receipt_id", name="uq_memory_evidence_fact_tool_receipt"),
        CheckConstraint(
            "(event_id IS NOT NULL AND tool_receipt_id IS NULL) OR "
            "(event_id IS NULL AND tool_receipt_id IS NOT NULL)",
            name="ck_memory_evidence_source",
        ),
        CheckConstraint(
            "relation IN ('self_statement', 'group_statement', 'third_party_statement', "
            "'explicit_command', 'confirmation', 'correction', 'retraction', 'rebuild', "
            "'agent_reflection')",
            name="ck_memory_evidence_relation",
        ),
        CheckConstraint("confidence BETWEEN 0 AND 1", name="ck_memory_evidence_confidence"),
        CheckConstraint(
            "authority IN ('explicit', 'self_report', 'group_report', 'third_party', "
            "'agent_reflection')",
            name="ck_memory_evidence_authority",
        ),
        Index("ix_memory_evidence_fact", "fact_id"),
        Index("ix_memory_evidence_event", "event_id"),
        Index(
            "ix_memory_evidence_tool_receipt",
            "tool_receipt_id",
            sqlite_where=text("tool_receipt_id IS NOT NULL"),
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    fact_id: Mapped[int] = mapped_column(
        ForeignKey("memory_facts.id", ondelete="CASCADE"), nullable=False
    )
    event_id: Mapped[int | None] = mapped_column(
        ForeignKey("chat_events.id", ondelete="CASCADE"), nullable=True
    )
    tool_receipt_id: Mapped[int | None] = mapped_column(
        ForeignKey("memory_tool_receipts.id", ondelete="CASCADE"), nullable=True
    )
    source_speaker_user_id: Mapped[str] = mapped_column(String(64), nullable=False)
    relation: Mapped[str] = mapped_column(String(24), nullable=False)
    confidence: Mapped[float] = mapped_column(
        Float, nullable=False, default=1.0, server_default="1.0"
    )
    authority: Mapped[str] = mapped_column(
        String(16), nullable=False, default="self_report", server_default="self_report"
    )
    excerpt: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class MemoryFactRelationModel(Base):
    """A directed, immutable semantic relationship between same-target facts."""

    __tablename__ = "memory_fact_relations"
    __table_args__ = (
        UniqueConstraint(
            "source_fact_id",
            "target_fact_id",
            "relation_type",
            name="uq_memory_fact_relations_pair_type",
        ),
        CheckConstraint(
            "source_fact_id != target_fact_id",
            name="ck_memory_fact_relations_distinct",
        ),
        CheckConstraint(
            "relation_type IN ('supports', 'contradicts', 'refines', 'equivalent')",
            name="ck_memory_fact_relations_type",
        ),
        CheckConstraint(
            "confidence BETWEEN 0 AND 1",
            name="ck_memory_fact_relations_confidence",
        ),
        Index("ix_memory_fact_relations_source", "source_fact_id"),
        Index("ix_memory_fact_relations_target", "target_fact_id"),
        Index("ix_memory_fact_relations_source_event", "source_event_id"),
        {"sqlite_autoincrement": True},
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    source_fact_id: Mapped[int] = mapped_column(
        ForeignKey("memory_facts.id", ondelete="CASCADE"), nullable=False
    )
    target_fact_id: Mapped[int] = mapped_column(
        ForeignKey("memory_facts.id", ondelete="CASCADE"), nullable=False
    )
    relation_type: Mapped[str] = mapped_column(String(16), nullable=False)
    confidence: Mapped[float] = mapped_column(Float, nullable=False)
    source_event_id: Mapped[int | None] = mapped_column(
        ForeignKey("chat_events.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class MemoryFactStateEventModel(Base):
    """Content-free audit record for one fact state transition."""

    __tablename__ = "memory_fact_state_events"
    __table_args__ = (
        CheckConstraint(
            "action IN ('created', 'confirmed', 'superseded', 'contested', "
            "'conflict_cleared', 'invalidated', 'restored', 'merged', 'expired', "
            "'stale_invalidated')",
            name="ck_memory_fact_state_events_action",
        ),
        Index("ix_memory_fact_state_events_fact_created", "fact_id", "created_at"),
        Index("ix_memory_fact_state_events_source_event", "source_event_id"),
        {"sqlite_autoincrement": True},
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    fact_id: Mapped[int] = mapped_column(
        ForeignKey("memory_facts.id", ondelete="CASCADE"), nullable=False
    )
    action: Mapped[str] = mapped_column(String(24), nullable=False)
    from_status: Mapped[str | None] = mapped_column(String(16), nullable=True)
    to_status: Mapped[str | None] = mapped_column(String(16), nullable=True)
    from_conflict_state: Mapped[str | None] = mapped_column(String(16), nullable=True)
    to_conflict_state: Mapped[str | None] = mapped_column(String(16), nullable=True)
    reason_code: Mapped[str] = mapped_column(String(64), nullable=False)
    source_event_id: Mapped[int | None] = mapped_column(
        ForeignKey("chat_events.id", ondelete="SET NULL"), nullable=True
    )
    actor_user_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class MemoryMutationReceiptModel(Base):
    """One atomic result and provenance record for a Memory V2 mutation."""

    __tablename__ = "memory_mutation_receipts"
    __table_args__ = (
        UniqueConstraint("mutation_id", name="uq_memory_mutation_receipts_mutation_id"),
        UniqueConstraint("idempotency_key", name="uq_memory_mutation_receipts_idempotency"),
        CheckConstraint(
            "decision_actor_type IN "
            "('agent','worker','command','admin','plugin','reflection','system')",
            name="ck_memory_mutation_decision_actor_type",
        ),
        CheckConstraint(
            "requested_operation IN "
            "('create','correct','invalidate','restore','contest','merge','reassign',"
            "'update_metadata')",
            name="ck_memory_mutation_requested_operation",
        ),
        CheckConstraint(
            "applied_operation IN "
            "('create','correct','invalidate','restore','contest','merge','reassign',"
            "'update_metadata','merge_evidence','noop')",
            name="ck_memory_mutation_applied_operation",
        ),
        CheckConstraint(
            "outcome IN "
            "('processing','committed','committed_as_contested','deduplicated',"
            "'no_change','rejected')",
            name="ck_memory_mutation_outcome",
        ),
        Index(
            "ix_memory_mutation_receipts_event_created",
            "trigger_event_id",
            "created_at",
        ),
        Index(
            "ix_memory_mutation_receipts_target_created",
            "target_fingerprint",
            "created_at",
        ),
        Index("ix_memory_mutation_receipts_old_fact", "old_fact_id"),
        Index("ix_memory_mutation_receipts_new_fact", "new_fact_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    mutation_id: Mapped[str] = mapped_column(String(36), nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(64), nullable=False)
    claim_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    target_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    trigger_source_type: Mapped[str] = mapped_column(
        String(24), nullable=False, default="chat_event", server_default="chat_event"
    )
    trigger_event_id: Mapped[int | None] = mapped_column(
        ForeignKey("chat_events.id", ondelete="CASCADE"), nullable=True
    )
    dream_operation_id: Mapped[int | None] = mapped_column(
        ForeignKey("memory_dream_operations.id", ondelete="CASCADE"), nullable=True
    )
    initiative_run_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("autonomy_initiative_runs.id", ondelete="RESTRICT")
    )
    conversation_key: Mapped[str] = mapped_column(String(255), nullable=False)
    current_group_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    turn_origin: Mapped[str] = mapped_column(String(32), nullable=False)
    delegation_mode: Mapped[str] = mapped_column(String(32), nullable=False)
    trigger_actor_user_id: Mapped[str] = mapped_column(String(64), nullable=False)
    decision_actor_type: Mapped[str] = mapped_column(String(16), nullable=False)
    decision_actor_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    executed_by_bot_user_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    requested_operation: Mapped[str] = mapped_column(String(24), nullable=False)
    applied_operation: Mapped[str] = mapped_column(String(24), nullable=False)
    old_fact_id: Mapped[int | None] = mapped_column(
        ForeignKey("memory_facts.id", ondelete="SET NULL"), nullable=True
    )
    new_fact_id: Mapped[int | None] = mapped_column(
        ForeignKey("memory_facts.id", ondelete="SET NULL"), nullable=True
    )
    outcome: Mapped[str] = mapped_column(String(32), nullable=False)
    reason_code: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class MemoryClaimCandidateModel(Base):
    """A short-lived claim that is deliberately excluded from normal retrieval."""

    __tablename__ = "memory_claim_candidates"
    __table_args__ = (
        UniqueConstraint("fingerprint", name="uq_memory_claim_candidates_fingerprint"),
        CheckConstraint(
            "candidate_type IN ('memory','self')",
            name="ck_memory_claim_candidates_type",
        ),
        CheckConstraint(
            "status IN ('pending','accepted','rejected','expired')",
            name="ck_memory_claim_candidates_status",
        ),
        CheckConstraint("evidence_count >= 1", name="ck_memory_claim_candidates_evidence"),
        Index("ix_memory_claim_candidates_status_expiry", "status", "expires_at"),
        Index("ix_memory_claim_candidates_target", "target_fingerprint", "status"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    candidate_type: Mapped[str] = mapped_column(String(16), nullable=False)
    target_scope: Mapped[str] = mapped_column(String(16), nullable=False)
    subject_user_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    group_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    target_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    normalized_memory_key: Mapped[str] = mapped_column(String(128), nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    subject_basis: Mapped[str] = mapped_column(String(32), nullable=False)
    retention: Mapped[str] = mapped_column(String(32), nullable=False)
    source_style: Mapped[str] = mapped_column(String(32), nullable=False)
    confidence: Mapped[float] = mapped_column(Float, nullable=False)
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="pending", server_default="pending"
    )
    evidence_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default="1"
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class MemoryClaimCandidateEvidenceModel(Base):
    __tablename__ = "memory_claim_candidate_evidence"
    __table_args__ = (
        UniqueConstraint(
            "candidate_id",
            "event_id",
            name="uq_memory_claim_candidate_evidence",
        ),
        Index("ix_memory_claim_candidate_evidence_event", "event_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    candidate_id: Mapped[int] = mapped_column(
        ForeignKey("memory_claim_candidates.id", ondelete="CASCADE"), nullable=False
    )
    event_id: Mapped[int] = mapped_column(
        ForeignKey("chat_events.id", ondelete="CASCADE"), nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class MemoryToolReceiptModel(Base):
    """A bounded, redacted result that SELF reflection may cite as evidence."""

    __tablename__ = "memory_tool_receipts"
    __table_args__ = (
        CheckConstraint(
            # A SELF wake in a private Conversation is owned by its Person (0168, #541).
            "initiative_run_id IS NULL OR (tool_call_id IS NOT NULL AND execution_id IS NOT NULL "
            "AND source_call_key IS NOT NULL)",
            name="ck_memory_tool_receipts_initiative_call",
        ),
        Index("uq_memory_tool_receipts_source_call", "source_call_key", unique=True),
        Index("ix_memory_tool_receipts_initiative", "initiative_run_id", "id"),
        CheckConstraint("result_characters >= 0", name="ck_memory_tool_receipts_size"),
        CheckConstraint(
            "(canonical_person_id IS NOT NULL AND canonical_space_id IS NULL) OR "
            "(canonical_person_id IS NULL AND canonical_space_id IS NOT NULL)",
            name="ck_memory_tool_receipts_owner",
        ),
        Index(
            "ix_memory_tool_receipts_conversation_created",
            "conversation_key_hash",
            "created_at",
        ),
        Index("ix_memory_tool_receipts_expires", "expires_at"),
        Index("ix_memory_tool_receipts_canonical_person_id", "canonical_person_id"),
        Index("ix_memory_tool_receipts_canonical_space_id", "canonical_space_id"),
        Index("ix_memory_tool_receipts_trigger_event", "trigger_event_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    conversation_key_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    trigger_event_id: Mapped[int | None] = mapped_column(
        ForeignKey("chat_events.id", ondelete="CASCADE"), nullable=True
    )
    initiative_run_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("autonomy_initiative_runs.id", ondelete="RESTRICT")
    )
    tool_call_id: Mapped[str | None] = mapped_column(String(255))
    execution_id: Mapped[str | None] = mapped_column(String(255))
    source_call_key: Mapped[str | None] = mapped_column(String(64))
    source_event_ids_json: Mapped[str] = mapped_column(
        Text, nullable=False, default="[]", server_default="[]"
    )
    bot_user_id: Mapped[str] = mapped_column(String(64), nullable=False)
    canonical_person_id: Mapped[str | None] = mapped_column(
        String(36),
        ForeignKey("persons.id", onupdate="RESTRICT", ondelete="RESTRICT"),
        nullable=True,
    )
    canonical_space_id: Mapped[str | None] = mapped_column(
        String(36),
        ForeignKey("spaces.id", onupdate="RESTRICT", ondelete="RESTRICT"),
        nullable=True,
    )
    provider_id: Mapped[str] = mapped_column(String(128), nullable=False)
    tool_name: Mapped[str] = mapped_column(String(255), nullable=False)
    success: Mapped[bool] = mapped_column(Boolean, nullable=False)
    result_excerpt: Mapped[str] = mapped_column(Text, nullable=False)
    result_characters: Mapped[int] = mapped_column(Integer, nullable=False)
    error_category: Mapped[str | None] = mapped_column(String(128), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class MemorySelfReflectionStateModel(Base):
    """Persistent per-conversation cursor; no chat body is duplicated here."""

    __tablename__ = "memory_self_reflection_states"
    __table_args__ = (
        CheckConstraint(
            "(canonical_person_id IS NOT NULL AND canonical_space_id IS NULL) OR "
            "(canonical_person_id IS NULL AND canonical_space_id IS NOT NULL)",
            name="ck_memory_self_reflection_states_owner",
        ),
        CheckConstraint(
            "pending_events >= 0 AND pending_characters >= 0",
            name="ck_self_reflection_state_pending",
        ),
        Index("ix_memory_self_reflection_state_pending", "pending_since", "last_event_id"),
        Index(
            "ix_memory_self_reflection_states_canonical_person_id",
            "canonical_person_id",
        ),
        Index("ix_memory_self_reflection_states_canonical_space_id", "canonical_space_id"),
        Index(
            "uq_memory_self_reflection_states_canonical_person",
            "canonical_person_id",
            unique=True,
            sqlite_where=text("canonical_person_id IS NOT NULL AND canonical_space_id IS NULL"),
        ),
        Index(
            "uq_memory_self_reflection_states_canonical_space",
            "canonical_space_id",
            unique=True,
            sqlite_where=text("canonical_space_id IS NOT NULL AND canonical_person_id IS NULL"),
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    conversation_key_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    bot_user_id: Mapped[str] = mapped_column(String(64), nullable=False)
    canonical_person_id: Mapped[str | None] = mapped_column(
        String(36),
        ForeignKey("persons.id", onupdate="RESTRICT", ondelete="RESTRICT"),
        nullable=True,
    )
    canonical_space_id: Mapped[str | None] = mapped_column(
        String(36),
        ForeignKey("spaces.id", onupdate="RESTRICT", ondelete="RESTRICT"),
        nullable=True,
    )
    last_event_id: Mapped[int] = mapped_column(Integer, nullable=False)
    latest_event_id: Mapped[int] = mapped_column(Integer, nullable=False)
    pending_events: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    pending_characters: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    pending_since: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class MemorySelfReflectionRuntimeModel(Base):
    """Singleton scan cursor initialized at deployment to avoid historical reflection."""

    __tablename__ = "memory_self_reflection_runtime"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    ingress_events_total: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    last_scanned_event_id: Mapped[int] = mapped_column(Integer, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class MemorySelfReflectionRunModel(Base):
    """Content-free scheduled invocation record used for limits and idempotency."""

    __tablename__ = "memory_self_reflection_runs"
    __table_args__ = (
        CheckConstraint(
            "(canonical_person_id IS NOT NULL AND canonical_space_id IS NULL) OR "
            "(canonical_person_id IS NULL AND canonical_space_id IS NOT NULL)",
            name="ck_memory_self_reflection_runs_owner",
        ),
        CheckConstraint(
            "status IN ('processing','completed','failed')",
            name="ck_self_reflection_run_status",
        ),
        Index("ix_memory_self_reflection_runs_slot", "scheduled_slot", "status"),
        Index("ix_memory_self_reflection_runs_retry_next", "retry_state", "next_attempt_at"),
        Index("ix_memory_self_reflection_runs_canonical_person_id", "canonical_person_id"),
        Index("ix_memory_self_reflection_runs_canonical_space_id", "canonical_space_id"),
        Index(
            "uq_memory_self_reflection_runs_canonical_person_slot",
            "canonical_person_id",
            "scheduled_slot",
            unique=True,
            sqlite_where=text("canonical_person_id IS NOT NULL AND canonical_space_id IS NULL"),
        ),
        Index(
            "uq_memory_self_reflection_runs_canonical_space_slot",
            "canonical_space_id",
            "scheduled_slot",
            unique=True,
            sqlite_where=text("canonical_space_id IS NOT NULL AND canonical_person_id IS NULL"),
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    conversation_key_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    bot_user_id: Mapped[str] = mapped_column(String(64), nullable=False)
    canonical_person_id: Mapped[str | None] = mapped_column(
        String(36),
        ForeignKey("persons.id", onupdate="RESTRICT", ondelete="RESTRICT"),
        nullable=True,
    )
    canonical_space_id: Mapped[str | None] = mapped_column(
        String(36),
        ForeignKey("spaces.id", onupdate="RESTRICT", ondelete="RESTRICT"),
        nullable=True,
    )
    scheduled_slot: Mapped[str] = mapped_column(String(32), nullable=False)
    trigger_reason: Mapped[str] = mapped_column(String(32), nullable=False)
    first_event_id: Mapped[int] = mapped_column(Integer, nullable=False)
    last_event_id: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    proposal_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    committed_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    error_category: Mapped[str | None] = mapped_column(String(64), nullable=True)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    cycle_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    attempt_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    retry_state: Mapped[str | None] = mapped_column(String(24), nullable=True)
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    first_failed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    input_fingerprint: Mapped[str | None] = mapped_column(String(64), nullable=True)
    processed_events: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    processed_characters: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    checkpoint_json: Mapped[str | None] = mapped_column(Text, nullable=True)


class MemorySelfReflectionCycleModel(Base):
    __tablename__ = "memory_self_reflection_cycles"
    __table_args__ = (
        Index("ix_memory_self_reflection_cycles_status_created", "status", "created_at"),
        Index(
            "ix_memory_self_reflection_cycles_delivery",
            "trigger",
            "delivery_state",
            "status",
            "created_at",
        ),
    )
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    source_key: Mapped[str] = mapped_column(String(128), nullable=False, unique=True)
    trigger: Mapped[str] = mapped_column(String(16), nullable=False)
    source_event_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    conversation_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    status: Mapped[str] = mapped_column(String(24), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    report_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    delivery_state: Mapped[str] = mapped_column(String(24), nullable=False, default="pending")
    delivery_receipt_json: Mapped[str | None] = mapped_column(Text, nullable=True)


class MemorySelfReflectionRequestModel(Base):
    __tablename__ = "memory_self_reflection_requests"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    attempt_kind: Mapped[str] = mapped_column(
        String(24), nullable=False, default="initial", server_default="initial"
    )
    run_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    local_date: Mapped[str] = mapped_column(String(10), nullable=False, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="reserved")
    output_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)


class MemorySelfReflectionResultModel(Base):
    """Atomic mapping from a reflection run to each durable result."""

    __tablename__ = "memory_self_reflection_results"
    __table_args__ = (
        UniqueConstraint(
            "run_id", "result_kind", "result_index", name="uq_self_reflection_result_position"
        ),
        CheckConstraint(
            "result_kind IN ('episode','proposal')",
            name="ck_self_reflection_result_kind",
        ),
        Index("ix_self_reflection_results_fact", "fact_id", "run_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    run_id: Mapped[int] = mapped_column(
        ForeignKey("memory_self_reflection_runs.id", ondelete="CASCADE"), nullable=False
    )
    fact_id: Mapped[int] = mapped_column(
        ForeignKey("memory_facts.id", ondelete="CASCADE"), nullable=False
    )
    result_kind: Mapped[str] = mapped_column(String(16), nullable=False)
    result_index: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class MemoryRebuildRunModel(Base):
    """Administrator-created immutable historical rebuild snapshot."""

    __tablename__ = "memory_rebuild_runs"
    original_selection_json: Mapped[str | None] = mapped_column(Text)
    original_selection_hash: Mapped[str | None] = mapped_column(String(64))
    __table_args__ = (
        UniqueConstraint("public_id", name="uq_memory_rebuild_runs_public_id"),
        CheckConstraint("snapshot_max_event_id >= 0", name="ck_memory_rebuild_snapshot"),
        CheckConstraint(
            "extraction_requests >= 0 AND consolidation_requests >= 0 "
            "AND input_tokens >= 0 AND output_tokens >= 0 AND latency_milliseconds >= 0",
            name="ck_memory_rebuild_usage_nonnegative",
        ),
        CheckConstraint(
            "status IN ('planned','extracting','extraction_paused','review','committing',"
            "'commit_paused','completed','cancelled','failed')",
            name="ck_memory_rebuild_run_status",
        ),
        Index("ix_memory_rebuild_runs_status_created", "status", "created_at"),
        Index("ix_memory_rebuild_runs_created_by", "created_by_user_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    public_id: Mapped[str] = mapped_column(String(36), nullable=False)
    status: Mapped[str] = mapped_column(String(24), nullable=False)
    selection_json: Mapped[str] = mapped_column(Text, nullable=False)
    selection_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    snapshot_max_event_id: Mapped[int] = mapped_column(Integer, nullable=False)
    snapshot_created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    scan_checkpoint_occurred_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    scan_checkpoint_event_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    commit_checkpoint_event_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    commit_checkpoint_claim_index: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_by_user_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    extraction_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    plan_statistics_json: Mapped[str] = mapped_column(Text, nullable=False)
    extraction_requests: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    consolidation_requests: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    input_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    output_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    latency_milliseconds: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    error_category: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    review_ready_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    commit_started_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class MemoryRebuildItemModel(Base):
    """Per-event extraction state inside one rebuild run."""

    __tablename__ = "memory_rebuild_items"
    __table_args__ = (
        UniqueConstraint("run_id", "event_id", name="uq_memory_rebuild_items_run_event"),
        CheckConstraint("attempts >= 0", name="ck_memory_rebuild_items_attempts"),
        CheckConstraint("claim_count >= 0", name="ck_memory_rebuild_items_claim_count"),
        CheckConstraint(
            "status IN ('pending','extracting','staged','no_claims',"
            "'skipped','failed','committed')",
            name="ck_memory_rebuild_item_status",
        ),
        Index("ix_memory_rebuild_items_run_status_event", "run_id", "status", "event_id"),
        Index("ix_memory_rebuild_items_event", "event_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    run_id: Mapped[int] = mapped_column(
        ForeignKey("memory_rebuild_runs.id", ondelete="CASCADE"), nullable=False
    )
    event_id: Mapped[int] = mapped_column(
        ForeignKey("chat_events.id", ondelete="CASCADE"), nullable=False
    )
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    source_event_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    claim_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    error_category: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class MemoryRebuildProposalModel(Base):
    """Reviewed canonical claim staged before historical commit."""

    __tablename__ = "memory_rebuild_proposals"
    __table_args__ = (
        UniqueConstraint("item_id", "claim_index", name="uq_memory_rebuild_proposal_claim"),
        CheckConstraint("confidence BETWEEN 0 AND 1", name="ck_memory_rebuild_confidence"),
        CheckConstraint(
            "review_status IN ('pending','approved','rejected')",
            name="ck_memory_rebuild_review_status",
        ),
        CheckConstraint(
            "commit_status IN ('pending','committed','skipped','failed')",
            name="ck_memory_rebuild_commit_status",
        ),
        Index("ix_memory_rebuild_proposals_run_review", "run_id", "review_status"),
        Index("ix_memory_rebuild_proposals_run_commit", "run_id", "commit_status"),
        Index("ix_memory_rebuild_proposals_subject", "subject_user_id"),
        Index("ix_memory_rebuild_proposals_canonical_person", "canonical_subject_person_id"),
        Index("ix_memory_rebuild_proposals_group", "group_id"),
        Index("ix_memory_rebuild_proposals_event", "event_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    run_id: Mapped[int] = mapped_column(
        ForeignKey("memory_rebuild_runs.id", ondelete="CASCADE"), nullable=False
    )
    item_id: Mapped[int] = mapped_column(
        ForeignKey("memory_rebuild_items.id", ondelete="CASCADE"), nullable=False
    )
    event_id: Mapped[int] = mapped_column(
        ForeignKey("chat_events.id", ondelete="CASCADE"), nullable=False
    )
    claim_index: Mapped[int] = mapped_column(Integer, nullable=False)
    claim_json: Mapped[str] = mapped_column(Text, nullable=False)
    claim_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    scope_type: Mapped[str] = mapped_column(String(16), nullable=False)
    subject_user_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    group_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    canonical_subject_person_id: Mapped[str | None] = mapped_column(
        ForeignKey("persons.id", onupdate="RESTRICT", ondelete="RESTRICT"), nullable=True
    )
    canonical_subject_space_id: Mapped[str | None] = mapped_column(
        ForeignKey("spaces.id", onupdate="RESTRICT", ondelete="RESTRICT"), nullable=True
    )
    operation: Mapped[str] = mapped_column(String(16), nullable=False)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    authority: Mapped[str] = mapped_column(String(16), nullable=False)
    confidence: Mapped[float] = mapped_column(Float, nullable=False)
    review_status: Mapped[str] = mapped_column(String(16), nullable=False)
    commit_status: Mapped[str] = mapped_column(String(16), nullable=False)
    actual_fact_id: Mapped[int | None] = mapped_column(
        ForeignKey("memory_facts.id", ondelete="SET NULL"), nullable=True
    )
    actual_action: Mapped[str | None] = mapped_column(String(32), nullable=True)
    actual_reason_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    error_category: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    reviewed_by_user_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    committed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class MemoryJobModel(Base):
    """A restart-safe Memory V2 job for exactly one inbound event."""

    __tablename__ = "memory_jobs"
    __table_args__ = (
        UniqueConstraint("event_id", name="uq_memory_jobs_event"),
        CheckConstraint(
            "(canonical_person_id IS NOT NULL AND canonical_space_id IS NULL) OR "
            "(canonical_person_id IS NULL AND canonical_space_id IS NOT NULL)",
            name="ck_memory_jobs_owner",
        ),
        CheckConstraint(
            "status IN ('pending', 'processing', 'done', 'failed')",
            name="ck_memory_jobs_status",
        ),
        CheckConstraint(
            "processing_source IN ('live', 'rebuild')",
            name="ck_memory_jobs_processing_source",
        ),
        CheckConstraint(
            "outcome IS NULL OR outcome IN "
            "('claims_applied', 'candidates_staged', 'no_claims', 'all_rejected', "
            "'already_processed')",
            name="ck_memory_jobs_outcome",
        ),
        Index("ix_memory_jobs_status_next", "status", "next_attempt_at"),
        Index("ix_memory_jobs_conversation", "conversation_key", "id"),
        Index("ix_memory_jobs_canonical_person_id", "canonical_person_id"),
        Index("ix_memory_jobs_canonical_space_id", "canonical_space_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    event_id: Mapped[int] = mapped_column(
        ForeignKey("chat_events.id", ondelete="CASCADE"), nullable=False
    )
    conversation_key: Mapped[str] = mapped_column(String(255), nullable=False)
    canonical_person_id: Mapped[str | None] = mapped_column(
        String(36),
        ForeignKey("persons.id", onupdate="RESTRICT", ondelete="RESTRICT"),
        nullable=True,
    )
    canonical_space_id: Mapped[str | None] = mapped_column(
        String(36),
        ForeignKey("spaces.id", onupdate="RESTRICT", ondelete="RESTRICT"),
        nullable=True,
    )
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending")
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    next_attempt_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    error_category: Mapped[str | None] = mapped_column(String(64), nullable=True)
    processing_source: Mapped[str] = mapped_column(
        String(16), nullable=False, default="live", server_default="live"
    )
    rebuild_run_id: Mapped[int | None] = mapped_column(
        ForeignKey("memory_rebuild_runs.id", ondelete="SET NULL"), nullable=True
    )
    outcome: Mapped[str | None] = mapped_column(String(32), nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class MemoryEmbeddingProfileModel(Base):
    """Immutable, non-secret identity for one embedding representation."""

    __tablename__ = "memory_embedding_profiles"
    __table_args__ = (
        UniqueConstraint("fingerprint", name="uq_memory_embedding_profiles_fingerprint"),
        CheckConstraint("dimensions > 0", name="ck_memory_embedding_profiles_dimensions"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    provider_id: Mapped[str] = mapped_column(String(64), nullable=False)
    model_id: Mapped[str] = mapped_column(String(128), nullable=False)
    dimensions: Mapped[int] = mapped_column(Integer, nullable=False)
    output_type: Mapped[str] = mapped_column(String(16), nullable=False)
    document_template_version: Mapped[int] = mapped_column(Integer, nullable=False)
    endpoint_identity: Mapped[str] = mapped_column(String(512), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class MemoryEmbeddingModel(Base):
    """Foreign-key owner of a profile-scoped Vec1 vector with this original id."""

    __tablename__ = "memory_embeddings"
    __table_args__ = (
        UniqueConstraint("fact_id", "profile_id", name="uq_memory_embeddings_fact_profile"),
        CheckConstraint(
            "length(content_hash) = 64", name="ck_memory_embeddings_content_hash_length"
        ),
        Index("ix_memory_embeddings_profile_fact", "profile_id", "fact_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    fact_id: Mapped[int] = mapped_column(
        ForeignKey("memory_facts.id", ondelete="CASCADE"), nullable=False
    )
    profile_id: Mapped[int] = mapped_column(
        ForeignKey("memory_embedding_profiles.id", ondelete="CASCADE"), nullable=False
    )
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class MemoryEmbeddingJobModel(Base):
    """Persistent document-indexing work without fact text or provider payloads."""

    __tablename__ = "memory_embedding_jobs"
    __table_args__ = (
        UniqueConstraint("fact_id", "profile_id", name="uq_memory_embedding_jobs_fact_profile"),
        CheckConstraint(
            "status IN ('pending', 'processing', 'done', 'failed')",
            name="ck_memory_embedding_jobs_status",
        ),
        CheckConstraint("attempts >= 0", name="ck_memory_embedding_jobs_attempts"),
        CheckConstraint(
            "length(content_hash) = 64", name="ck_memory_embedding_jobs_content_hash_length"
        ),
        Index("ix_memory_embedding_jobs_status_next", "status", "next_attempt_at"),
        Index("ix_memory_embedding_jobs_profile_status", "profile_id", "status"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    fact_id: Mapped[int] = mapped_column(
        ForeignKey("memory_facts.id", ondelete="CASCADE"), nullable=False
    )
    profile_id: Mapped[int] = mapped_column(
        ForeignKey("memory_embedding_profiles.id", ondelete="CASCADE"), nullable=False
    )
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending")
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    next_attempt_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    error_category: Mapped[str | None] = mapped_column(String(64), nullable=True)


class RuntimeConfigOverrideModel(Base):
    """One validated runtime configuration override at an exact scope."""

    __tablename__ = "runtime_config_overrides"
    __table_args__ = (
        Index(
            "uq_runtime_config_overrides_global_key",
            "config_key",
            unique=True,
            sqlite_where=text("scope_type = 'global'"),
        ),
        Index(
            "uq_runtime_config_overrides_person_key",
            "config_key",
            "canonical_person_id",
            unique=True,
            sqlite_where=text("scope_type = 'user'"),
        ),
        Index(
            "uq_runtime_config_overrides_space_key",
            "config_key",
            "canonical_space_id",
            unique=True,
            sqlite_where=text("scope_type = 'group'"),
        ),
        CheckConstraint(
            "scope_type IN ('global', 'group', 'user')",
            name="ck_runtime_config_overrides_scope_type",
        ),
        CheckConstraint(
            "(scope_type = 'global' AND canonical_person_id IS NULL "
            "AND canonical_space_id IS NULL) OR "
            "(scope_type = 'user' AND canonical_person_id IS NOT NULL "
            "AND canonical_space_id IS NULL) OR "
            "(scope_type = 'group' AND canonical_person_id IS NULL "
            "AND canonical_space_id IS NOT NULL)",
            name="ck_runtime_config_overrides_scope_owner",
        ),
        CheckConstraint(
            "value_type IN ('string', 'integer', 'number', 'boolean', 'enum')",
            name="ck_runtime_config_overrides_value_type",
        ),
        CheckConstraint(
            "apply_mode IN ('hot', 'future_only', 'restart_required')",
            name="ck_runtime_config_overrides_apply_mode",
        ),
        CheckConstraint("version >= 1", name="ck_runtime_config_overrides_version"),
        Index(
            "ix_runtime_config_overrides_scope_key",
            "scope_type",
            "config_key",
        ),
        Index("ix_runtime_config_overrides_canonical_person_id", "canonical_person_id"),
        Index("ix_runtime_config_overrides_canonical_space_id", "canonical_space_id"),
        {"sqlite_autoincrement": True},
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    config_key: Mapped[str] = mapped_column(String(128), nullable=False)
    scope_type: Mapped[str] = mapped_column(String(16), nullable=False)
    value_json: Mapped[str] = mapped_column(Text, nullable=False)
    value_type: Mapped[str] = mapped_column(String(16), nullable=False)
    apply_mode: Mapped[str] = mapped_column(String(32), nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_by: Mapped[str] = mapped_column(String(64), nullable=False)
    canonical_person_id: Mapped[str | None] = mapped_column(
        String(36),
        ForeignKey("persons.id", onupdate="RESTRICT", ondelete="RESTRICT"),
        nullable=True,
    )
    canonical_space_id: Mapped[str | None] = mapped_column(
        String(36),
        ForeignKey("spaces.id", onupdate="RESTRICT", ondelete="RESTRICT"),
        nullable=True,
    )


class AdminOperationEventModel(Base):
    """A redacted, append-only audit event for administrator capabilities."""

    __tablename__ = "admin_operation_events"
    __table_args__ = (
        CheckConstraint(
            "duration_seconds >= 0",
            name="ck_admin_operation_events_duration",
        ),
        Index(
            "ix_admin_operation_events_actor_created",
            "actor_user_id",
            "created_at",
        ),
        Index(
            "ix_admin_operation_events_target_created",
            "target_type",
            "target_id",
            "created_at",
        ),
        Index(
            "ix_admin_operation_events_capability_created",
            "capability",
            "created_at",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    actor_user_id: Mapped[str] = mapped_column(String(64), nullable=False)
    actor_principal_kind: Mapped[str | None] = mapped_column(String(8), nullable=True)
    actor_principal_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    control_request_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    trigger_message_id: Mapped[str] = mapped_column(String(128), nullable=False, default="")
    conversation_key: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    capability: Mapped[str] = mapped_column(String(64), nullable=False)
    operation: Mapped[str] = mapped_column(String(128), nullable=False)
    target_type: Mapped[str] = mapped_column(String(64), nullable=False)
    target_id: Mapped[str] = mapped_column(String(128), nullable=False, default="")
    before_json: Mapped[str] = mapped_column(Text, nullable=False, default="null")
    after_json: Mapped[str] = mapped_column(Text, nullable=False, default="null")
    success: Mapped[bool] = mapped_column(Boolean, nullable=False)
    error_category: Mapped[str | None] = mapped_column(String(64), nullable=True)
    duration_seconds: Mapped[float] = mapped_column(Float, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class WebSearchRunModel(Base):
    """One successful Agent web tool call in an isolated conversation."""

    __tablename__ = "web_search_runs"
    __table_args__ = (
        Index("ix_web_search_runs_created_at", "created_at"),
        Index(
            "ix_web_search_runs_conversation_created",
            "conversation_key",
            "created_at",
        ),
        Index(
            "ix_web_search_runs_conversation_trigger",
            "conversation_key",
            "trigger_message_id",
        ),
        Index("ix_web_search_runs_canonical_conversation_id", "canonical_conversation_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    conversation_key: Mapped[str] = mapped_column(String(255), nullable=False)
    trigger_message_id: Mapped[str] = mapped_column(String(128), nullable=False)
    trigger_event_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    execution_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    query: Mapped[str] = mapped_column(Text, nullable=False)
    provider: Mapped[str] = mapped_column(String(32), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    partial_failure: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    canonical_conversation_id: Mapped[str | None] = mapped_column(
        String(36),
        ForeignKey("canonical_conversations.id", onupdate="RESTRICT", ondelete="RESTRICT"),
        nullable=True,
    )

    sources: Mapped[list[WebSearchSourceModel]] = relationship(
        back_populates="run",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )


class WebSearchSourceModel(Base):
    """Display-safe metadata for one real source used by a web tool."""

    __tablename__ = "web_search_sources"
    __table_args__ = (
        UniqueConstraint("run_id", "url", name="uq_web_search_sources_run_url"),
        Index("ix_web_search_sources_run_ordinal", "run_id", "ordinal"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    run_id: Mapped[int] = mapped_column(
        ForeignKey("web_search_runs.id", ondelete="CASCADE"), nullable=False
    )
    ordinal: Mapped[int] = mapped_column(Integer, nullable=False)
    title: Mapped[str] = mapped_column(String(512), nullable=False)
    url: Mapped[str] = mapped_column(Text, nullable=False)
    domain: Mapped[str] = mapped_column(String(255), nullable=False)
    snippet: Mapped[str] = mapped_column(Text, nullable=False, default="")
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    provider_score: Mapped[float | None] = mapped_column(Float, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    run: Mapped[WebSearchRunModel] = relationship(back_populates="sources")


class AutomationModel(Base):
    """A validated, persistent declaration of one scheduled automation."""

    __tablename__ = "automations"
    __table_args__ = (
        CheckConstraint(
            "status IN ('active', 'paused', 'completed', 'cancelled', 'failed', 'blocked')",
            name="ck_automations_status",
        ),
        CheckConstraint("run_count >= 0", name="ck_automations_run_count"),
        CheckConstraint(
            "((creator_kind = 'person' AND (canonical_creator_person_id IS NOT NULL OR "
            "status IN ('completed', 'cancelled', 'failed', 'blocked'))) OR "
            "(creator_kind = 'self' AND canonical_creator_person_id IS NULL "
            "AND creator_user_id = '' AND created_from_message_id = ''))",
            name="ck_automations_canonical_owner",
        ),
        Index("ix_automations_status_next", "status", "next_run_at"),
        Index("ix_automations_creator_updated", "creator_user_id", "updated_at"),
        Index("ix_automations_claim", "claimed_until", "claimed_by"),
        Index("ix_automations_canonical_creator_person_id", "canonical_creator_person_id"),
        Index("ix_automations_canonical_conversation_id", "canonical_conversation_id"),
        Index("ix_automations_canonical_presence_id", "canonical_presence_id"),
        Index(
            "uq_automation_creation_call",
            "canonical_creator_person_id",
            "creation_source_key",
            unique=True,
            sqlite_where=text("creation_source_key LIKE 'call:%'"),
        ),
        Index(
            "uq_automation_self_creation_call",
            "creation_source_key",
            unique=True,
            sqlite_where=text("creator_kind = 'self' AND creation_source_key IS NOT NULL"),
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    creator_kind: Mapped[str] = mapped_column(
        String(8), nullable=False, default="person", server_default="person"
    )
    creator_user_id: Mapped[str] = mapped_column(String(64), nullable=False)
    bot_user_id: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="active")
    created_from_message_id: Mapped[str] = mapped_column(String(128), nullable=False)
    creation_source_key: Mapped[str | None] = mapped_column(String(255), nullable=True, index=True)
    next_run_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_run_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    run_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    max_runs: Mapped[int | None] = mapped_column(Integer, nullable=True)
    creation_max_runs: Mapped[int | None] = mapped_column(Integer, nullable=True)
    claimed_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    claimed_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    canonical_creator_person_id: Mapped[str | None] = mapped_column(
        String(36),
        ForeignKey("persons.id", onupdate="RESTRICT", ondelete="RESTRICT"),
        nullable=True,
    )
    canonical_conversation_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("canonical_conversations.id", ondelete="RESTRICT"), nullable=True
    )
    source_event_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    canonical_presence_id: Mapped[str | None] = mapped_column(
        String(36),
        ForeignKey("account_assignments.id", onupdate="RESTRICT", ondelete="RESTRICT"),
        nullable=True,
    )

    versions: Mapped[list[AutomationVersionModel]] = relationship(
        back_populates="automation",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )
    runs: Mapped[list[AutomationRunModel]] = relationship(
        back_populates="automation",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )


class AutomationVersionModel(Base):
    """An immutable script revision for an automation."""

    __tablename__ = "automation_versions"
    __table_args__ = (
        UniqueConstraint("automation_id", "version", name="uq_automation_versions_number"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    automation_id: Mapped[int] = mapped_column(
        ForeignKey("automations.id", ondelete="CASCADE"), nullable=False
    )
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    script_json: Mapped[str] = mapped_column(Text, nullable=False)
    script_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    authority_snapshot_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    canonical_target_person_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("persons.id", onupdate="RESTRICT", ondelete="RESTRICT")
    )
    canonical_target_space_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("spaces.id", onupdate="RESTRICT", ondelete="RESTRICT")
    )
    canonical_presence_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("account_assignments.id", onupdate="RESTRICT", ondelete="RESTRICT")
    )
    updated_by: Mapped[str] = mapped_column(
        String(64), nullable=False, default="", server_default=""
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    automation: Mapped[AutomationModel] = relationship(back_populates="versions")


class AutomationRunModel(Base):
    """One idempotent scheduled or manual execution attempt."""

    __tablename__ = "automation_runs"
    __table_args__ = (
        UniqueConstraint("automation_id", "scheduled_for", name="uq_automation_runs_scheduled_for"),
        UniqueConstraint("idempotency_key", name="uq_automation_runs_idempotency_key"),
        CheckConstraint(
            "status IN ('running', 'succeeded', 'failed', 'cancelled', 'missed', "
            "'uncertain', 'blocked')",
            name="ck_automation_runs_status",
        ),
        Index("ix_automation_runs_automation_created", "automation_id", "created_at"),
        Index(
            "ix_automation_runs_running",
            "automation_id",
            "scheduled_for",
            "id",
            sqlite_where=text("status = 'running'"),
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    automation_id: Mapped[int] = mapped_column(
        ForeignKey("automations.id", ondelete="CASCADE"), nullable=False
    )
    version_id: Mapped[int | None] = mapped_column(
        ForeignKey("automation_versions.id", ondelete="RESTRICT"), nullable=True
    )
    scheduled_for: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    actual_started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="running")
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False)
    steps_completed: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    llm_calls: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    tool_calls: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    messages_sent: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    error_category: Mapped[str | None] = mapped_column(String(64), nullable=True)
    result_summary_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    automation: Mapped[AutomationModel] = relationship(back_populates="runs")
    step_runs: Mapped[list[AutomationStepRunModel]] = relationship(
        back_populates="run",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )


class AutomationStepRunModel(Base):
    """A retained legacy step audit; new executions use their original durable cursor."""

    __tablename__ = "automation_step_runs"
    __table_args__ = (Index("ix_automation_step_runs_run_step", "run_id", "step_id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    run_id: Mapped[int] = mapped_column(
        ForeignKey("automation_runs.id", ondelete="CASCADE"), nullable=False
    )
    step_id: Mapped[str] = mapped_column(String(32), nullable=False)
    capability: Mapped[str] = mapped_column(String(128), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    input_summary_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    output_summary_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    error_category: Mapped[str | None] = mapped_column(String(64), nullable=True)

    run: Mapped[AutomationRunModel] = relationship(back_populates="step_runs")


class ToolArtifactModel(Base):
    """Handle metadata for an oversized tool result stored outside SQLite."""

    __tablename__ = "tool_artifacts"
    __table_args__ = (Index("ix_tool_artifacts_expires", "expires_at"),)

    handle_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    provider_id: Mapped[str] = mapped_column(String(128), nullable=False)
    tool_name: Mapped[str] = mapped_column(String(255), nullable=False)
    relative_path: Mapped[str] = mapped_column(String(512), nullable=False)
    media_type: Mapped[str] = mapped_column(String(128), nullable=False)
    byte_size: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    work_id: Mapped[str | None] = mapped_column(String(36), index=True)
    effect_key: Mapped[str | None] = mapped_column(String(256))
    access_json: Mapped[str | None] = mapped_column(Text)
    sha256: Mapped[str | None] = mapped_column(String(64))
    deleting: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="0"
    )
