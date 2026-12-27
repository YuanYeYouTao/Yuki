"""Private, incremental provider setup. Only the owner can complete a pending input."""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass
from typing import Any
from uuid import uuid4

from pydantic import SecretStr

from yuki.admin.operations.models import ModelOperations
from yuki.admin.operations.provider_setup import ProviderSetupError
from yuki.config import Settings
from yuki.deployment_setup.connection_check import ConnectionFacts
from yuki.deployment_setup.profile_defaults import chat_capabilities
from yuki.model_runtime.models import ModelProfile
from yuki.model_runtime.pool import ModelClientPool
from yuki.model_runtime.provider_presets import PROVIDER_PRESETS
from yuki.services.commands.family import CommandRefused, UsageProblem
from yuki.services.commands.model_discovery import DISCOVERY_FAILURES
from yuki.services.commands.model_secrets import save_model_bundle
from yuki.services.commands.model_settings import api_provider
from yuki.services.commands.results import Caller
from yuki.services.commands.secondary_routes import apply_secondary, available_name, service_enabled

# Generic sk- and Google API keys do not identify a model service.
_PREFIXES = {
    "sk-proj-": "openai",
    "sk-ant-api": "anthropic",
    "sk-or-v1-": "openrouter",
    "gsk_": "groq",
    "xai-": "xai",
}
KEY_STARTS = (*_PREFIXES, "sk-", "AIza")
_ASK = "请在私聊告诉我供应商或基础地址，也可发 /ai secret use <供应商或基础地址> [型号]。"
_MODEL = "可直接在本私聊告诉我型号。也可发 /ai secret use <型号>，沿用刚才的服务商。"
_USAGE = "用法：/ai secret auto [供应商或基础地址 [型号]] <密钥>。"
_WAIT = "密钥只在内存暂存 10 分钟，发 /ai secret cancel 可清除。"


def standalone_key(text: str) -> bool:
    return text.startswith(KEY_STARTS) and re.fullmatch(r"[a-zA-Z0-9._~+/=-]+", text) is not None


@dataclass(slots=True)
class _Pending:
    key: SecretStr
    event_id: int
    target: str | None
    timer: asyncio.TimerHandle


type _Scope = tuple[str, str | None, str | None, str]


def _scope(caller: Caller) -> _Scope:
    actor = caller.actor
    return (
        caller.person.principal_id.text,
        actor.canonical_conversation_id,
        actor.ingress_presence_id,
        actor.user_id,
    )


# Public names in addition to the preset's own id and display name.
_ALIASES = {
    "硅基流动": "siliconflow",
    "阿里云百炼": "qwen",
    "百炼": "qwen",
    "通义千问": "qwen",
    "千问": "qwen",
    "智谱": "zhipu",
    "月之暗面": "moonshot",
    "深度求索": "deepseek",
    "谷歌": "gemini",
    "火山引擎": "doubao",
}
_ADDRESS = re.compile(r"""https?://[^\s，。；、！？【】（）<>"'‘’“”`]+""")


def _provider_names() -> dict[str, str]:
    names = dict(_ALIASES)
    for item in PROVIDER_PRESETS:
        if item.provider == "openai_compatible" or not item.default_base_url:
            continue
        names[item.provider] = item.provider
        for name in item.display_name.partition(" · ")[0].split(" / "):
            names[name.casefold()] = item.provider
    return names


def _target(text: str, inferred: str | None = None) -> str | None:
    """Only a literal address or known provider named by the owner, never a tool guess."""
    # A link mentioned next to a supplier can just be a reference. Never silently
    # prefer it, or treat a provider name inside a URL as another destination.
    urls = {url.rstrip(".,;/") for url in _ADDRESS.findall(text)}
    words = _ADDRESS.sub(" ", text).casefold()
    named = {
        vendor
        for name, vendor in _provider_names().items()
        if re.search(r"(?<![a-z0-9_.-])" + re.escape(name) + r"(?![a-z0-9_.-])", words)
    }
    for item in PROVIDER_PRESETS:
        if item.default_base_url.rstrip("/") in urls and item.provider in named:
            urls.remove(item.default_base_url.rstrip("/"))
    targets = urls | named
    if not targets:
        return inferred
    return next(iter(targets)) if len(targets) == 1 else None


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
    name = available_name(vendor, profiles)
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

    def stage(self, caller: Caller, key: SecretStr, text: str) -> None:
        event = caller.actor.trigger_event_id
        assert event is not None
        scope = _scope(caller)
        self._forget(scope)
        inferred, _, _ = _start([key.get_secret_value()])
        self._wait(scope, key, event, _target(text, inferred))

    async def onboard(self, caller: Caller, args: list[str]) -> str:
        """A management call carries a destination and intent, never the secret."""
        scope = _scope(caller)
        pending = self.pending.get(scope)
        event = caller.actor.trigger_event_id
        if pending is None or event is None or event < pending.event_id:
            raise CommandRefused("no_pending_key", "本次私聊没有待接入的密钥，可能已处理或过期。")
        if args == ["cancel"]:
            self._forget(scope)
            return "已清除待接入的密钥。"
        secondary = "--secondary" in args
        if secondary:
            args.remove("--secondary")
        if len(args) > 2:
            raise UsageProblem()
        target = pending.target or _target(caller.request_text)
        if not target:
            raise CommandRefused(
                "provider_required",
                "尚未发出请求。请本人直接说出一家供应商或基础地址，不用重发密钥。",
            )
        if args and args[0] != "auto":
            supplied = args[0].rstrip("/")
            if _provider_names().get(supplied.casefold(), supplied) != target:
                raise CommandRefused(
                    "provider_mismatch",
                    "只能接入本人指定的供应商或地址，未发送请求。请核对后继续。",
                )
        model = args[1] if len(args) == 2 else None
        return await self._submit(
            caller, pending.key, pending.event_id, target, model, secondary=secondary
        )

    async def receive(self, caller: Caller, action: str, args: list[str]) -> str:
        scope = _scope(caller)
        target: str | None
        pending = self.pending.get(scope)
        if not caller.superuser:
            self._forget(scope)
            return "配置模型密钥只限超级管理员本人私聊。"
        if action == "cancel":
            self._forget(scope)
            return "已清除待接入的密钥。"
        event = caller.actor.trigger_event_id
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
            return await self._submit(caller, key, event, target, model, secondary=False)
        except CommandRefused as exc:
            return exc.message

    async def _probe(
        self,
        caller: Caller,
        document: dict[str, Any],
        profile: ModelProfile,
        key: SecretStr,
        model: str | None,
        *,
        secondary: bool,
    ) -> tuple[str, ConnectionFacts]:
        return await self.operations.probe_provider(
            caller.person,
            profile,
            model=model,
            api_key=key,
            embedding=service_enabled(document, "embedding", self.settings)
            and (
                secondary
                or ("embedding" not in document and not self.settings.memory_embedding_configured)
            ),
            asr=service_enabled(document, "asr", self.settings)
            and (secondary or ("asr" not in document and not all(self.settings.asr_credentials))),
        )

    async def secondary(self, caller: Caller, name: str) -> str:
        """Reuse the saved endpoint and credential. No new private input is required."""
        current = await self.operations.files.read()
        if not current["valid"] or name not in current["document"]["profiles"]:
            raise CommandRefused("model_not_found", "找不到有效的 API 配置，请先查 model list。")
        profile, overrides = await self.operations.files.model_connection(name)
        if profile.oauth_account or not profile.api_key_env:
            raise CommandRefused("api_required", "请选择已有的 API 密钥配置。")
        value = ModelClientPool(secret_overrides=overrides).api_key_for(profile)
        if not value:
            raise CommandRefused("key_required", "这项配置缺少密钥。")
        document = current["document"]
        try:
            _, facts = await self._probe(
                caller, document, profile, SecretStr(value), profile.model, secondary=True
            )
        except ProviderSetupError as exc:
            raise _failure(exc) from None
        summary = apply_secondary(document, profile, facts, self.settings)
        return await save_model_bundle(
            self.operations, caller, current, kind="secondary", name=name, summary=summary + "配置"
        )

    async def _submit(
        self,
        caller: Caller,
        key: SecretStr,
        event: int,
        target: str,
        model: str | None,
        *,
        secondary: bool,
    ) -> str:
        scope = _scope(caller)
        pending = self.pending.get(scope)
        if key.get_secret_value() in target or (model and key.get_secret_value() in model):
            raise UsageProblem("请勿把密钥放进地址或型号。未发送请求。")
        current = await self.operations.files.read()
        if not current["valid"]:
            raise CommandRefused("invalid_configuration", "当前模型配置有误，未保存。")
        if self.pending.get(scope) is not pending:
            raise CommandRefused("no_pending_key", "待接入的密钥已过期或更换，请重新查看。")
        document = current["document"]
        try:
            profile = _profile(target, model, document["profiles"])
        except UsageProblem:
            reminder = _ASK if pending is not None else self._wait(scope, key, event, None)
            raise CommandRefused(
                "provider_required", "无法确定服务商，请查看可用名称。" + reminder
            ) from None
        self._forget(scope)
        try:
            selected, facts = await self._probe(
                caller, document, profile, key, model, secondary=secondary
            )
        except ProviderSetupError as exc:
            if exc.reason == "model_required" and scope not in self.pending:
                reminder = self._wait(scope, key, event, target)
                raise CommandRefused(
                    "model_required", "没有找到可用的聊天型号。" + reminder
                ) from None
            raise _failure(exc) from None
        summary = self._add_profile(document, profile, selected, facts, secondary=secondary)
        return await save_model_bundle(
            self.operations,
            caller,
            current,
            api_keys={profile.api_key_env: key.get_secret_value()},
            kind="provider_secondary" if secondary else "provider",
            name=profile.id,
            source_event_id=event,
            summary=summary,
        )

    def _add_profile(
        self,
        document: dict[str, Any],
        profile: ModelProfile,
        selected: str,
        facts: ConnectionFacts,
        *,
        secondary: bool,
    ) -> str:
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
                if not secondary:
                    document[name] = connection.model_dump(mode="json", exclude_none=True)
                features.append(label)
        routing = (
            apply_secondary(
                document, profile.model_copy(update={"model": selected}), facts, self.settings
            )
            if secondary
            else "原有模型路由不变。"
        )
        return (
            f"新增配置 {profile.id}，型号 {selected}。试连通过：{'、'.join(features)}。"
            f"{routing}配置和密钥"
        )


def _failure(exc: ProviderSetupError) -> CommandRefused:
    return CommandRefused(
        "provider_" + exc.reason, DISCOVERY_FAILURES.get(exc.reason, "模型试连失败") + "，未保存。"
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
