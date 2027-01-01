"""Deployment-stable social schemas; execution lives in the social service."""

from typing import Any

from yuki.domain.messages import ChatTool

_ID = {"type": "string", "format": "uuid"}


def target_schema(*keys: str, description: str) -> dict[str, Any]:
    """One internal selector: exactly one of ``keys``."""
    return {
        "type": "object",
        "description": description,
        "properties": {key: _ID for key in keys},
        "minProperties": 1,
        "maxProperties": 1,
        "additionalProperties": False,
    }


def _tool(
    name: str,
    description: str,
    properties: dict[str, Any],
    *,
    namespace: str,
    effect: str,
    required: tuple[str, ...] = (),
    result_cacheable: bool = True,
) -> ChatTool:
    return ChatTool(
        name=name,
        namespace=namespace,
        effect=effect,
        result_cacheable=result_cacheable,
        description=description,
        parameters={
            "type": "object",
            "properties": properties,
            "required": list(required),
            "additionalProperties": False,
        },
    )


def social_tool_definitions() -> tuple[ChatTool, ...]:
    cursor = {"type": "string"}
    limit = {"type": "integer", "minimum": 1}
    return (
        _tool(
            "send",
            "向当前会话或指定目标发送文字、一个文件或表情；只写最终正文不会送达。"
            "text 中换行由程序按分条规则发送；正文原位置写 @名字即可提及，"
            "指定账号复制成员目录的 @{account:UUID}。"
            "结果 status 为 unknown 或部分分条已成功时不要重发。"
            "已有任务且决定不依赖发送回执时，可同批调用 manage_task(action=finish) 或 wait。",
            {
                "text": {"type": "string"},
                "end_turn": {
                    "type": "boolean",
                    "description": (
                        "仅用于没有当前任务的普通回复。本批只有 send、每条都设 true "
                        "且全部送达时结束本轮。"
                    ),
                },
                "file": {
                    "type": "object",
                    "description": "要发送的一个文件；多个文件分多次调用",
                    "properties": {
                        "path": {
                            "type": "string",
                            "description": (
                                "/workspace、/inputs/media-cache 或 device 所指电脑上的路径"
                            ),
                        },
                        "artifact_id": {"type": "string", "description": "已有文件快照 ID"},
                        "device": {
                            "type": "string",
                            "description": "path 所在的电脑，同 copy_file 的 device",
                        },
                        "name": {"type": "string", "description": "送达时的文件名"},
                    },
                    "minProperties": 1,
                    "additionalProperties": False,
                },
                "as_file": {
                    "type": "boolean",
                    "description": "图片默认显示为聊天图片；true 按原文件发送",
                },
                "sticker": {
                    "type": "object",
                    "description": "后台配一张表情，goal 写想表达的含义；可不带 text",
                    "properties": {"goal": {"type": "string"}, "emotion": {"type": "string"}},
                    "required": ["goal"],
                    "additionalProperties": False,
                },
                "reply_to": {
                    "type": "integer",
                    "minimum": 1,
                    "description": (
                        "引用回复的内部事件 ID。答复工作进行中插进来的消息时填它："
                        "不带引用的发送算当前工作自己的交付，那条消息会在工作结束后另行处理"
                    ),
                },
                "target": target_schema(
                    "person_id",
                    "space_id",
                    "conversation_id",
                    "binding_id",
                    description=(
                        "省略为当前会话；person_id/space_id 回复当前对象时沿当前会话，"
                        "否则先走当前平台，对方在这个平台没有账号才走默认主动路由；"
                        "App/ACP 的 person_id 需另选入口。"
                        "指定平台先 find_contacts，再给 conversation_id 或 binding_id"
                    ),
                ),
            },
            namespace="social.send",
            effect="platform_send",
        ),
        _tool(
            "interact",
            "当前会话的原生互动。list 查当前入口支持的动作和表情格式。"
            "poke 戳私聊对方或群成员；react 给一条消息贴表情。成功仅表示平台接受，未知不重发。",
            {
                "action": {"type": "string", "enum": ["list", "poke", "react"]},
                "assignment_id": {
                    **_ID,
                    "description": "仅群聊 poke，取 get_members 中目标成员的当前归属 ID",
                },
                "event_id": {
                    "type": "integer",
                    "minimum": 1,
                    "description": "react 的内部消息事件 ID",
                },
                "emoji": {"type": "string", "minLength": 1, "description": "react 的平台原生表情"},
            },
            namespace="social.interact",
            effect="platform_mutate",
            required=("action",),
        ),
        _tool(
            "recall_message",
            "撤回自己发送的一条消息；只能由原发送账号撤回。",
            {"event_id": {"type": "integer", "minimum": 1}},
            namespace="social.recall",
            effect="platform_mutate",
            required=("event_id",),
        ),
        _tool(
            "read_chat",
            "读取已入账的聊天记录。省略 target 且不带筛选时读当前会话；"
            "带 query、author、has、platform、scope、since 或 until 时检索所有获准的聊天。"
            "limit 是每页命中条数，context 是每条命中前后各附带的邻文条数，不计入 limit。"
            "around 只命中该事件 ID 本身，limit 不改变结果，不接受其他筛选、cursor 或 order；"
            "该事件含合并转发时，forwards 附带其第一层消息（内层转发不展开），"
            "其中附件用该事件 ID 与 attachment 序号交给 view_file。"
            "since/until 为带时区的时间，until 不含。只读已入账内容，不接受平台消息号。",
            {
                "target": target_schema(
                    "person_id",
                    "space_id",
                    "conversation_id",
                    "binding_id",
                    "operation_id",
                    description="一个内部 ID；operation_id 定位一次发送回执",
                ),
                "query": {"type": "string", "description": "原文或语音转写中的关键词"},
                "author": {"type": "string", "description": "作者的 Person ID，或 yuki"},
                "has": {
                    "type": "array",
                    "items": {"type": "string", "enum": ["image", "video", "file", "audio"]},
                },
                "platform": {"type": "string"},
                "scope": {"type": "string", "enum": ["private", "group"]},
                "order": {"type": "string", "enum": ["recent", "oldest"]},
                "since": {"type": "string", "description": "带时区 ISO-8601，含"},
                "until": {"type": "string", "description": "带时区 ISO-8601，不含"},
                "around": {"type": "integer", "minimum": 1, "description": "锚点事件 ID"},
                "context": {
                    "type": "integer",
                    "minimum": 0,
                    "description": "每条结果前后各附带的邻文条数",
                },
                "limit": limit,
                "cursor": cursor,
            },
            namespace="social.history",
            effect="read_state",
            result_cacheable=False,
        ),
        _tool(
            "find_contacts",
            "查找人物或群，返回其当前可联系入口与历史会话。name 按人物显示名、别名或群名包含查询，"
            "人物只含曾发来消息的；account 按平台账号或群号精确查当前归属；"
            "已知内部 ID 用 target；platform 与 type 只收窄范围。同名返回多个候选，不猜目标。",
            {
                "name": {"type": "string", "maxLength": 128},
                "account": {"type": "string", "minLength": 1, "maxLength": 255},
                "target": target_schema(
                    "person_id",
                    "space_id",
                    "conversation_id",
                    "binding_id",
                    description="一个内部 ID",
                ),
                "type": {"type": "string", "enum": ["person", "group"]},
                "platform": {"type": "string"},
                "limit": limit,
                "cursor": cursor,
            },
            namespace="social.contacts",
            effect="read_state",
        ),
        _tool(
            "get_members",
            "分页读取群里已观察到的成员账号目录；不代表平台完整名册。",
            {
                "target": target_schema(
                    "space_id",
                    "binding_id",
                    "conversation_id",
                    description="群的一个内部 ID；当前群可省略",
                ),
                "limit": {"type": "integer", "minimum": 1, "maximum": 100},
                "cursor": cursor,
            },
            namespace="social.members",
            effect="external_read",
        ),
    )


SOCIAL_TOOL_NAMES = frozenset(tool.name for tool in social_tool_definitions())
