"""Expose only the typed, non-secret profile settings used by the running adapters."""

from __future__ import annotations

from typing import Any
from urllib.parse import urlsplit

from pydantic import ConfigDict, TypeAdapter, ValidationError

from yuki.admin.operations.model_profiles import (
    MODEL_PARAMETERS,
    PROFILE_PARAMETERS,
    WIRE_PARAMETERS,
    ProfileEdit,
    adapter_options,
    thinking_parameters,
)
from yuki.llm.vendor_policy import ChatWireOptions
from yuki.model_runtime.models import (
    CreditRates,
    ModelCapability,
    ModelProfile,
    ModelProtocol,
    wire_choices,
)
from yuki.model_runtime.pool import protocol_endpoint
from yuki.model_runtime.profiles import ModelProfileCatalog
from yuki.model_runtime.provider_presets import PROVIDER_PRESETS, chatgpt_plan_profiles
from yuki.services.commands.family import UsageProblem


def _adapter(field: str) -> TypeAdapter[Any]:
    schema = ChatWireOptions if field in WIRE_PARAMETERS else ModelProfile
    return TypeAdapter(
        schema.model_fields[field].rebuild_annotation(), config=ConfigDict(allow_inf_nan=False)
    )


def _optional(field: str) -> bool:
    return field in WIRE_PARAMETERS or not ModelProfile.model_fields[field].is_required()


def _choices(field: str) -> Any:
    spec = _adapter(field).json_schema()
    # Nullable fields are removed via unset, not by sending the string "null".
    if "anyOf" in spec:
        item = spec["anyOf"][0]
        spec = spec["$defs"][item["$ref"].split("/")[-1]] if "$ref" in item else item
    if field == "capabilities":
        return [v.value for v in ModelCapability]
    if "enum" in spec:
        return spec["enum"]
    return spec if len(spec) > 1 else spec["type"]


def describe(catalog: ModelProfileCatalog, action: str, name: str) -> dict[str, Any]:
    if name not in catalog.profiles:
        raise UsageProblem("用 model list 查看已有配置名。")
    profile = catalog.profiles[name]
    fields, modes = wire_choices(profile.protocol)
    if profile.protocol.value == "chat_completions":
        fields.discard("tool_image_media_resolution")
    if action == "options":
        editable = {
            field: _choices(field)
            for field in PROFILE_PARAMETERS
            if not (profile.oauth_account and (field == "protocol" or field.startswith("image_")))
        }
        editable.update(
            {f: sorted(modes) if f == "reasoning" else _choices(f) for f in sorted(fields)}
        )
        return {"profile": name, "edit": editable, "unset": [f for f in editable if _optional(f)]}
    options = adapter_options(profile.provider, profile.protocol, profile.wire_options)
    values = profile.model_dump(
        mode="json",
        include=set(PROFILE_PARAMETERS)
        | {"provider", "search_mode", "search_connection", "search_backend"},
    )
    values.update(
        profile=name,
        model=catalog.public_model(name),
        reasoning_effort=catalog.public_effort(name),
        connection="subscription" if profile.oauth_account else "api",
        capabilities=sorted(profile.capabilities),
        wire_options=options.model_dump(mode="json", include=fields),
        **thinking_parameters(profile.provider, profile.protocol, profile.wire_options),
    )
    return values


def _rates(parts: list[str]) -> ProfileEdit:
    if len(parts) == 2 and parts[1] == "auto":
        return ProfileEdit(parts[0], "credit_rates")
    if len(parts) not in {4, 5}:
        raise UsageProblem()
    try:
        rates = CreditRates.model_validate(
            dict(zip(("input", "cached_input", "output"), parts[1:4], strict=True))
        )
    except ValidationError:
        raise UsageProblem("费率需要三个非负数字。") from None
    if len(parts) == 5:
        return ProfileEdit(parts[0], "model", parts[4], rates=rates.model_dump())
    return ProfileEdit(parts[0], "credit_rates", rates.model_dump())


def providers() -> dict[str, list[str]]:
    choices: dict[str, list[str]] = {}
    for preset in PROVIDER_PRESETS:
        if preset.default_base_url:
            choices.setdefault(preset.provider, []).append(preset.protocol)
    return {k: sorted(set(v)) for k, v in choices.items()}


def _provider(parts: list[str]) -> ProfileEdit:
    if len(parts) == 4 and parts[1] == "subscription":
        name, _, model, alias = parts
        plans = chatgpt_plan_profiles()
        plan = next((p for p in plans if p["model"] == model), None)
        if plan is None:
            plan = {k: v for k, v in plans[0].items() if k != "credit_rates"}
            plan["model"] = model
        return ProfileEdit(name, "provider", {**plan, "oauth_account": alias})
    return api_provider(parts)


def check_base_url(url: str) -> None:
    try:
        parsed = urlsplit(url)
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.hostname
            or parsed.username is not None
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError
    except ValueError:
        raise UsageProblem("请使用不含认证信息、查询参数或片段的 HTTP(S) 地址。") from None


def custom_endpoint(address: str, model: str, protocol: str | None) -> tuple[ModelProtocol, str]:
    check_base_url(address)
    root = address.rstrip("/")
    endpoint = protocol_endpoint(urlsplit(root).path, model)
    if endpoint:
        wire, suffix = endpoint
        if protocol is not None and protocol != wire:
            raise UsageProblem("协议与完整地址不一致。")
        return wire, root.removesuffix(suffix)
    if protocol is None or protocol not in ModelProtocol:
        raise UsageProblem("请指定协议和基础地址。")
    return ModelProtocol(protocol), root


def api_provider(parts: list[str]) -> ProfileEdit:
    if not 3 <= len(parts) <= 5:
        raise UsageProblem()
    name, vendor, model, *options = parts
    protocol = options[0] if options else None
    if len(options) == 2:
        # A custom host never inherits credentials, headers or aliases from a preset.
        url = options[1]
        check_base_url(url)
        alias = ""
        if vendor == "custom":
            vendor = "openai_compatible"
        if vendor.casefold() in {"fake", "subscription"}:
            raise UsageProblem()
    else:
        preset = next(
            (
                p
                for p in PROVIDER_PRESETS
                if p.provider == vendor
                and p.default_base_url
                and (protocol is None or p.protocol == protocol)
            ),
            None,
        )
        if not preset:
            raise UsageProblem("用 model provider 查看预设，或填写协议和地址。")
        protocol, url, alias = (
            preset.protocol,
            preset.default_base_url,
            preset.api_key_env_suggestion,
        )
    profile: dict[str, Any] = dict(
        provider=vendor,
        protocol=protocol,
        model=model,
        base_url=url,
        api_key_env=alias,
        timeout_seconds=600.0,
        max_retries=2,
        default_temperature=0.7,
        default_max_output_tokens=8192,
        capabilities=[],
        image_auto=False,
        structured_output_mode="text_json",
    )
    return ProfileEdit(name, "provider", profile)


def setting(action: str, parts: list[str]) -> ProfileEdit:
    if action == "provider":
        return _provider(parts)
    if action == "rates":
        return _rates(parts)
    if action == "account" and len(parts) == 4:
        return ProfileEdit(
            parts[0],
            "week",
            dict(week_starts_on=parts[1], week_starts_at=parts[2], timezone=parts[3]),
        )
    if action == "bind" and len(parts) == 2:
        return ProfileEdit(parts[0], "oauth_account", parts[1])
    return _parameter(action, parts)


def _parameter(action: str, parts: list[str]) -> ProfileEdit:
    if action == "unset" and len(parts) == 2:
        name, field = parts
        if field not in MODEL_PARAMETERS or not _optional(field):
            raise UsageProblem("只能清除可选参数。用 model options 查看可恢复项。")
        return ProfileEdit(name, field)
    if action == "edit" and len(parts) == 3:
        name, field, value = parts
        if field not in MODEL_PARAMETERS:
            raise UsageProblem("只能改下列模型参数。")
    elif action in {"effort", "thinking"} and len(parts) in {1, 2}:
        name, value = parts if len(parts) == 2 else ("", parts[0])
        field = "reasoning_effort" if action == "effort" else "thinking_enabled"
        if action == "thinking" and value not in {"on", "off"}:
            raise UsageProblem()
    else:
        raise UsageProblem()
    adapter = _adapter(field)
    argument: Any = value
    if field == "capabilities":
        argument = [] if value == "none" else value.split(",")
    try:
        typed = adapter.validate_python(argument)
    except ValidationError:
        raise UsageProblem(f"{field} 的取值无效。") from None
    return ProfileEdit(name, field, adapter.dump_python(typed, mode="json"))
