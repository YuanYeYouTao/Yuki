"""The fixed declaration of ``draw``; it never depends on the configured provider."""

from __future__ import annotations

from typing import get_args

from yuki.domain.messages import ChatTool
from yuki.model_runtime.models import ImageAspect, ImageFormat
from yuki.sandbox.environment_tools import tool

ASPECTS = get_args(ImageAspect)
FORMATS = get_args(ImageFormat)


def drawing_tools() -> tuple[ChatTool, ...]:
    text = {"type": "string"}
    return (
        tool(
            "draw",
            "画一张图，或照参考图改图；每次调用付费画一张。画好的图存在 /workspace/drawings "
            "并附在结果里给你看，还没有发给任何人：看过合适再用 send 发。"
            "约半分钟没画完先返回 id，用 wait(for=[{run: id}]) 等，再用 read_command 取图；"
            "不要为同一张图再调用一次。"
            "prompt 会发给画图服务：只写画面，不写账号、群号、ID 或链接。"
            "画真人、已有角色或你自己时附上照片或头像作参考图，外貌以图为准；"
            "没有图就不描写长相，不凭印象猜。",
            {
                "prompt": {
                    "type": "string",
                    "minLength": 1,
                    "description": "想要的画面；用「第1张图」指参考图，改图时写明改什么、保留什么",
                },
                "references": {
                    "type": "array",
                    "description": "参考图，按顺序编号；每张用 path、artifact_id，"
                    "或 event_id 加 attachment 指定，同 view_file",
                    "items": {
                        "type": "object",
                        "properties": {
                            "what": {
                                "type": "string",
                                "minLength": 1,
                                "description": "这张图是什么，如「要改的原图」「小猫的照片」",
                            },
                            "path": text,
                            "artifact_id": text,
                            "event_id": {"type": "integer", "minimum": 1},
                            "attachment": {"type": "integer", "minimum": 0},
                        },
                        "required": ["what"],
                        "additionalProperties": False,
                    },
                },
                "aspect": {
                    "type": "string",
                    "enum": list(ASPECTS),
                    "description": "方图、竖图、横图；省略用画图配置或供应商默认值",
                },
                "format": {
                    "type": "string",
                    "enum": list(FORMATS),
                    "description": "有的供应商不能选，实际格式看结果",
                },
            },
            ("prompt",),
            namespace="media.draw",
        ),
    )
