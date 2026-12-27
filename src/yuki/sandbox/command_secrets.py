"""Per-person command credentials. Only the Manager receives the selected values."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import select

from yuki.identity.person_identity import (
    current_person_id,
    person_enabled_condition,
    person_family_ids,
)
from yuki.model_runtime.secrets import KEY_ALIAS, MAX_SECRET_FILE_BYTES, read_private_file
from yuki.persistence.database import Database
from yuki.persistence.models import ChatEventModel
from yuki.runtime.origin import TurnOrigin
from yuki.workspace.artifact_lock import ArtifactRootLock

type Entries = dict[str, dict[str, dict[str, str]]]


class SecretError(Exception):
    """A refusal safe to display. Never interpolate a supplied value."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class CommandSecrets:
    def __init__(self, database: Database, profile_path: Path) -> None:
        self.database = database
        self.path = profile_path.with_name("command.secrets.json")
        self.lock = ArtifactRootLock(self.path.parent, ".command.secrets.lock")

    def _access[T](self, use: Callable[[Entries], T]) -> T:
        # Same private file permissions, interprocess lock and atomic replacement as model
        # accounts. A separate file prevents model aliases from resolving a personal key.
        from yuki.admin.config_files import ConfigFileError, ConfigFileService

        try:
            descriptor = self.lock.acquire(exclusive=True)
        except OSError as exc:
            raise SecretError("secret_unavailable", "无法访问私有密钥文件。") from exc
        try:
            raw = read_private_file(self.path)
            entries: Entries = json.loads(raw) if raw else {}
            result = use(entries)
            data = json.dumps(entries, ensure_ascii=False, sort_keys=True).encode()
            if len(data) > MAX_SECRET_FILE_BYTES:
                raise SecretError("secret_file_full", "密钥文件容量不足。")
            if data != (raw or b"{}"):
                ConfigFileService._replace(self.path, raw, data)
            return result
        except (ValueError, OSError, ConfigFileError) as exc:
            raise SecretError("secret_unavailable", "无法访问私有密钥文件。") from exc
        finally:
            self.lock.release(descriptor)

    def contains_value(self, text: str) -> bool:
        """Check publication without giving the caller a private value or its owner."""
        raw = read_private_file(self.path)
        entries: Entries = json.loads(raw) if raw else {}
        return any(item["value"] in text for owner in entries.values() for item in owner.values())

    async def _owners(self, person: str) -> tuple[str, ...]:
        async with self.database.read_session() as session:
            if not await session.scalar(select(person_enabled_condition(person))):
                raise SecretError("secret_owner_required", "需要当前可用的本人身份。")
            root = await current_person_id(session, person)
            family = await person_family_ids(session, person)
        return (root, *(member for member in family if member != root))

    async def store(self, person: str, name: str, value: str) -> None:
        if not KEY_ALIAS.fullmatch(name) or name in {
            "YUKI_JOB_ID",
            "YUKI_WORK_ID",
            "YUKI_STEP_LABEL",
        }:
            raise SecretError(
                "invalid_name", "名称用大写英文字母开头，后接大写字母、数字或下划线。"
            )
        if len(value.strip()) < 4:
            raise SecretError("short_secret", "密钥太短，遮盖时会误删正常输出，至少需要四个字符。")
        if any(c in value for c in "\x00\r\n"):
            raise SecretError("invalid_value", "密钥必须是单行文本。")
        owners = await self._owners(person)

        def write(entries: Entries) -> None:
            for owner in owners:
                entries.get(owner, {}).pop(name, None)
            entries.setdefault(owners[0], {})[name] = {"value": value}

        await asyncio.to_thread(self._access, write)

    async def remove(self, person: str, name: str) -> bool:
        owners = await self._owners(person)

        def erase(entries: Entries) -> bool:
            removed = False
            for owner in owners:
                if entries.get(owner, {}).pop(name, None):
                    removed = True
            return removed

        return await asyncio.to_thread(self._access, erase)

    async def forget(self, owners: tuple[str, ...]) -> None:
        def erase(entries: Entries) -> None:
            for owner in owners:
                entries.pop(owner, None)

        if self.path.exists():
            await asyncio.to_thread(self._access, erase)

    async def names(self, person: str) -> dict[str, str]:
        owners = await self._owners(person)
        return await asyncio.to_thread(
            self._access,
            lambda entries: {
                name: item.get("last_use", "未使用")
                for owner in reversed(owners)
                for name, item in entries.get(owner, {}).items()
            },
        )

    async def for_command(self, source: dict[str, Any], names: Sequence[str]) -> dict[str, str]:
        person = source.get("actor_person_id")
        if not person or any(
            source.get(field)
            for field in (
                "plugin_id",
                "parent_work_id",
                "worker",
                "delegation_id",
                "observation_id",
            )
        ):
            raise SecretError("secret_owner_required", "只有本人发起的任务可以使用密钥。")
        if source.get("origin") == TurnOrigin.USER_MESSAGE and source.get("trigger_event_id"):
            from yuki.services.commands.confirmation import own_text

            async with self.database.read_session() as session:
                event = await session.get(ChatEventModel, source["trigger_event_id"])
            authorized = (
                event is not None
                and event.author_person_id == person
                and event.direction == "inbound"
                and event.author_kind == "person"
                and event.event_kind == "message"
                and event.suppression_status == "keeper"
                and bool(own_text(event))
            )
        else:
            authorized = (
                source.get("origin") == TurnOrigin.SCHEDULED_AUTOMATION
                and source.get("principal_kind") == "person"
                and bool(source.get("automation_run_id"))
            )
        if not authorized:
            raise SecretError("secret_owner_required", "需要本人消息或本人创建的定时安排。")
        owners = await self._owners(person)

        def resolve(entries: Entries) -> dict[str, str]:
            selected = {}
            for name in names:
                matches = [entries[o][name] for o in owners if name in entries.get(o, {})]
                if not matches:
                    raise SecretError("secret_missing", f"找不到本人密钥 {name}，命令没有执行。")
                if len(matches) > 1:
                    raise SecretError("secret_ambiguous", f"合并后有同名密钥 {name}，请重新设置。")
                selected[name] = matches[0]
            now = datetime.now(UTC).isoformat(timespec="seconds")
            for item in selected.values():
                item["last_use"] = now
            return {name: item["value"] for name, item in selected.items()}

        return await asyncio.to_thread(self._access, resolve)
