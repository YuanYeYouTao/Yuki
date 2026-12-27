"""Private, incremental provider setup. Only the owner can complete a pending input."""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass
from itertools import count
from typing import Any
from uuid import uuid4

from pydantic import SecretStr

from yuki.admin.operations.models import ModelOperations
from yuki.admin.operations.provider_setup import ProviderSetupError
from yuki.config import Settings
from yuki.deployment_setup.profile_defaults import chat_capabilities
from yuki.model_runtime.models import ModelProfile
from yuki.model_runtime.provider_presets import PROVIDER_PRESETS
from yuki.services.commands.family import UsageProblem
from yuki.services.commands.model_discovery import DISCOVERY_FAILURES
from yuki.services.commands.model_secrets import write_model_key
from yuki.services.commands.model_settings import api_provider
from yuki.services.commands.results import Caller

# Generic sk- and Google API keys do not identify a model service.
_PREFIXES = {
    "sk-proj-": "openai",
    "sk-ant-api": "anthropic",
    "sk-or-v1-": "openrouter",
    "gsk_": "groq",
    "xai-": "xai",
}
_KEY_STARTS = (*_PREFIXES, "sk-", "AIza")
_ASK = "请在本私聊发 /ai secret use <供应商或基础地址>，可在末尾加型号。"
_MODEL = "请在本私聊发 /ai secret use <型号>，沿用刚才的服务商。"
_USAGE = "用法：/ai secret auto [供应商或基础地址 [型号]] <密钥>。"
_WAIT = "密钥只在内存暂存 10 分钟，发 /ai secret cancel 可清除。"


def standalone_key(text: str) -> bool:
    return text.startswith(_KEY_STARTS) and re.fullmatch(r"[a-zA-Z0-9._~+/=-]+", text) is not None


@dataclass(slots=True)
class _Pending:
    key: SecretStr
    event_id: int
    target: str | None
    timer: asyncio.TimerHandle


type _Scope = tuple[str, str | None, str | None, str]


def _profile(target: str, model: str | None, profiles: dict[str, Any]) -> ModelProfile:
    address = target.rstrip("/")
    preset = next(
        (
            item
            for item in PROVIDER_PRESETS
            if item.default_base_url
            and (
                item.default_base_url == address
                or (item.provider == target.casefold() and item.provider != "openai_compatible")
            )
        ),
        None,
    )
    if preset is not None:
        vendor, protocol, address = preset.provider, preset.protocol, preset.default_base_url
    else:
        vendor, protocol = "openai_compatible", "chat_completions"
    name = vendor
    if name in profiles:
        name = next(f"{vendor}_{n}" for n in count(2) if f"{vendor}_{n}" not in profiles)
    edit = api_provider([name, vendor, model or "discovery", protocol, address])
    return ModelProfile(
        id=name, **{**edit.value, "api_key_env": "YUKI_PRIVATE_" + uuid4().hex.upper()}
    )


class ProviderInput:
    def __init__(self, operations: ModelOperations, settings: Settings) -> None:
        self.operations = operations
        self.settings = settings
        self.pending: dict[_Scope, _Pending] = {}

    def _forget(self, scope: _Scope) -> None:
        if previous := self.pending.pop(scope, None):
            previous.timer.cancel()

    def _wait(self, scope: _Scope, key: SecretStr, event_id: int, target: str | None) -> str:
        timer = asyncio.get_running_loop().call_later(600, self.pending.pop, scope, None)
        self.pending[scope] = _Pending(key, event_id, target, timer)
        return (_MODEL if target else _ASK) + _WAIT

    async def receive(self, caller: Caller, action: str, args: list[str]) -> str:
        actor = caller.actor
        scope = (
            caller.person.principal_id.text,
            actor.canonical_conversation_id,
            actor.ingress_presence_id,
            actor.user_id,
        )
        target: str | None
        pending = self.pending.get(scope)
        if not caller.superuser:
            self._forget(scope)
            return "配置模型密钥只限超级管理员本人私聊。"
        if action == "cancel":
            self._forget(scope)
            return "已清除待接入的密钥。"
        event = actor.trigger_event_id
        assert event is not None
        if action == "use":
            if pending is None:
                return "本私聊没有待接入的密钥，请用 /ai secret auto 重新开始。"
            key, event = pending.key, pending.event_id
            target, model = _followup(pending.target, args)
        else:
            self._forget(scope)
            target, model, key = _start(args)
            if not target:
                return "无法仅凭这把密钥确定服务商，尚未发送请求。" + self._wait(
                    scope, key, event, None
                )

        try:
            return await self._connect(caller, scope, target, model, key, event)
        except ProviderSetupError as exc:
            if exc.reason == "model_required" and scope not in self.pending:
                return "没有找到可用的聊天型号。" + self._wait(scope, key, event, target)
            return DISCOVERY_FAILURES.get(exc.reason, "模型试连失败") + "，未保存。"

    async def _connect(
        self,
        caller: Caller,
        scope: _Scope,
        target: str,
        model: str | None,
        key: SecretStr,
        event: int,
    ) -> str:
        pending = self.pending.get(scope)
        if key.get_secret_value() in target or (model and key.get_secret_value() in model):
            raise UsageProblem("请勿把密钥放进地址或型号。未发送请求。")
        current = await self.operations.files.read()
        if not current["valid"]:
            return "当前模型配置有误，未保存。"
        try:
            profile = _profile(target, model, current["document"]["profiles"])
        except UsageProblem:
            return "无法确定服务商，请用 /ai admin model provider 查看名称。" + (
                _ASK if pending is not None else self._wait(scope, key, event, None)
            )
        if self.pending.get(scope) is not pending:
            return "待接入的密钥已过期或更换，请重新查看。"
        self._forget(scope)
        document = current["document"]
        selected, facts = await self.operations.probe_provider(
            caller.person,
            profile,
            model=model,
            api_key=key,
            embedding="embedding" not in document
            and self.settings.memory_embedding_enabled
            and not self.settings.memory_embedding_configured,
            asr="asr" not in document
            and self.settings.asr_enabled
            and not all(self.settings.asr_credentials),
        )
        saved = profile.model_dump(mode="json", exclude_unset=True, exclude={"id", "headers"})
        saved.update(
            model=selected,
            default_max_output_tokens=facts.max_output_tokens,
            capabilities=chat_capabilities(
                facts, profile.provider, profile.protocol.value, profile.base_url, selected
            ),
        )
        document["profiles"][profile.id] = saved
        features = ["工具调用"]
        if facts.image_input:
            features.append("看图")
        if facts.video_input:
            features.append("视频")
        for name, connection, label in (
            ("embedding", facts.embedding, "记忆向量"),
            ("asr", facts.asr, "语音转写"),
        ):
            if connection is not None:
                document[name] = connection.model_dump(mode="json", exclude_none=True)
                features.append(label)
        summary = (
            f"新增配置 {profile.id}，型号 {selected}。试连通过：{'、'.join(features)}。"
            "原有模型路由不变。配置和密钥"
        )
        return await write_model_key(
            self.operations,
            caller,
            current,
            profile.api_key_env,
            key.get_secret_value(),
            kind="provider",
            name=profile.id,
            source_event_id=event,
            summary=summary,
        )


def _start(args: list[str]) -> tuple[str | None, str | None, SecretStr]:
    if not 1 <= len(args) <= 3:
        raise UsageProblem(_USAGE)
    value = args[-1]
    if not value.isascii() or not value.isprintable():
        raise UsageProblem("密钥包含不能用于请求的字符，请检查输入。")
    if len(args) == 1:
        target = next(
            (vendor for prefix, vendor in _PREFIXES.items() if value.startswith(prefix)), None
        )
        return target, None, SecretStr(value)
    return args[0], args[1] if len(args) == 3 else None, SecretStr(value)


def _followup(target: str | None, args: list[str]) -> tuple[str, str | None]:
    if target is not None:
        if len(args) == 1 and "://" not in args[0]:
            return target, args[0]
        if len(args) == 2 and args[0] == target:
            return target, args[1]
        raise UsageProblem(_MODEL)
    if not 1 <= len(args) <= 2:
        raise UsageProblem(_ASK)
    return args[0], args[1] if len(args) == 2 else None
