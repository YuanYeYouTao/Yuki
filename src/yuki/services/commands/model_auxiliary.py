"""Edit non-chat connections through the same model bundle as Desktop."""

from typing import Any

from pydantic import ValidationError

from yuki.admin.operations.models import ModelOperations
from yuki.model_runtime.connections import CONNECTION_MODELS, SEARCH_ENV_ALIASES, SEARCH_TARGETS
from yuki.model_runtime.models import ModelSearchMode
from yuki.services.commands.family import CommandRefused, UsageProblem
from yuki.services.commands.results import Caller, changed, result_view

_INDEPENDENT = tuple(key for key in CONNECTION_MODELS if key != "search")
_SETTINGS = (
    "model",
    "protocol",
    "provider",
    "dimensions",
    "query_instruct",
)
_OBSERVER = ("request_model", "response_model", "timeout_seconds")


def _fields(connection: dict[str, Any], fields: tuple[str, ...]) -> dict[str, Any]:
    return {key: connection[key] for key in fields if key in connection}


def _show(action: str, document: dict[str, Any]) -> dict[str, Any]:
    """Show the saved settings, including pending edits, without addresses or key aliases."""
    if action == "connection":
        return {
            name: _fields(document[name], ("enabled", "document_template_version", *_SETTINGS))
            if name in document
            else None
            for name in _INDEPENDENT
        }
    if action == "semantic":
        section = document.get("semantic_observation", {})
        return {
            "route": section.get("route") or ("none" if section else "environment"),
            "connections": {
                name: _fields(item, ("provider", *_OBSERVER))
                for name, item in section.get("connections", {}).items()
            },
        }
    return {
        "mode": document.get("search", {}).get("mode") or "auto",
        "backend": document.get("search_backend") or "auto",
        "default": document.get("search_connection") or "auto",
        "profiles": {
            name: {
                "mode": profile.get("search_mode", "auto"),
                "connection": profile.get("search_connection", "auto"),
                **({"backend": profile["search_backend"]} if profile.get("search_backend") else {}),
                **({"read": profile["read_backend"]} if profile.get("read_backend") else {}),
            }
            for name, profile in document["profiles"].items()
        },
    }


def _profile(document: dict[str, Any], name: str) -> dict[str, Any]:
    profile: dict[str, Any] | None = document["profiles"].get(name)
    if profile is None:
        raise UsageProblem(f"没有“{name}”这个模型配置。请用 model list 查看。")
    return profile


def profile_search(
    document: dict[str, Any],
    name: str,
    values: list[str],
    prefix: str,
    *,
    current: bool = False,
) -> dict[str, object]:
    target, *modes = values
    profile = _profile(document, name)
    if target != "auto":
        _profile(document, target)
    old, old_mode = profile.get("search_connection", "auto"), profile.get("search_mode", "auto")
    mode = modes[0] if modes else ("auto" if target == "auto" else "bridge")
    old_backend = profile.get("search_backend")
    backend = modes[1] if len(modes) > 1 else None
    if backend is not None and (
        backend not in SEARCH_TARGETS.values()
        or target != "auto"
        or mode not in {"external", "both"}
    ):
        raise UsageProblem(
            "单独选择外部后端用 auto external 或 auto both，后接 deepseek 或 tavily。"
        )
    if len(modes) > 2 or (mode != "auto" and mode not in ModelSearchMode):
        raise UsageProblem("搜索模式可选 auto、bridge、native、both、external。")
    for key, value in (("search_connection", target), ("search_mode", mode)):
        if value == "auto":
            profile.pop(key, None)
        else:
            profile[key] = value
    if backend:
        profile["search_backend"] = backend
    else:
        profile.pop("search_backend", None)
    command = "route search" if current else f"search profile {name}"
    return changed(
        f"{name} 的联网搜索",
        old
        if current and not old_backend
        else {"connection": old, "mode": old_mode, "backend": old_backend},
        target
        if current and not backend
        else {"connection": target, "mode": mode, "backend": backend},
        undo=f"{prefix}model {command} {old} {old_mode}"
        + (f" {old_backend}" if old_backend else ""),
    )


def _search(document: dict[str, Any], parts: list[str], prefix: str) -> dict[str, object]:
    if parts[0] == "profile" and len(parts) >= 3:
        return profile_search(document, parts[1], parts[2:], prefix)
    if len(parts) != 2 or parts[0] not in {"mode", "backend", "default"}:
        raise UsageProblem()
    option, value = parts
    old = _show("search", document)[option]
    selected = None if value == "auto" else value
    if option == "mode":
        # A new section inherits the alias used by installations without a search section.
        section = document.setdefault("search", SEARCH_ENV_ALIASES.copy())
        section["mode"] = selected
    elif option == "default":
        if selected:
            _profile(document, selected)
        document["search_connection"] = selected
    else:
        document["search_backend"] = selected
    return changed(f"全局搜索 {option}", old, value, undo=f"{prefix}model search {option} {old}")


def _edit_connection(
    connection: dict[str, Any], name: str, args: list[str], command: str
) -> dict[str, object]:
    if len(args) < 2 or args[0] not in _SETTINGS or args[0] not in connection:
        raise UsageProblem("该连接不支持这个参数。用 model connection show 查看。")
    field, *words = args
    if field != "query_instruct" and len(words) != 1:
        raise UsageProblem()
    before = connection[field]
    try:
        selected = CONNECTION_MODELS[name].model_validate({**connection, field: " ".join(words)})
    except ValidationError:
        raise UsageProblem(f"{field} 的取值无效。") from None
    connection[field] = getattr(selected, field)
    return changed(
        f"{name} {field}", before, connection[field], undo=f"{command} edit {name} {field} {before}"
    )


def _add_connection(
    document: dict[str, Any], name: str, args: list[str], command: str
) -> dict[str, object]:
    if name in document:
        raise UsageProblem("已有这条独立连接。要更换型号，请用 model connection edit。")
    source = _profile(document, args[0])
    if source.get("oauth_account"):
        raise UsageProblem("独立连接需要已有的 API 配置。")
    address = _fields(source, ("base_url", "base_url_env", "api_key_env"))
    # Existing chat endpoints use the compatible path, not DashScope's native path.
    if name == "embedding":
        address["provider"] = "openai_compatible"
    document[name] = {**address, "model": args[1]}
    return changed(name, "未配置", args[1], undo=f"{command} delete {name}")


def _connection(document: dict[str, Any], parts: list[str], prefix: str) -> dict[str, object]:
    if len(parts) < 2 or parts[1] not in _INDEPENDENT:
        raise UsageProblem()
    verb, name, *args = parts
    command = f"{prefix}model connection"
    if verb == "add" and len(args) == 2:
        return _add_connection(document, name, args, command)
    if name not in document:
        raise UsageProblem(f"尚未配置 {name}，请先用 model connection add 添加。")
    connection = document[name]
    if verb == "edit":
        return _edit_connection(connection, name, args, command)
    if args:
        raise UsageProblem()
    if verb == "delete":
        del document[name]
        return changed(name, connection["model"], "已移除", undo="请用原连接重新添加")
    if verb not in {"enable", "disable"}:
        raise UsageProblem()
    old = connection["enabled"]
    connection["enabled"] = verb == "enable"
    restore = "enable" if old else "disable"
    return changed(name, old, connection["enabled"], undo=f"{command} {restore} {name}")


def _edit_observer(
    connection: dict[str, Any], name: str, args: list[str], command: str
) -> dict[str, object]:
    if len(args) != 2 or args[0] not in _OBSERVER:
        raise UsageProblem()
    field, value = args
    before = connection[field]
    if field == "timeout_seconds":
        try:
            connection[field] = float(value)
        except ValueError:
            raise UsageProblem("超时时间以秒为单位。") from None
    else:
        connection[field] = value
    return changed(
        f"{name} {field}", before, connection[field], undo=f"{command} edit {name} {field} {before}"
    )


def _copy_observer(
    connections: dict[str, Any], name: str, args: list[str], command: str
) -> dict[str, object]:
    if name in connections:
        raise UsageProblem("已有同名语义连接。")
    source, model = args
    if source not in connections:
        raise UsageProblem("找不到原语义连接。")
    connections[name] = {**connections[source], "request_model": model, "response_model": model}
    return changed(name, "未配置", model, undo=f"{command} delete {name}")


def _semantic(document: dict[str, Any], parts: list[str], prefix: str) -> dict[str, object]:
    if len(parts) < 2:
        raise UsageProblem()
    verb, name, *args = parts
    command = f"{prefix}model semantic"
    section = document.get("semantic_observation")
    if not section:
        raise UsageProblem("还没有语义连接，请先在管理命令行用 model semantic use 配置。")
    connections = section["connections"]
    if verb == "add" and len(args) == 2:
        return _copy_observer(connections, name, args, command)
    if verb == "use" and not args and (name == "none" or name in connections):
        old = section["route"] or "none"
        section["route"] = "" if name == "none" else name
        return changed("语义接话连接", old, name, undo=f"{command} use {old}")
    if name not in connections:
        raise UsageProblem("找不到这条语义连接。")
    if verb == "edit":
        return _edit_observer(connections[name], name, args, command)
    if verb != "delete" or args:
        raise UsageProblem()
    if section["route"] == name:
        raise UsageProblem("请先切换到其他语义连接，或用 model semantic use none 取消选用。")
    del connections[name]
    return changed("语义接话连接", name, "已移除", undo="请用原连接重新添加")


async def auxiliary(operations: ModelOperations, caller: Caller, action: str, argument: str) -> Any:
    parts = argument.split()
    if not parts or parts == ["show"]:
        current = await operations.files.read()
        if not current["valid"] or (action == "semantic" and not current["semantic_valid"]):
            raise CommandRefused("invalid_configuration", "当前模型配置有误。")
        saved = _show(action, current["document"])
        if action == "semantic":
            return {**saved, "matches_loaded": current["semantic_matches_loaded"]}
        return {**saved, "saved_pending_restart": current["apply_mode"] == "restart"}

    change: dict[str, Any] | None = None
    document: dict[str, Any] = {}

    async def revision() -> int:
        nonlocal document, change
        current = await operations.files.read()
        if not current["valid"] or (action == "semantic" and not current["semantic_valid"]):
            raise CommandRefused("invalid_configuration", "当前模型配置有误，未修改。")
        document = current["document"]
        apply = {"search": _search, "connection": _connection, "semantic": _semantic}[action]
        change = apply(document, parts, caller.prefix)
        return int(current["revision"])

    command = await operations.executor.prepare_chat_command(
        caller.person, caller.actor, payload={"action": action, "args": parts}, revision=revision
    )
    result = await operations.apply_models(
        caller.person, command, {"document": document}, change=change
    )
    return result_view(result)
