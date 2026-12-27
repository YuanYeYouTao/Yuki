"""Write a single model credential via the normal versioned configuration operation."""

from typing import Any
from uuid import uuid4

from yuki.admin.operations.models import ModelOperations
from yuki.model_runtime.connections import CONNECTION_MODELS
from yuki.services.commands.family import CommandRefused, UsageProblem
from yuki.services.commands.model_settings import api_provider, check_base_url
from yuki.services.commands.results import Caller

_GUIDE = (
    "超管本人私聊直接说供应商、用途，附上 API Key: <值>。用 model onboard 接入暂存的密钥。"
    "也支持 /ai secret auto <密钥>。可指定供应商或基础地址，"
    "会向对应服务商试连，可能收费。发后请撤回。"
    "手动预设用 /ai secret provider <新配置名> <供应商> <型号> <密钥>。"
    "换密钥用 /ai secret model <配置名> <密钥>、"
    "/ai secret connection <embedding|vision|asr|search> <密钥> 或 "
    "/ai secret semantic <连接名> <密钥>。新建兼容向量连接用 "
    "/ai secret embedding <基础地址> <模型名> <维度> <密钥>。"
    "不要把密钥放进工具参数。手动填值后可另行试连。"
)


def _targets(document: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {
        "model": document["profiles"],
        "connection": {k: document[k] for k in CONNECTION_MODELS if k in document},
        "semantic": document.get("semantic_observation", {}).get("connections", {}),
    }


def _field(kind: str, name: str) -> str:
    return "tavily_api_key_env" if (kind, name) == ("connection", "search") else "api_key_env"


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


def _new_embedding(document: dict[str, Any], parts: list[str]) -> str:
    if "embedding" in document:
        raise UsageProblem("已有向量连接。换密钥请用 /ai secret connection embedding <密钥>。")
    if len(parts) != 5:
        raise UsageProblem(_GUIDE)
    _, url, model, dimensions, key = parts
    check_base_url(url)
    document["embedding"] = {
        "base_url": url,
        "model": model,
        "dimensions": dimensions,
        "provider": "openai_compatible",
    }
    return key


def _submission(document: dict[str, Any], argument: str) -> tuple[str, str, str]:
    parts = argument.split()
    kind = parts[0].casefold()
    if kind == "embedding":
        value = _new_embedding(document, parts)
        kind, name = "connection", "embedding"
    elif kind == "provider":
        if len(parts) != 5:
            raise UsageProblem(_GUIDE)
        edit = api_provider(parts[1:-1])
        edit.apply(document)
        kind, name, value = "model", parts[1], parts[-1]
    elif len(parts) == 3:
        name, value = parts[1:]
    else:
        raise UsageProblem(_GUIDE)

    return kind, name, value


async def save_model_key(operations: ModelOperations, caller: Caller, argument: str) -> str:
    if not caller.superuser:
        return "配置模型密钥只限超级管理员本人私聊。"
    current = await operations.files.read()
    if not current["valid"]:
        return "当前模型配置有误，未保存。"
    document = current["document"]
    kind, name, value = _submission(document, argument)
    targets = _targets(document)
    target = targets[kind].get(name)
    if target is None:
        return "没有这项配置。请先用 /ai admin model keys 查看可选名称。"
    if target.get("oauth_account"):
        return "订阅配置使用已登录账户，未保存密钥。"
    field = _field(kind, name)
    alias = target.get(field, "")
    # A clone can share its parent's alias. Only rotate a private, exclusive slot in place.
    references = sum(
        item.get(_field(group, label)) == alias
        for group, items in targets.items()
        for label, item in items.items()
    )
    if not alias.startswith("YUKI_PRIVATE_") or references > 1:
        alias = target[field] = "YUKI_PRIVATE_" + uuid4().hex.upper()

    return await save_model_bundle(
        operations, caller, current, api_keys={alias: value}, kind=kind, name=name
    )


async def save_model_bundle(
    operations: ModelOperations,
    caller: Caller,
    current: dict[str, Any],
    *,
    api_keys: dict[str, str] | None = None,
    kind: str,
    name: str,
    source_event_id: int | None = None,
    summary: str = "密钥",
) -> str:
    """Commit the credential and profile together, excluding the key from receipts."""

    async def revision() -> int:
        return int(current["revision"])

    command = await operations.executor.prepare_chat_command(
        caller.person,
        caller.actor,
        payload={
            "action": "set_key" if api_keys else "secondary",
            "kind": kind,
            "name": name,
            **(
                {"key_event_id": source_event_id or caller.actor.trigger_event_id}
                if api_keys
                else {}
            ),
        },
        revision=revision,
    )
    result = await operations.apply_models(
        caller.person, command, {"document": current["document"], "api_keys": api_keys or {}}
    )
    if not result.success:
        if caller.actor.call_id:
            raise CommandRefused("operation_unconfirmed", "保存结果尚未确认，请先查看操作记录。")
        return "保存结果尚未确认。请先查看 /ai admin model keys 和操作记录。"
    if result.effective_state["status"] == "saved_pending_restart":
        return f"{summary}已保存，重启后生效。"
    return f"{summary}已保存，配置已加载。"
