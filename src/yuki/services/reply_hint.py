"""The one text that tells a Main its final text reaches nobody and it speaks through ``send``.

Ordinary private and group chat, the proactive private turn and the wake of a message
Work put it last in their runtime context. A wake's request also carries the Work's
private material, so its first sentence names that material as well.
"""

from __future__ import annotations


def reply_hint(*, work: bool = False) -> dict[str, str]:
    record = (
        "聊天记录显示的是已送达的消息，工作材料和回执只有你看得到，都不要模仿续写。"
        if work
        else "上面是聊天记录，显示的是已送达的消息，不要模仿记录续写。"
    )
    return {
        "reply_hint": record
        + "你写在最终正文里的话，对方一个字都看不到。"
        + "想发言就直接调用 send 工具，把原话放进 text，想安静就不调用。"
    }
