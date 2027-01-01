"""The same live declaration governs native input admission and task details."""

from typing import Any

from yuki.external_agents.errors import ExternalAgentArgumentError

# New native input checked against the instance's own declared capabilities.
_DECLARED = frozenset({"prompt", "queue", "watch", "steer"})
_TOOL_ACTION = {"respond": "answer"}


def delegation_capabilities(
    executor: dict[str, Any], declared: list[str] | None
) -> list[str] | None:
    """Account quota is a device owner's query, outside an Agent share."""
    if executor.get("grant_id") and declared:
        return [capability for capability in declared if capability != "rate_limits"]
    return declared


def _no_queue(declared: frozenset[str]) -> str:
    """What the caller can still do with text this Agent does not queue."""
    steer = "只对这一轮有效的要求用 mode=steer，其余" if "steer" in declared else ""
    return (
        f"这个 Agent 运行时不接收排队的要求。{steer}等这一轮结束后，"
        "用 manage_task(action=resume, id, text) 在同一会话继续。本次未派发。"
    )


def model_refusal(
    args: dict[str, Any], declared: frozenset[str] | None
) -> ExternalAgentArgumentError | None:
    if "model" not in args:
        return None
    if args.get("model_scope", "main") == "main":
        if not declared or "model" not in declared:
            return ExternalAgentArgumentError(
                "model_unsupported",
                "实例未声明按次指定主会话模型的能力，请核对驱动和连接器版本。本次未派发。",
            )
    elif not declared or "model_all" not in declared:
        return ExternalAgentArgumentError(
            "model_scope_unsupported",
            "实例不能保证主会话与全部内部子代理都用指定模型。本次未派发。",
        )
    return None


def input_refusal(
    args: dict[str, Any],
    action: str,
    declared: frozenset[str] | None,
    *,
    exempt: bool = False,
) -> ExternalAgentArgumentError | None:
    """Original controls and undeclared actions go to the device for a decision.

    A fixed scope or model must not silently disappear on an older connection.
    """
    if refusal := model_refusal(args, declared):
        return refusal
    if "scope" in args and (not declared or "scope" not in declared):
        return ExternalAgentArgumentError(
            "connector_outdated",
            "这台电脑的连接器不支持委派范围，请先在 Desktop 更新连接器。本次未派发。",
        )
    if action in _DECLARED and not exempt and declared and action not in declared:
        if action == "queue":
            return ExternalAgentArgumentError("unsupported_action", _no_queue(declared))
        available = "、".join(
            _TOOL_ACTION.get(item, item)
            for item in sorted(declared - {"list", "get", "rate_limits"})
        )
        return ExternalAgentArgumentError(
            "unsupported_action",
            f"该实例声明不支持 {action}；可用动作：{available}。本次未派发。",
        )
    return None
