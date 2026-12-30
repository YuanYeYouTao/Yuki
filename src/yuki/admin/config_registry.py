"""Lookup and scalar conversion for the reviewed runtime configuration catalog."""

from __future__ import annotations

import math
from collections.abc import Iterable

from pydantic import BaseModel, TypeAdapter, ValidationError

from yuki.admin.config_specs_asr import asr_config_specs
from yuki.admin.config_specs_future import future_config_specs
from yuki.admin.config_specs_global import global_config_specs
from yuki.admin.config_specs_hot import hot_config_specs
from yuki.admin.config_specs_planner_plugins import planner_plugin_config_specs
from yuki.admin.config_specs_protected import protected_config_specs
from yuki.admin.config_specs_social import social_config_specs
from yuki.admin.config_specs_tooling import tooling_config_specs
from yuki.admin.models import ConfigSpec, ConfigValue
from yuki.config import Settings
from yuki.settings_domains import DomainSettings

# A field's constraints live where Settings and its owning domain declare them; an
# override passes both, exactly as the same value in the environment does.
_DECLARATIONS: tuple[type[BaseModel], ...] = (Settings, *DomainSettings.__subclasses__())

# What each category is about, for the one-line directory of ``config list``.
CATEGORY_NAMES = {
    "agent": "工作接纳、子任务、历史与工具结果",
    "app": "服务地址和端口",
    "asr": "语音识别",
    "automation": "定时任务",
    "context": "上下文和压缩",
    "conversation": "聊天、主动说话和接话",
    "database": "数据库",
    "diagnostics": "执行记录和模型错误",
    "global": "模型并发和默认时区",
    "groups": "启动默认群",
    "memory": "记忆",
    "plugins": "插件系统",
    "rate_limit": "频率限制",
    "reply": "回复节奏和条数",
    "secret": "密钥（只显示是否已填）",
    "storage": "协议存储容量",
    "tooling": "工具并发和结果",
    "vision": "看图",
    "watchdog": "看门狗",
    "web": "搜索和网页",
}


def _registered_specs() -> tuple[ConfigSpec, ...]:
    """Return every explicitly reviewed configuration declaration."""

    return (
        *hot_config_specs(),
        *planner_plugin_config_specs(),
        *future_config_specs(),
        *global_config_specs(),
        *asr_config_specs(),
        *social_config_specs(),
        *tooling_config_specs(),
        *protected_config_specs(),
    )


class ConfigRegistry:
    """Resolve only explicitly reviewed keys and aliases."""

    def __init__(self, specs: Iterable[ConfigSpec] | None = None) -> None:
        selected = tuple(specs) if specs is not None else _registered_specs()
        self._specs = {spec.key: spec for spec in selected}
        if len(self._specs) != len(selected):
            raise ValueError("duplicate runtime configuration key")
        aliases: dict[str, str] = {}
        for spec in selected:
            for alias in (spec.key, *spec.aliases):
                normalized = alias.strip().casefold()
                previous = aliases.get(normalized)
                if previous is not None and previous != spec.key:
                    raise ValueError(f"duplicate runtime configuration alias: {alias}")
                aliases[normalized] = spec.key
        self._aliases = aliases
        self._adapters = {
            name: tuple(
                TypeAdapter(model.model_fields[name].rebuild_annotation())
                for model in _DECLARATIONS
                if name in model.model_fields
            )
            for name in {name for spec in selected for name in spec.settings_fields}
        }

    def get(self, key_or_alias: str) -> ConfigSpec:
        """Return a spec or reject unknown input before any value is processed."""

        normalized = key_or_alias.strip().casefold()
        key = self._aliases.get(normalized)
        if key is None:
            raise KeyError(key_or_alias)
        return self._specs[key]

    def maybe_get(self, key_or_alias: str) -> ConfigSpec | None:
        try:
            return self.get(key_or_alias)
        except KeyError:
            return None

    def list(self, category: str | None = None) -> tuple[ConfigSpec, ...]:
        """List the stable allowlist, optionally within one category."""

        normalized = category.strip().casefold() if category else None
        return tuple(
            spec
            for spec in self._specs.values()
            if normalized is None or spec.category.casefold() == normalized
        )

    @property
    def keys(self) -> tuple[str, ...]:
        return tuple(self._specs)

    def convert(self, spec: ConfigSpec, value: object) -> ConfigValue:  # noqa: C901, PLR0912
        """Convert untrusted command/tool input into the registered scalar type."""

        if spec.value_type == "boolean":
            if isinstance(value, bool):
                converted: ConfigValue = value
            elif isinstance(value, int) and value in {0, 1}:
                converted = bool(value)
            elif isinstance(value, str):
                token = value.strip().casefold()
                true_values = {"true", "1", "on", "yes", "是", "开启", "启用"}
                false_values = {"false", "0", "off", "no", "否", "关闭", "停用"}
                if token in true_values:
                    converted = True
                elif token in false_values:
                    converted = False
                else:
                    raise ValueError("必须是 true/false、on/off 或开启/关闭")
            else:
                raise ValueError("必须是布尔值")
        elif spec.value_type == "integer":
            if isinstance(value, bool):
                raise ValueError("必须是整数")
            if isinstance(value, int):
                converted = value
            elif isinstance(value, float) and value.is_integer():
                converted = int(value)
            elif isinstance(value, str):
                try:
                    converted = int(value.strip())
                except ValueError as exc:
                    raise ValueError("必须是整数") from exc
            else:
                raise ValueError("必须是整数")
        elif spec.value_type == "number":
            if isinstance(value, bool):
                raise ValueError("必须是数字")
            if isinstance(value, int | float):
                converted = float(value)
            elif isinstance(value, str):
                try:
                    converted = float(value.strip())
                except ValueError as exc:
                    raise ValueError("必须是数字") from exc
            else:
                raise ValueError("必须是数字")
        else:
            if not isinstance(value, str):
                raise ValueError("必须是字符串")
            converted = value.strip()
            if not converted:
                raise ValueError("不能为空")
            if spec.value_type == "enum":
                normalized_choices = {choice.casefold(): choice for choice in spec.choices}
                choice = normalized_choices.get(converted.casefold())
                if choice is None:
                    raise ValueError(f"必须是以下值之一：{', '.join(spec.choices)}")
                converted = choice

        if isinstance(converted, float) and not math.isfinite(converted):
            raise ValueError("必须是有限数字")
        for name in spec.settings_fields:
            for adapter in self._adapters[name]:
                try:
                    adapter.validate_python(converted)
                except ValidationError as exc:
                    raise ValueError(
                        exc.errors(include_input=False, include_url=False)[0]["msg"]
                    ) from exc
        return converted
