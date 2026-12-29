"""The ``skill`` family: what each command is called, takes and does."""

from __future__ import annotations

from yuki.services.commands.family import Command, Family
from yuki.skills.store import MAX_PURPOSE

SKILL = Family(
    "skill",
    "技能：做某一类事的方法，记下、查看、改进、退役",
    (
        Command(
            "list",
            "有哪些技能、用过几次、是否在目录里",
            "[pending|retired] [页码]",
            "",
            "pending 是别人教的、等主人批准的；retired 是已退役的。",
            who="everyone",
        ),
        Command("search", "按名称、用途和正文找", "<词>", "周报", who="everyone"),
        Command(
            "show",
            "读正文；写版本号看旧版",
            "<名称> [版本]",
            "写周报",
            "读当前正文会记录一次使用，退役的技能会恢复使用。指定版本时不计使用。",
            who="everyone",
            ordered=True,
        ),
        Command(
            "new",
            "记下一个新技能",
            "<名称> <什么时候用>，换行后写正文",
            "写周报 要每周总结时\n1. 先看这一周的任务记录。",
            "只在这三种时候记：对方要求记下；你被纠正后，新做法成功了；同一类事第二次做。"
            f"有相近的就用 skill edit 改旧的。名称不含空格，“什么时候用”最多 {MAX_PURPOSE} 字，"
            "正文写步骤和要避开的错。不写密码、密钥、私聊内容和人名。"
            "主人教的对所有人通用；别人教的先只在对方私聊里列出，等主人批准。",
            who="self",
            changes=True,
            message_only=True,
        ),
        Command(
            "edit",
            "改成新的一版",
            "<名称> <现在的版本> [什么时候用]，换行后写新的完整正文",
            "写周报 1 要每周总结时\n1. 先看任务记录和日历。",
            "只改“什么时候用”就不写正文，只改正文就不写“什么时候用”。旧版一直保留。",
            who="self",
            changes=True,
            message_only=True,
        ),
        Command("history", "每一版的时间和用途", "<名称>", "写周报", who="everyone"),
        Command(
            "rollback",
            "用某个旧版的内容再出一版",
            "<名称> <版本>",
            "写周报 1",
            who="self",
            changes=True,
            message_only=True,
        ),
        Command(
            "retire",
            "退役：不再列出，仍能搜到和读",
            "<名称>",
            "写周报",
            "",
            "self",
            True,
            message_only=True,
        ),
        Command(
            "restore", "让退役的回到目录", "<名称>", "写周报", "", "self", True, message_only=True
        ),
        Command(
            "pin",
            "固定在目录里；off 取消",
            "<名称> [off]",
            "写周报",
            changes=True,
            message_only=True,
        ),
        Command(
            "approve",
            "让别人教的对所有人通用；off 改回只给教的人用",
            "<名称> [off]",
            "写周报",
            changes=True,
            message_only=True,
        ),
        Command(
            "install",
            "查看链接里的技能，确认后安装",
            "<公开链接> [精简用途]",
            "https://example.org/weekly/SKILL.md",
            "只读 SKILL.md 正文，可给 GitHub 目录。不安装附件或脚本。"
            "把来源和全文给对方看，再请对方单独发消息确认。",
            changes=True,
            irreversible=True,
        ),
        Command("export", "把当前版本导出为 SKILL.md 文本", "<名称>", "写周报"),
        Command("delete", "彻底删除全部版本", "<名称>", "写周报", changes=True, irreversible=True),
    ),
    ("技能", "做法", "方法", "流程", "记成技能", "学会"),
)
