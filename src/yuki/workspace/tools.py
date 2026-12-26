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
    "device_not_found": "没有这台可用的电脑，本次没有读写文件；用 get_tasks(agents={}) "
    "查看本人的电脑和别人授权传文件的电脑（shared_computers）",
    "device_offline": "这台电脑不在线，没有确认传完；等它上线后重新复制一次即可，"
    "不会覆盖已收到的文件",
    "file_open_failed": "那台电脑上没有这个文件，或没有权限读取；核对路径后再取",
    "outside_received_folder": "别人的电脑只能读取 Yuki-Received 文件夹里的文件；"
    "让那边的 Agent 把结果存进去，再用它报告的路径",
    "computer_access_not_granted": "电脑主人没有给这一项授权，本次没有传；allowed 列出了可以做的",
    "full_access_disabled": "这台电脑的主人关掉了 Yuki 的访问，本次没有读写文件",
    "computer_access_revoked": "电脑主人已撤销这项授权，本次没有传完，不要重试",
    "computer_access_device_revoked": "授权的电脑已移除或换了主人，本次没有传",
    "connector_outdated": "这台电脑的连接器版本过旧，还做不到这一项，本次没有传；"
    "请电脑主人在 Yuki 桌面端「設定 › 這台電腦」更新连接器",
    "invalid_file_name": "destination 要有一个普通文件名",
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
            "description": "path 所在的电脑：本人电脑的设备 ID，或 shared_computers 里 "
            "allowed 含 fetch_files 的 device（只能读取它主目录下 Yuki-Received 里的文件）；"
            "省略为 Yuki 自己的环境",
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
            "path（可带 device 表示源在哪台电脑）、artifact_id，或 event_id 加 attachment；"
            "to_device 是目标电脑，省略写入 Yuki 环境；别人授权收文件的电脑只收进它固定的"
            "文件夹，destination 只取文件名，实际位置以返回的 path 为准。成功返回 size 与 sha256；"
            "结果未知时不要重复复制，按提示核对。整理表情库前先读 /workspace/stickers/AGENT.md。",
            {
                **source,
                "destination": {"type": "string"},
                "to_device": {
                    "type": "string",
                    "description": "目标电脑：本人电脑的设备 ID，或 get_tasks 的 agents "
                    "目录里 shared_computers 中 allowed 含 receive_files 的 device",
                },
            },
            ("destination",),
            namespace="workspace.write",
        ),
    )
