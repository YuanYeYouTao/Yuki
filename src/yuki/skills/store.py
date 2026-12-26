"""Read and change skills. A change never touches the published directory."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import Select, and_, literal, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql import ColumnElement

from yuki.conversation.canonical_db_models import CanonicalConversationModel
from yuki.identity.person_identity import person_family_condition, person_root_id
from yuki.persistence.database import Database
from yuki.skills.db_models import SkillModel, SkillVersionModel

# One directory line is at most these two together, so no skill ever changes another line.
# The name limit is the one of the open SKILL.md format.
MAX_NAME = 64
MAX_PURPOSE = 60
_NAME = re.compile(rf"[\w-]{{1,{MAX_NAME}}}")


@dataclass(frozen=True, slots=True)
class Reader:
    """Who reads, and in which chat: a taught skill is at home in its teacher's own chat."""

    conversation_id: str | None
    superuser: bool = False


@dataclass(frozen=True, slots=True)
class Skill:
    row: SkillModel
    purpose: str
    body: str
    # The teacher as they are known today; None once they were forgotten.
    teacher: str | None


def skill_name(text: str) -> str | None:
    """The stored form of a name, the same for every way of writing its letters."""
    name = unicodedata.normalize("NFKC", text).casefold()
    return name if _NAME.fullmatch(name) else None


def one_line(text: str) -> str:
    return " ".join(text.split()).replace("「", "“").replace("」", "”")


def current(*, body: bool = True) -> Select[tuple[SkillModel, str, str, str]]:
    """Every skill with its current text and the teacher's present identity."""
    version = SkillVersionModel
    return select(
        SkillModel,
        version.purpose,
        version.body if body else literal(""),
        person_root_id(SkillModel.teacher_person_id),
    ).join(version, and_(version.skill_id == SkillModel.id, version.version == SkillModel.version))


def taught_by(person_id: Any) -> ColumnElement[bool]:
    return person_family_condition(SkillModel.teacher_person_id, person_id)


def readable(reader: Reader) -> ColumnElement[bool]:
    if reader.superuser:
        return SkillModel.id.is_not(None)
    home = (
        select(CanonicalConversationModel.person_id)
        .where(
            CanonicalConversationModel.id == reader.conversation_id,
            CanonicalConversationModel.kind == "private",
        )
        .scalar_subquery()
    )
    return or_(SkillModel.common, taught_by(home))


class SkillStore:
    def __init__(self, database: Database) -> None:
        self.database = database

    async def list(self, reader: Reader) -> tuple[Skill, ...]:
        async with self.database.read_session() as session:
            rows = await session.execute(
                current().where(readable(reader)).order_by(SkillModel.name)
            )
            return tuple(Skill(*row) for row in rows)

    async def find(self, name: str, reader: Reader) -> Skill | None:
        async with self.database.read_session() as session:
            row = (
                await session.execute(
                    current().where(SkillModel.name == skill_name(name), readable(reader))
                )
            ).one_or_none()
        return None if row is None else Skill(*row)

    async def versions(self, skill_id: int) -> tuple[SkillVersionModel, ...]:
        async with self.database.read_session() as session:
            return tuple(
                await session.scalars(
                    select(SkillVersionModel)
                    .where(SkillVersionModel.skill_id == skill_id)
                    .order_by(SkillVersionModel.version)
                )
            )

    async def used(self, skill_id: int) -> None:
        """Yuki read the current text; a retired skill is wanted again from now on."""
        async with self.database.immediate_session() as session:
            await session.execute(
                update(SkillModel)
                .where(SkillModel.id == skill_id)
                .values(
                    last_used_at=datetime.now(UTC),
                    use_count=SkillModel.use_count + 1,
                    status="active",
                )
            )


async def add_version(
    session: AsyncSession,
    row: SkillModel,
    purpose: str,
    body: str,
    *,
    author: str,
    source_event_id: int | None,
) -> None:
    """Append a text and make it the current one; earlier versions stay as they are."""
    now = datetime.now(UTC)
    row.version += 1
    row.updated_at = now
    session.add(
        SkillVersionModel(
            skill_id=row.id,
            version=row.version,
            purpose=purpose,
            body=body,
            author_person_id=author,
            source_event_id=source_event_id,
            created_at=now,
        )
    )
