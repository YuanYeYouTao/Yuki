"""Apply a private operator's secondary-only selection to one model bundle."""

from itertools import count
from typing import Any

from yuki.admin.operations.model_profiles import ProfileEdit
from yuki.config import Settings
from yuki.deployment_setup.connection_check import ConnectionFacts, connection_preset
from yuki.model_runtime.connections import VisionConnection
from yuki.model_runtime.models import ModelProfile, ModelProtocol, ModelTask
from yuki.model_runtime.provider_presets import task_requirements


def available_name(preferred: str, profiles: dict[str, Any]) -> str:
    if preferred not in profiles:
        return preferred
    return next(f"{preferred}_{n}" for n in count(2) if f"{preferred}_{n}" not in profiles)


def service_enabled(document: dict[str, Any], name: str, settings: Settings) -> bool:
    if name in document:
        return bool(document[name]["enabled"])
    return {
        "embedding": settings.memory_embedding_enabled,
        "asr": settings.asr_enabled,
        "vision": settings.vision_enabled,
    }[name]


def _route(document: dict[str, Any], task: ModelTask, name: str, label: str) -> str:
    routes = document["routes"]
    previous = [routes.get(task, "自动"), *document["fallbacks"].pop(task, ())]
    routes[task.value] = name
    return f"{label} {'、'.join(previous)} → {name}"


def _drawing(document: dict[str, Any], profile: ModelProfile) -> str:
    preset = connection_preset(profile)
    defaults = preset[0].image_defaults if preset and preset[1] else None
    if not defaults or not defaults.model:
        return "画图保留原选择方式（没有对应的画图预设）"
    task = ModelTask.IMAGE_GENERATION
    profiles = document["profiles"]
    name = document["routes"].get(task)
    if not name or any(
        profiles[name].get(field) != value
        for field, value in (
            ("model", defaults.model),
            ("api_key_env", profile.api_key_env),
            ("base_url", profile.base_url),
            ("provider", profile.provider),
        )
    ):
        name = available_name(f"{profile.id}_image", profiles)
        ProfileEdit(name, "model", defaults.model, source=profile.id, image=True).apply(document)
    return _route(document, task, name, "画图") + f"（{defaults.model}，按预设配置，未试画）"


def apply_secondary(
    document: dict[str, Any], profile: ModelProfile, facts: ConnectionFacts, settings: Settings
) -> str:
    """Modify only the requested routes. The caller saves this together with the new key."""
    changes = ["主会话及其备用不变"]
    declared = document["profiles"][profile.id].get("capabilities", ())
    requirements = task_requirements()
    for task, label in (
        (ModelTask.MEMORY_DREAM, "夜间整理"),
        (ModelTask.MEMORY_SELF_REFLECTION, "自省"),
        (ModelTask.PLUGIN_AGENT_SESSION, "插件会话"),
    ):
        missing = set(requirements[task]).difference(declared)
        if missing:
            changes.append(f"{label}保持不变（配置未声明{'、'.join(sorted(missing))}）")
        else:
            changes.append(_route(document, task, profile.id, label))

    vision = None
    if facts.image_input and profile.protocol is ModelProtocol.CHAT_COMPLETIONS:
        vision = VisionConnection(
            base_url=profile.base_url, api_key_env=profile.api_key_env, model=profile.model
        )
    for name, label, connection in (
        ("embedding", "记忆向量", facts.embedding),
        ("asr", "语音转写", facts.asr),
        ("vision", "独立视觉", vision),
    ):
        if not service_enabled(document, name, settings):
            changes.append(f"{label}已关闭，保持不变")
        elif connection is None:
            changes.append(f"{label}未确认兼容，保持不变")
        else:
            previous = document.get(name, {})
            document[name] = connection.model_dump(mode="json", exclude_none=True)
            if name == "embedding":
                for field in ("document_template_version", "query_instruct"):
                    document[name][field] = previous.get(
                        field, getattr(settings, f"memory_embedding_{field}")
                    )
            before = previous.get("model") or "沿用启动设置"
            changes.append(f"{label} {before} → {connection.model}（{profile.id}）")

    changes.append(_drawing(document, profile))
    changes.append("联网搜索、语义接话未验证专用接口，保持不变。与主会话共用模型的任务仍沿用原配置")
    return "。".join(changes) + "。"
