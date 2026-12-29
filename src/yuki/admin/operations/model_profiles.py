"""Edits to one model on a saved connection. Keep credentials in the file service."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from pydantic import ValidationError

from yuki.admin.authority.command_types import ControlCommandError
from yuki.admin.authority.problems import Problem, ProblemCode
from yuki.llm.vendor_policy import ChatWireOptions, wire_options
from yuki.model_runtime.image_routes import IMAGE_TIMEOUT_SECONDS
from yuki.model_runtime.models import (
    ModelProfile,
    ModelProtocol,
    ModelTask,
    OAuthAccount,
    wire_choices,
)
from yuki.model_runtime.provider_presets import chatgpt_plan_profiles

PROFILE_PARAMETERS = (
    "model",
    "protocol",
    "capabilities",
    "structured_output_mode",
    "reasoning_effort",
    "thinking_enabled",
    "default_temperature",
    "default_max_output_tokens",
    "max_output_tokens_limit",
    "max_input_tokens",
    "context_window_tokens",
    "timeout_seconds",
    "connect_timeout_seconds",
    "max_retries",
    "read_backend",
    "image_auto",
    "image_edit_model",
    "image_aspect",
    "image_format",
)
WIRE_PARAMETERS = tuple(ChatWireOptions.model_fields)
MODEL_PARAMETERS = (*PROFILE_PARAMETERS, *WIRE_PARAMETERS)


def _refuse(reason: str) -> ControlCommandError:
    return ControlCommandError(Problem(ProblemCode.PRECONDITION_FAILED, {"reason": reason}))


def _profile(document: dict[str, Any], name: str) -> dict[str, Any]:
    profiles: dict[str, dict[str, Any]] = document["profiles"]
    if name not in profiles:
        raise _refuse(f"没有“{name}”这个模型配置。用 model list 查看。")
    return profiles[name]


def deletable(document: dict[str, Any], name: str) -> None:
    """Check every route, fallback and search edge that would outlive this profile."""
    _profile(document, name)
    uses = [task for task, head in document["routes"].items() if head == name]
    uses.extend(f"{task} 备用" for task, chain in document["fallbacks"].items() if name in chain)
    if document.get("search_connection") == name:
        uses.append("全局搜索")
    uses.extend(
        f"{key} 的搜索"
        for key, profile in document["profiles"].items()
        if key != name and profile.get("search_connection") == name
    )
    if uses:
        raise _refuse(f"{name} 仍用于{'、'.join(uses)}，请先更换这些连接。")


def adapter_options(
    provider: str, protocol: str, overrides: ChatWireOptions | None
) -> ChatWireOptions:
    if protocol == ModelProtocol.CHAT_COMPLETIONS:
        return wire_options(provider.casefold(), overrides)
    # The native adapters choose defaults by protocol, including on compatible hosts.
    if protocol == ModelProtocol.RESPONSES:
        return ChatWireOptions(
            tool_image_detail=wire_options(provider.casefold(), overrides).tool_image_detail
        )
    if protocol == ModelProtocol.GEMINI:
        return wire_options("gemini", overrides)
    return overrides or ChatWireOptions()


def thinking_parameters(
    provider: str, protocol: str, overrides: ChatWireOptions | None
) -> dict[str, Any]:
    """Which control the configured adapter sends when thinking is enabled."""
    options = adapter_options(provider, protocol, overrides)
    if options.reasoning in {"budget", "enable_thinking"}:
        return {
            "thinking_control": "budget",
            "thinking_budget_tokens": options.thinking_budget_tokens,
        }
    if options.reasoning == "builtin":
        return {"thinking_control": "builtin"}
    if options.reasoning == "thinking" and not options.send_reasoning_effort:
        return {"thinking_control": "switch"}
    return {"thinking_control": "effort"}


def _controls(profile: dict[str, Any]) -> dict[str, Any]:
    return thinking_parameters(
        profile["provider"],
        profile.get("protocol", ModelProtocol.CHAT_COMPLETIONS),
        ChatWireOptions.model_validate(profile.get("wire_options", {})),
    )


def _value(profile: dict[str, Any], field: str) -> Any:
    if field in WIRE_PARAMETERS:
        options = adapter_options(
            profile["provider"],
            profile.get("protocol", ModelProtocol.CHAT_COMPLETIONS),
            ChatWireOptions.model_validate(profile.get("wire_options", {})),
        )
        return getattr(options, field)
    if field in {"model", "reasoning_effort"} and f"{field}_env" in profile:
        return "env"
    if field == "thinking_enabled" and "thinking_mode" in profile:
        return profile["thinking_mode"]
    value = profile.get(field, ModelProfile.model_fields[field].default)
    if field == "capabilities":
        return sorted(value)
    return str(value) if isinstance(value, str) else value


def _preset_rates(model: str) -> dict[str, float] | None:
    return next((p["credit_rates"] for p in chatgpt_plan_profiles() if p["model"] == model), None)


def _model_fields(
    profile: dict[str, Any],
    model: str,
    document: dict[str, Any],
    rates: dict[str, float] | None = None,
) -> dict[str, Any]:
    fields: dict[str, Any] = {"model": model, "model_env": None}
    account = profile.get("oauth_account")
    if rates is not None:
        fields["credit_rates"] = rates
    elif account and ("model_env" in profile or model != profile.get("model")):
        rates = _preset_rates(model)
        if not rates and document["oauth_accounts"][account].get("weekly_credit_limit") is not None:
            raise _refuse("该订阅设置了周上限，新型号没有已知费率，无法计算额度。")
        fields["credit_rates"] = rates
    return fields


def _update(profile: dict[str, Any], fields: dict[str, Any]) -> None:
    for key, value in fields.items():
        # A missing read_backend means an older editor. Pass an explicit clear to storage.
        if value is None and key != "read_backend":
            profile.pop(key, None)
        else:
            profile[key] = value


@dataclass(frozen=True, slots=True)
class ProfileEdit:
    """A single editable setting, new profile, or confirmed removal. None unsets a field."""

    name: str
    field: str
    value: Any = None
    source: str = ""
    image: bool = False
    restore: dict[str, Any] | None = None
    rates: dict[str, float] | None = None

    remove_account: str = ""

    @property
    def account(self) -> str:
        if self.restore is not None:
            if self.field == "week":
                return self.name
            return str(self.restore.get("oauth_account", ""))
        if self.field == "provider":
            return str(self.value.get("oauth_account", ""))
        if self.field == "oauth_account":
            return str(self.value)
        return self.name if self.field == "week" else ""

    def _week(self, document: dict[str, Any]) -> dict[str, Any]:
        accounts = document["oauth_accounts"]
        account = accounts[self.name]
        fields = self.restore if self.restore is not None else self.value
        original = {k: account[k] for k in fields}
        try:
            updated = OAuthAccount.model_validate({**account, **fields}).model_dump(mode="json")
        except ValidationError:
            raise _refuse("请检查每周起始日、时间和时区。") from None
        accounts[self.name] = updated
        return {
            "profile": self.name,
            "field": self.field,
            "what": "订阅计费周",
            "restore": original,
            "from": original,
            "to": {k: updated[k] for k in fields},
        }

    def apply(self, document: dict[str, Any]) -> dict[str, Any]:
        # OAuth login owns the credential. The first local use creates only its billing policy.
        accounts = document["oauth_accounts"]
        created = bool(self.account) and self.account not in accounts
        if created:
            accounts[self.account] = OAuthAccount().model_dump(mode="json")
        change = self._apply(document)
        if created:
            change["created_account"] = self.account
        if self.remove_account:
            del accounts[self.remove_account]
        return change

    def _apply(self, document: dict[str, Any]) -> dict[str, Any]:
        if self.field == "week":
            return self._week(document)
        name = self.name or document["routes"][ModelTask.CHAT_AGENT]
        profiles = document["profiles"]
        change: dict[str, Any] = {"profile": name, "field": self.field, "what": name}
        if self.field == "delete":
            deletable(document, name)
            return {**change, "from": _value(profiles.pop(name), "model"), "to": "已删除"}
        if self.field == "provider":
            if name in profiles:
                raise _refuse("已有同名配置。请另取名。")
            profiles[name] = self.value
            return {**change, "from": "未配置", "to": self.value["model"], "undo_add": True}
        if self.source:
            profiles[name] = self._copy(document, name)
        profile = _profile(document, name)
        fields = self._fields(profile, document)
        if self.source:
            change.update({"from": "未配置", "undo_add": True})
        else:
            change.update(
                what=f"{name} {self.field}",
                restore={key: profile.get(key) for key in fields},
            )
            change["from"] = _value(profile, self.field)
        _update(profile, fields)
        change["to"] = _value(profile, self.field)
        if self.field in {"reasoning_effort", "thinking_budget_tokens"}:
            change["thinking_control"] = _controls(profile)["thinking_control"]
            change["enabled"] = _value(profile, "thinking_enabled") in (True, "enabled")
        if self.field == "default_temperature":
            protocol = profile.get("protocol", ModelProtocol.CHAT_COMPLETIONS)
            options = adapter_options(
                profile["provider"],
                protocol,
                ChatWireOptions.model_validate(profile.get("wire_options", {})),
            )
            change["sends_temperature"] = options.send_temperature
        if self.rates is not None:
            change["what"] = f"{name} 型号及订阅费率"
            change["from"] = {
                "model": change["from"],
                "credit_rates": change["restore"]["credit_rates"],
            }
            change["to"] = {"model": change["to"], "credit_rates": self.rates}
        return change

    def _copy(self, document: dict[str, Any], name: str) -> dict[str, Any]:
        if name in document["profiles"]:
            raise _refuse(f"已有同名配置 {name}，请另取名或用 model edit。")
        profile = dict(_profile(document, self.source))
        if self.image:
            if profile.get("oauth_account"):
                raise _refuse("画图只支持 API 连接。")
            profile.update(timeout_seconds=IMAGE_TIMEOUT_SECONDS, capabilities=[])
            profile.pop("search_mode", None)
            profile.pop("read_backend", None)
            profile.pop("search_backend", None)
            profile.pop("search_connection", None)
        elif profile.get("search_connection") == self.source:
            profile["search_connection"] = name
        return profile

    def _fields(self, profile: dict[str, Any], document: dict[str, Any]) -> dict[str, Any]:
        if self.restore is not None:
            return self.restore
        if (
            self.field in {"credit_rates", "oauth_account"} or self.rates is not None
        ) and not profile.get("oauth_account"):
            raise _refuse("只有订阅配置能切换账户和设置额度费率。")
        if self.field == "credit_rates" and self.value is None:
            rates = _preset_rates(_value(profile, "model"))
            if rates is None:
                raise _refuse("没有可用的预设费率。请明确填写输入、缓存输入和输出费率。")
            return {"credit_rates": rates}
        if self.field == "model":
            return _model_fields(profile, str(self.value), document, self.rates)
        if self.field in WIRE_PARAMETERS:
            return self._wire(profile)
        if (
            self.field.startswith("image_")
            and profile.get("oauth_account")
            and self.value is not None
        ):
            raise _refuse("画图只支持 API 连接。")
        fields = {self.field: self.value}
        if self.field == "thinking_enabled":
            fields["thinking_mode"] = None
        elif self.field == "reasoning_effort":
            fields["reasoning_effort_env"] = None
        return fields

    def _wire(self, profile: dict[str, Any]) -> dict[str, Any]:
        protocol = ModelProtocol(profile.get("protocol", ModelProtocol.CHAT_COMPLETIONS))
        allowed, modes = wire_choices(protocol)
        if (
            self.field == "tool_image_media_resolution"
            and protocol == ModelProtocol.CHAT_COMPLETIONS
            and self.value is not None
        ):
            raise _refuse("该分辨率提示只用于 Gemini。聊天兼容协议使用 tool_image_detail。")
        if self.field not in allowed or (
            self.field == "reasoning" and self.value is not None and self.value not in modes
        ):
            raise _refuse("当前协议不支持这个选项。用 model options 查看。")
        options = dict(profile.get("wire_options", {}))
        if self.value is None:
            options.pop(self.field, None)
        else:
            if self.field == "thinking_budget_tokens" and "thinking_budget_tokens" not in _controls(
                profile
            ):
                raise _refuse("当前连接不使用思考预算。用 model options 查看可用的思考方式。")
            options[self.field] = self.value
        return {"wire_options": options or None}
