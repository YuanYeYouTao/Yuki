"""Edits to one model on a saved connection. Keep credentials in the file service."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from yuki.admin.authority.command_types import ControlCommandError
from yuki.admin.authority.problems import Problem, ProblemCode
from yuki.llm.vendor_policy import ChatWireOptions, wire_options
from yuki.model_runtime.image_routes import IMAGE_TIMEOUT_SECONDS
from yuki.model_runtime.models import ModelProfile, ModelProtocol, ModelTask
from yuki.model_runtime.provider_presets import chatgpt_plan_profiles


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


def thinking_parameters(
    provider: str, protocol: str, overrides: ChatWireOptions | None
) -> dict[str, Any]:
    """Which control the configured adapter sends when thinking is enabled."""
    # Native adapters select their dialect by protocol, even on compatible hosts.
    if protocol == ModelProtocol.CHAT_COMPLETIONS:
        options = wire_options(provider.casefold(), overrides)
    else:
        options = overrides or ChatWireOptions()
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
    if field == "thinking_budget_tokens":
        return _controls(profile)[field]
    if field in {"model", "reasoning_effort"} and f"{field}_env" in profile:
        return "env"
    if field == "thinking_enabled" and "thinking_mode" in profile:
        return profile["thinking_mode"]
    value = profile.get(field, ModelProfile.model_fields[field].default)
    return str(value) if isinstance(value, str) else value


def _model_fields(profile: dict[str, Any], model: str, document: dict[str, Any]) -> dict[str, Any]:
    fields: dict[str, Any] = {"model": model, "model_env": None}
    account = profile.get("oauth_account")
    if account and ("model_env" in profile or model != profile.get("model")):
        rates = next(
            (p["credit_rates"] for p in chatgpt_plan_profiles() if p["model"] == model), None
        )
        if not rates and document["oauth_accounts"][account].get("weekly_credit_limit") is not None:
            raise _refuse("该订阅设置了周上限，新型号没有已知费率，无法计算额度。")
        fields["credit_rates"] = rates
    return fields


@dataclass(frozen=True, slots=True)
class ProfileEdit:
    """A single editable setting, new profile, or confirmed removal. None unsets a field."""

    name: str
    field: str
    value: str | float | int | None = None
    source: str = ""
    image: bool = False
    restore: dict[str, Any] | None = None

    def apply(self, document: dict[str, Any]) -> dict[str, Any]:
        name = self.name or document["routes"][ModelTask.CHAT_AGENT]
        profiles = document["profiles"]
        change: dict[str, Any] = {"profile": name, "field": self.field, "what": name}
        if self.field == "delete":
            deletable(document, name)
            return {**change, "from": _value(profiles.pop(name), "model"), "to": "已删除"}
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
        for key, value in fields.items():
            if value is None:
                profile.pop(key, None)
            else:
                profile[key] = value
        change["to"] = _value(profile, self.field)
        if self.field in {"reasoning_effort", "thinking_budget_tokens"}:
            change["thinking_control"] = _controls(profile)["thinking_control"]
            change["enabled"] = _value(profile, "thinking_enabled") in (True, "enabled")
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
            profile.pop("search_connection", None)
        elif profile.get("search_connection") == self.source:
            profile["search_connection"] = name
        return profile

    def _fields(self, profile: dict[str, Any], document: dict[str, Any]) -> dict[str, Any]:
        if self.restore is not None:
            return self.restore
        if self.field == "model":
            return _model_fields(profile, str(self.value), document)
        if self.field == "thinking_budget_tokens":
            if "thinking_budget_tokens" not in _controls(profile):
                raise _refuse("当前连接不使用思考预算。用 model list 查看控制方式。")
            return {"wire_options": {**profile.get("wire_options", {}), self.field: self.value}}
        fields = {self.field: self.value}
        if self.field == "thinking_enabled":
            fields["thinking_mode"] = None
        elif self.field == "reasoning_effort":
            fields["reasoning_effort_env"] = None
        return fields
