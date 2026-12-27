"""Skills, their versions and the directory the prompt shows."""

from __future__ import annotations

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
)
from sqlalchemy.orm import Mapped, mapped_column

from yuki.persistence.models import Base


class SkillModel(Base):
    """One skill. ``version`` names its current text in ``skill_versions``.

    A skill that is not ``common`` belongs to the person who taught it; the owner's
    approval makes it common.
    """

    __tablename__ = "skills"
    __table_args__ = (
        CheckConstraint("status IN ('active','retired')", name="ck_skills_status"),
        CheckConstraint("common OR teacher_person_id IS NOT NULL", name="ck_skills_owner"),
        Index("ix_skills_teacher", "teacher_person_id"),
        {"sqlite_autoincrement": True},  # A deletion confirmation is bound to this ID.
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="active")
    common: Mapped[bool] = mapped_column(Boolean, nullable=False)
    pinned: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    teacher_person_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("persons.id", ondelete="SET NULL")
    )
    source_url: Mapped[str | None] = mapped_column(Text)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    use_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class SkillVersionModel(Base):
    __tablename__ = "skill_versions"
    __table_args__ = (
        UniqueConstraint("skill_id", "version", name="uq_skill_versions_number"),
        Index("ix_skill_versions_author", "author_person_id"),
        Index("ix_skill_versions_source", "source_event_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    skill_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("skills.id", ondelete="CASCADE"), nullable=False
    )
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    purpose: Mapped[str] = mapped_column(Text, nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    author_person_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("persons.id", ondelete="SET NULL")
    )
    source_event_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("chat_events.id", ondelete="SET NULL")
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class SkillInstallModel(Base):
    """Downloaded SKILL.md text awaiting a person's confirmation, outside the audit."""

    __tablename__ = "skill_installs"

    digest: Mapped[str] = mapped_column(String(64), primary_key=True)
    person_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("persons.id", ondelete="CASCADE"), index=True
    )
    source_url: Mapped[str] = mapped_column(Text)
    name: Mapped[str] = mapped_column(String(64))
    purpose: Mapped[str] = mapped_column(Text)
    body: Mapped[str] = mapped_column(Text)


class SkillDirectoryModel(Base):
    """What the prompt shows: ``[[name, purpose], …]``, written only when Dream finishes.

    One row without a person for every chat, one per teacher for their own private chat.
    """

    __tablename__ = "skill_directories"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    person_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("persons.id", ondelete="CASCADE"), unique=True
    )
    entries_json: Mapped[str] = mapped_column(Text, nullable=False)
    published_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
