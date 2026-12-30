"""Select exact private inputs and apply named model changes to one saved revision."""

from __future__ import annotations

import json
from contextlib import suppress
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import func, or_, select

from yuki.admin.operations.model_profiles import PROFILE_PARAMETERS
from yuki.admin.operations.models import CHAT_ROUTE, ModelOperations
from yuki.config import Settings
from yuki.identity.canonical_repository import find_identity_binding
from yuki.model_runtime.connections import (
    CONNECTION_KEYS,
    CONNECTION_MODELS,
    SEARCH_ENV_ALIASES,
    SEARCH_TARGETS,
)
from yuki.model_runtime.executor import TaskModelExecutor
from yuki.model_runtime.models import OPTIONAL_TASKS, ModelCapability, ModelProtocol, ModelTask
from yuki.model_runtime.profiles import ModelProfileCatalog, route_requirements
from yuki.model_runtime.provider_presets import PROVIDER_PRESETS
from yuki.model_runtime.search_routes import search_consumers
from yuki.persistence.models import ChatEventModel
from yuki.runtime.work_activation import current_work_control
from yuki.runtime.work_schema_v1 import inputs
from yuki.runtime.work_wait import wait_conditions
from yuki.runtime.work_wait_schema import waits
from yuki.services.commands.family import CommandRefused, UsageProblem
from yuki.services.commands.model_images import image_status
from yuki.services.commands.model_secrets import _field, _key_slot, _targets, key_status
from yuki.services.commands.model_settings import api_provider, check_base_url, custom_endpoint
from yuki.services.commands.results import Caller, result_view


class _Source(BaseModel):
    model_config = ConfigDict(extra="forbid")
    event: int | None = None
    line: int | None = Field(None, ge=1)
    after: str = ""
    before: str = ""

    def read(self, text: str) -> str:
        if self.line:
            lines = text.splitlines()
            if self.line > len(lines):
                raise UsageProblem("本人原文没有这一行。")
            text = lines[self.line - 1]
        if self.after:
            if text.count(self.after) != 1:
                raise UsageProblem("请指定原文中唯一的起始分隔。")
            text = text.partition(self.after)[2]
        if self.before:
            if self.before not in text:
                raise UsageProblem("找不到结束分隔。")
            text = text.partition(self.before)[0]
        value = text.strip()
        if not value or not value.isprintable() or not value.isascii():
            raise UsageProblem("请选取能作为请求头发送的一段本人原文。")
        return value


class _Changes(BaseModel):
    model_config = ConfigDict(extra="forbid")
    profiles: dict[str, dict[str, Any]] = {}
    connections: dict[str, dict[str, Any]] = {}
    semantic: dict[str, dict[str, Any]] = {}
    routes: dict[ModelTask, str] = {}
    fallbacks: dict[ModelTask, list[str]] = {}
    revision: int | None = None

    def targets(self) -> tuple[tuple[str, dict[str, dict[str, Any]]], ...]:
        return (
            ("model", self.profiles),
            ("connection", self.connections),
            ("semantic", self.semantic),
        )


async def _sources(operations: ModelOperations, caller: Caller) -> dict[int, str]:
    actor = caller.actor
    source = actor.trigger_event_id
    if not caller.superuser or source is None or actor.space_id is not None:
        raise CommandRefused("private_chat_required", "只接受超级管理员本人私聊。")
    control = current_work_control.get()
    event = ChatEventModel
    scope = event.id == source
    if control and control.current:
        work_id = control.current["id"]
        received = select(inputs.c.event_id).where(
            inputs.c.work_id == work_id, inputs.c.state == "consumed"
        )
        # A message that satisfies a wait is carried by the wait, not a second
        # foreground input. Use that Work's delivered match, never the newest chat.
        table, condition = wait_conditions(work_id)
        matched = (
            select(func.json_extract(condition, "$.matched.event_id"))
            .select_from(table)
            .where(
                waits.c.status == "delivered",
            )
        )
        withdrawn = select(inputs.c.event_id).where(
            inputs.c.work_id == work_id,
            inputs.c.disposition.in_(("withdrawn", "transferred")),
            inputs.c.event_id.is_not(None),
        )
        scope = or_(scope, event.id.in_(received), event.id.in_(matched)) & event.id.not_in(
            withdrawn
        )
    query = select(event).where(
        scope,
        event.direction == "inbound",
        event.event_kind == "message",
        event.author_kind == "person",
        event.scope_type == "private",
        event.author_person_id == caller.person.principal_id.text,
        event.canonical_conversation_id == actor.canonical_conversation_id,
        event.ingress_presence_id == actor.ingress_presence_id,
        event.sender_user_id == actor.user_id,
        event.suppression_status == "keeper",
    )
    async with operations.database.read_session() as session:
        binding = await find_identity_binding(session, actor.user_id, platform=actor.platform)
        if binding is None or binding.person_id != actor.person_id:
            raise UsageProblem("原账号已不属于委托人。")
        rows = (await session.scalars(query)).all()
    own = {}
    for row in rows:
        parts = json.loads(row.segments_json)
        if any("platform_edit_date" in p["data"] for p in parts if p["type"] == "yuki_context"):
            continue
        text = (
            "\n".join(p["data"]["text"] for p in parts if p["type"] == "text")
            if parts
            else row.content
        )
        if text.strip():
            own[row.id] = text
    if source not in own:
        raise UsageProblem("原委托已变更或不属于本次私聊，请本人重新说明。")
    return own


def _source(messages: dict[int, str], event: int | None) -> str:
    if event is None or event not in messages:
        raise UsageProblem("只能引用本次工作已收到且仍有效的本人私聊原文。")
    return messages[event]


def _destination(text: str, value: str) -> bool:
    # Do not accept a host/path prefix of a different URL or a URL inside a redirect.
    before, found, after = (
        text.casefold().partition(value.casefold()) if "://" not in value else text.partition(value)
    )
    if "://" in value and before.endswith("=") and "://" in before.split()[-1]:
        return False
    return bool(found) and all(
        not ch or not ch.isascii() or ch.isspace() or ch in "\"'<>[]()="
        for ch in (before[-1:], after[:1])
    )


def _profile(name: str, fields: dict[str, Any], text: str) -> dict[str, Any]:
    url = fields.pop("base_url", None)
    preset = fields.pop("preset", None)
    model = fields.pop("model")
    protocol = ModelProtocol(fields.pop("protocol"))
    if url:
        if preset or not _destination(text, url):
            raise UsageProblem("请引用本人指定的完整接收地址。")
        protocol, root = custom_endpoint(url, model, protocol)
        params = [name, fields.pop("provider", "custom"), model, protocol.value, root]
    else:
        if not preset or not any(
            p.provider == preset
            and p.protocol == protocol
            and any(
                _destination(text, v)
                for v in (preset, *p.display_name.partition(" · ")[0].split(" / "))
            )
            for p in PROVIDER_PRESETS
        ):
            raise UsageProblem("请使用本人明确选择的预设或地址。")
        params = [name, preset, model, protocol.value]
    if fields.keys() - set(PROFILE_PARAMETERS):
        raise UsageProblem("请用 model options 查看可配置参数。")
    base: dict[str, Any] = api_provider(params).value
    return {**base, **fields}


def _connection(
    document: dict[str, Any], name: str, fields: dict[str, Any], text: str, *, has_key: bool
) -> None:
    section, _ = CONNECTION_KEYS[name]
    target: dict[str, Any] = document.setdefault(
        section, SEARCH_ENV_ALIASES.copy() if section == "search" else {}
    )
    if fields.keys() - (
        set(CONNECTION_MODELS[section].model_fields)
        - {"base_url_env", *(field for _, field in CONNECTION_KEYS.values())}
    ):
        raise UsageProblem("独立连接字段无效。")
    if "base_url" in fields:
        check_base_url(fields["base_url"])
        if not _destination(text, fields["base_url"]):
            raise UsageProblem("请引用本人指定的连接地址。")
        if target.get("api_key_env") and not has_key:
            raise UsageProblem("更换接收地址请指定新密钥来源。")
        target.pop("base_url_env", None)
    elif has_key:
        _require_destination(
            text, name if target else None, target.get("base_url"), SEARCH_TARGETS.get(name)
        )
    target.update(fields)


def _require_destination(text: str, *choices: str | None) -> None:
    if not any(value and _destination(text, value) for value in choices):
        raise UsageProblem("请本人明确接收密钥的配置名、地址或预设。")


def _prepare(
    document: dict[str, Any], changes: _Changes, messages: dict[int, str], source: int | None
) -> dict[str, str]:
    keys: dict[str, str] = {}
    targets = _targets(document)
    for kind, items in changes.targets():
        for name, submitted in items.items():
            fields = submitted.copy()
            selection = fields.pop("key", None)
            text = _source(messages, fields.pop("destination_event", source))
            target = targets[kind].get(name)
            if kind == "model" and target is None:
                document["profiles"][name] = _profile(name, fields, text)
            elif kind == "connection" and name in CONNECTION_KEYS:
                _connection(document, name, fields, text, has_key=selection is not None)
            elif not target or fields or selection is None:
                raise UsageProblem("已有模型或语义连接只在这里换密钥，修改参数请用对应编辑命令。")
            else:
                _require_destination(text, name, target.get("base_url"))
            if selection is not None:
                ref = _Source.model_validate(selection)
                value = ref.read(_source(messages, ref.event if ref.event is not None else source))
                alias = _key_slot(document, kind, name)
                keys[alias] = value
    for section, updates in (("routes", changes.routes), ("fallbacks", changes.fallbacks)):
        if CHAT_ROUTE in updates:
            raise UsageProblem("主聊天和聊天备用请用 model use 或 model fallback 试连切换。")
        document[section].update({task.value: value for task, value in updates.items()})
    return keys


def _chains(document: dict[str, Any]) -> dict[str, list[str]]:
    return {
        task.value: [document["routes"][task], *document["fallbacks"].get(task, [])]
        if task in document["routes"]
        else []
        for task in ModelTask
    }


def _purposes(document: dict[str, Any], catalog: ModelProfileCatalog | None) -> dict[str, Any]:
    saved = _chains(document)
    result = {}
    for task in ModelTask:
        active = catalog.routes.get(task) if catalog else None
        result[task.value] = {
            "optional": task in OPTIONAL_TASKS,
            "saved": saved[task],
            "running": list(active.chain) if active else [],
            "requires": sorted(
                active.required_capabilities if active else route_requirements(task, None)
            ),
        }
    return result


def _summary(document: dict[str, Any], changes: _Changes) -> dict[str, Any]:
    targets = _targets(document)
    result: dict[str, Any] = {}
    for kind, items in changes.targets():
        for name in items:
            item = targets[kind].get(name)
            result[f"{kind}.{name}"] = (
                None
                if item is None
                else {
                    field: item[field]
                    for field in (
                        "enabled",
                        "provider",
                        "model",
                        "protocol",
                        "dimensions",
                        "request_model",
                    )
                    if field in item
                }
            )
    for task in changes.routes.keys() | changes.fallbacks.keys():
        result[task.value] = [document["routes"].get(task), *document["fallbacks"].get(task, [])]
    return result


async def apply_changes(operations: ModelOperations, caller: Caller, argument: str) -> Any:
    try:
        changes = _Changes.model_validate_json(argument)
    except ValidationError:
        raise UsageProblem("请按 help model apply 提供 JSON。密钥仅传事件和片段引用。") from None
    spec: dict[str, Any] = {}
    change: dict[str, Any] = {}

    async def revision() -> int:
        current = await operations.files.read()
        if not current["valid"]:
            raise UsageProblem("已存模型配置无效。")
        if changes.revision is not None and changes.revision != current["revision"]:
            raise UsageProblem("目录已变更，请重新查看 model inventory。")
        messages = await _sources(operations, caller)
        document = current["document"]
        change["from"] = _summary(document, changes)
        before = _chains(document)
        try:
            keys = _prepare(document, changes, messages, caller.actor.trigger_event_id)
        except (ValueError, KeyError, TypeError, AttributeError):
            raise UsageProblem("请核对地址、协议、型号、参数和原文引用。") from None
        spec.update(document=document, api_keys=keys)
        change.update(
            what="模型配置",
            to=_summary(document, changes),
            purposes={
                task: {"before": before[task], "saved": chain}
                for task, chain in _chains(document).items()
            },
            key_targets=[
                f"{kind}.{name}"
                for kind, items in changes.targets()
                for name, fields in items.items()
                if fields.get("key") is not None
            ],
            keys_updated=len(keys),
            tested=False,
            undo="按最新目录恢复原用途、备用顺序或自动选择。已替换的旧密钥需复用原引用或由本人补充。",
        )
        return int(current["revision"])

    command = await operations.executor.prepare_chat_command(
        caller.person,
        caller.actor,
        payload={"action": "apply", "changes": changes.model_dump(mode="json", exclude_unset=True)},
        revision=revision,
    )
    return result_view(await operations.apply_models(caller.person, command, spec, change=change))


def _loaded_references(catalog: ModelProfileCatalog) -> list[list[str]]:
    # Generated bridge profiles exist only in the active catalog. Group
    # references within this snapshot, never across pending key rotations.
    active_aliases: dict[str, list[str]] = {}
    for name, profile in catalog.profiles.items():
        if profile.api_key_env:
            active_aliases.setdefault(profile.api_key_env, []).append(f"model.{name}")
    for name, (section, field) in CONNECTION_KEYS.items():
        if active_alias := getattr(getattr(catalog, section), field, None):
            active_aliases.setdefault(active_alias, []).append(f"connection.{name}")
    return [users for users in active_aliases.values() if len(users) > 1]


async def inventory(
    operations: ModelOperations, caller: Caller, settings: Settings, executor: TaskModelExecutor
) -> dict[str, Any]:
    current = await operations.files.read()
    if not current["valid"]:
        raise UsageProblem("已存模型配置无效。")
    sources = await _sources(operations, caller)
    document = current["document"]
    aliases: dict[str, list[str]] = {}
    saved = {}
    credentials = key_status(current)
    for kind, items in _targets(document).items():
        for name, item in items.items():
            label = f"{kind}.{name}"
            alias = item.get(_field(kind, name))
            if alias:
                aliases.setdefault(alias, []).append(label)
            saved[label] = {
                k: item[k]
                for k in (
                    "enabled",
                    "provider",
                    "protocol",
                    "model",
                    "capabilities",
                    "structured_output_mode",
                    "image_auto",
                    "search_connection",
                    "search_mode",
                    "search_backend",
                    "read_backend",
                    "request_model",
                    "dimensions",
                )
                if k in item
            }
            saved[label]["credential"] = credentials[kind][name]
            # Files written outside chat may carry credentials inside the URL.
            if url := item.get("base_url"):
                with suppress(UsageProblem):
                    check_base_url(url)
                    saved[label]["base_url"] = url
            if item.get("oauth_account"):
                saved[label]["subscription"] = True
    catalog = operations.files.catalog
    running: dict[str, Any] = {}
    if catalog:
        main = catalog.profiles[catalog.routes[ModelTask.CHAT_AGENT].profile_id]
        running["routes"] = {k.value: list(v.chain) for k, v in catalog.routes.items()}
        running["profiles"] = {
            name: {
                "provider": p.provider,
                "protocol": p.protocol.value,
                "model": catalog.public_model(name),
                "search_mode": p.search_mode,
                "search_connection": p.search_connection,
                "search_backend": p.search_backend,
                "read_backend": p.read_backend,
            }
            for name, p in catalog.profiles.items()
        }
        running["shared_keys"] = _loaded_references(catalog)
        running.update(operations.files.loaded_connections())
        running["image_generation"] = image_status(executor)
        running["search_consumers"] = search_consumers(catalog, settings.web)
        running["semantic"] = operations.files.loaded_semantic_route
        if not catalog.vision:
            running["vision"] = {"enabled": settings.vision_enabled, "model": settings.vision_model}
        if not catalog.asr:
            running["asr"] = {
                "enabled": settings.asr_enabled and bool(settings.asr_credentials[0]),
                "model": settings.asr_model,
            }
        running["main_image_input"] = ModelCapability.IMAGE_INPUT in main.capabilities
        running["background_vision"] = (
            "main"
            if running["main_image_input"]
            else "vision"
            if running["vision"]["enabled"]
            else "unconfigured"
        )
    return {
        "revision": current["revision"],
        "purposes": _purposes(document, catalog),
        "connection_options": list(CONNECTION_KEYS),
        "search_backend": document.get("search_backend"),
        "search_connection": document.get("search_connection"),
        "saved": saved,
        "running": running,
        "routes": document["routes"],
        "fallbacks": document["fallbacks"],
        "shared_keys": [users for users in aliases.values() if len(users) > 1],
        "semantic": document.get("semantic_observation", {}).get("route"),
        "matches_loaded": current["matches_loaded"],
        "missing_capabilities": current["missing_capabilities"],
        "semantic_matches_loaded": current["semantic_matches_loaded"],
        "pending_restart": current["apply_mode"] == "restart",
        "trigger": caller.actor.trigger_event_id,
        "inputs": [
            {"event": event, "lines": len(text.splitlines())} for event, text in sources.items()
        ],
    }
