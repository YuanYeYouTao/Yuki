"""Write a single model credential via the normal versioned configuration operation."""

from typing import Any
from uuid import uuid4

from yuki.admin.operations.models import ModelOperations
from yuki.model_runtime.connections import CONNECTION_KEYS, SEARCH_ENV_ALIASES, SEARCH_TARGETS
from yuki.model_runtime.models import ModelProtocol
from yuki.services.commands.family import CommandRefused, UsageProblem
from yuki.services.commands.model_settings import api_provider, check_base_url, custom_endpoint
from yuki.services.commands.results import Caller

_PROVIDER_GUIDE = (
    "手动预设用 /ai secret provider <新配置名> <供应商> <型号> <密钥>。"
    "自定义地址用 /ai secret provider <新配置名> custom <型号> <协议> <地址> <密钥>。"
    "协议可选 " + "、".join(ModelProtocol) + "。"
)
_GUIDE = (
    "超管私聊可直接提供地址、模型和密钥，普通正文进入对话和历史。model apply 只引用原文。"
    f"{_PROVIDER_GUIDE}"
    "换密钥用 /ai secret model <配置名> <密钥>、"
    "/ai secret connection <embedding|vision|asr|search|search.deepseek> <密钥> 或 "
    "/ai secret semantic <连接名> <密钥>。新建兼容向量连接用 "
    "/ai secret embedding <基础地址> <模型名> <维度> <密钥>。"
    "不要把密钥放进工具参数。手动填值后可另行试连。"
)


def _targets(document: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {
        "model": document["profiles"],
        "connection": {
            name: document[section]
            for name, (section, _) in CONNECTION_KEYS.items()
            if section in document
        },
        "semantic": document.get("semantic_observation", {}).get("connections", {}),
    }


def _field(kind: str, name: str) -> str:
    return CONNECTION_KEYS[name][1] if kind == "connection" else "api_key_env"


def key_status(current: dict[str, Any]) -> dict[str, Any]:
    if not current["valid"]:
        raise UsageProblem("当前模型配置有误。")
    saved = {
        "model": current["saved_api_key_profiles"],
        "connection": current["saved_connection_keys"],
        "semantic": current["saved_semantic_keys"],
    }
    result: dict[str, Any] = {"guide": _GUIDE}
    for kind, targets in _targets(current["document"]).items():
        result[kind] = {
            name: "订阅"
            if item.get("oauth_account")
            else "已保存"
            if name in saved[kind]
            else "仅引用"
            if item.get(_field(kind, name))
            else "未设置"
            for name, item in targets.items()
        }
    return result


def _new_embedding(document: dict[str, Any], parts: list[str]) -> None:
    if "embedding" in document:
        raise UsageProblem("已有向量连接。换密钥请用 /ai secret connection embedding <密钥>。")
    _, url, model, dimensions, _ = parts
    check_base_url(url)
    document["embedding"] = {
        "base_url": url,
        "model": model,
        "dimensions": dimensions,
        "provider": "openai_compatible",
    }


def _target(action: str, parts: list[str]) -> tuple[str, str]:
    """Identify the original command without consulting today's file or presets."""
    if action == "embedding" and len(parts) == 5:
        return "connection", "embedding"
    if action == "provider" and (len(parts) == 5 or (len(parts) == 7 and parts[2] == "custom")):
        return "model", parts[1]
    if action == "auto" and len(parts) == 4:
        return "model", "custom" if "://" in parts[1] else parts[1]
    if action in {"model", "semantic", "connection"} and len(parts) == 3:
        return action, parts[1]
    raise UsageProblem(_GUIDE)


def _provider(action: str, parts: list[str], name: str) -> list[str]:
    if action == "auto":
        _, address, model, _ = parts
        if "://" not in address:
            return [name, address, model]
        protocol = None
    elif len(parts) == 5:
        return parts[1:-1]
    else:
        _, _, _, model, protocol, address, _ = parts

    try:
        protocol, root = custom_endpoint(address, model, protocol)
    except UsageProblem as exc:
        raise UsageProblem(exc.message + _PROVIDER_GUIDE) from None
    return [name, "custom", model, protocol, root]


def _key_slot(document: dict[str, Any], kind: str, name: str) -> str:
    if kind == "connection" and name in SEARCH_TARGETS:
        document.setdefault("search", SEARCH_ENV_ALIASES.copy())
    targets = _targets(document)
    target = targets[kind].get(name)
    if target is None:
        raise UsageProblem("没有这项配置。请先用 /ai admin model keys 查看可选名称。")
    if target.get("oauth_account"):
        raise UsageProblem("订阅配置使用已登录账户，未保存密钥。")
    field = _field(kind, name)
    alias: str = target.get(field) or ""
    # A clone can share its parent's alias. Only rotate a private, exclusive slot in place.
    references = sum(
        item.get(_field(group, label)) == alias
        for group, items in targets.items()
        for label, item in items.items()
    )
    if not alias.startswith("YUKI_PRIVATE_") or references > 1:
        alias = target[field] = "YUKI_PRIVATE_" + uuid4().hex.upper()
    return alias


async def save_model_key(operations: ModelOperations, caller: Caller, argument: str) -> str:
    if not caller.superuser:
        return "配置模型密钥只限超级管理员本人私聊。"
    parts = argument.split()
    action = parts[0].casefold()
    kind, name = _target(action, parts)
    spec: dict[str, Any] = {}

    async def revision() -> int:
        current = await operations.files.read()
        if not current["valid"]:
            raise UsageProblem("当前模型配置有误，未保存。")
        document = current["document"]
        if action == "embedding":
            _new_embedding(document, parts)
        elif action in {"provider", "auto"}:
            params = _provider(action, parts, name)
            try:
                edit = api_provider(params)
            except UsageProblem:
                raise UsageProblem(_PROVIDER_GUIDE) from None
            edit.apply(document)
        alias = _key_slot(document, kind, name)
        spec.update(document=document, api_keys={alias: parts[-1]})
        return int(current["revision"])

    command = await operations.executor.prepare_chat_command(
        caller.person,
        caller.actor,
        payload={
            "action": "set_key",
            "kind": kind,
            "name": name,
            "key_event_id": caller.actor.trigger_event_id,
        },
        revision=revision,
    )
    result = await operations.apply_models(caller.person, command, spec)
    if not result.success:
        if caller.actor.call_id:
            raise CommandRefused("operation_unconfirmed", "保存结果尚未确认，请先查看操作记录。")
        return "保存结果尚未确认。请先查看 /ai admin model keys 和操作记录。"
    if result.effective_state["status"] == "saved_pending_restart":
        return "密钥已保存，重启后生效。"
    return "密钥已保存，配置已加载。"
