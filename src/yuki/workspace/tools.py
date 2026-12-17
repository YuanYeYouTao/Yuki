"""Original files seen natively or copied byte-for-byte."""

from __future__ import annotations

from typing import Any

from yuki.domain.messages import ChatTool
from yuki.sandbox.environment_tools import tool

WORKSPACE_READ_TOOLS = frozenset({"view_file"})
WORKSPACE_TOOLS = WORKSPACE_READ_TOOLS | {"copy_file"}

# What each failure means for the next step; codes stay the stable category.
WORKSPACE_ERROR_DETAILS = {
    "attachment_not_found": "这条消息没有该附件；先读聊天记录，"
    "用真实 event_id 与从 0 开始的 attachment",
    "choose_one_source": "来源三选一：path（可带 device）、artifact_id，或 event_id 加 attachment",
    "path_outside_workspace": "Yuki 环境里文件工具只读写 /workspace 下的路径（可写相对路径），"
    "另可读 /inputs/media-cache/ 的原件；/tmp、HOME 等其他目录的文件先用 run_command "
    "复制到 /workspace。文件在本人电脑上时给 device",
    "FileNotFoundError": "该路径没有文件；用 run_command 的 ls 核对实际路径",
    "IsADirectoryError": "该路径是目录，不是文件",
    "PermissionError": "当前没有读取该文件的权限",
    "attachment_expired": "附件原件已过 24 小时保存期被清理，无法再读取",
    "sandbox_unavailable": "Yuki 的环境暂时连不上，本次没有读写文件",
    "device_file_read_unavailable": "本人电脑当前离线或没有回应，本次没有读取文件",
}


def file_source(args: dict[str, Any]) -> dict[str, Any]:
    """The one selected source; any other combination is ``choose_one_source``."""
    from yuki.workspace.store import WorkspaceError

    chosen = [
        key
        for key, present in (
            ("path", "path" in args),
            ("artifact_id", "artifact_id" in args),
            ("attachment", "event_id" in args or "attachment" in args),
        )
        if present
    ]
    if (
        len(chosen) != 1
        or ("event_id" in args) != ("attachment" in args)
        or ("device" in args and chosen != ["path"])
    ):
        raise WorkspaceError("choose_one_source")
    return {
        key: args[key]
        for key in ("path", "artifact_id", "event_id", "attachment", "device")
        if key in args
    }


def workspace_tools() -> tuple[ChatTool, ...]:
    source = {
        "path": {
            "type": "string",
            "description": "文件路径：/workspace 下的路径（可写相对路径）、"
            "/inputs/media-cache/ 下的原件，或 device 所指电脑上的路径",
        },
        "device": {
            "type": "string",
            "description": "path 所在的本人电脑设备 ID；省略为 Yuki 自己的环境",
        },
        "artifact_id": {"type": "string", "description": "已发布或已发送文件的 ID，不是 URL"},
        "event_id": {"type": "integer", "minimum": 1, "description": "聊天消息的事件 ID"},
        "attachment": {
            "type": "integer",
            "minimum": 0,
            "description": "该消息中的附件序号，从 0 开始",
        },
    }
    return (
        tool(
            "view_file",
            "直接查看一张图片或视频的画面。来源三选一：path（可带 device）、artifact_id，"
            "或 event_id 加 attachment 选聊天附件；question 写想看清什么。"
            "文件名、标签和旧摘要都不等于看过原件。",
            {**source, "question": {"type": "string", "maxLength": 2000}},
            namespace="workspace.read",
            read=True,
        ),
        tool(
            "copy_file",
            "把一个文件按字节复制到 destination，内容不经过你的上下文。来源三选一："
            "path（可带 device 表示源在本人电脑）、artifact_id，或 event_id 加 attachment；"
            "to_device 是目标本人电脑，省略写入 Yuki 环境。成功返回 size 与 sha256；"
            "结果未知时不要重复复制，按提示核对。整理表情库前先读 /workspace/stickers/AGENT.md。",
            {
                **source,
                "destination": {"type": "string"},
                "to_device": {"type": "string", "description": "目标本人电脑的设备 ID"},
            },
            ("destination",),
            namespace="workspace.write",
        ),
    )
