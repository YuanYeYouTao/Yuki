"""Commands about how Yuki is right now, and what she and the people did."""

from __future__ import annotations

from yuki.services.commands.family import Command, Family

_WORK = "33333333-3333-4333-8333-333333333333"
_SNAPSHOT = "ae89da1d-2096-4c9f-aeb8-25e03400b777"

STATUS = Family(
    "status",
    "体检；features 看开了哪些能力",
    (
        Command(
            "",
            "现在怎么样：版本、平台、任务、模型、最近错误、告警、磁盘",
            who="everyone",
        ),
        Command(
            "features",
            "逐项能力：开着、受限、没开，以及缺什么",
            who="everyone",
        ),
    ),
    ("状态", "体检", "现在怎么样", "正常吗", "能力", "缺什么", "新手"),
)

TRACE = Family(
    "trace",
    "某一轮怎么执行的，慢在哪",
    (
        Command(
            "",
            "一轮的时间线，默认是这个会话的上一轮",
            "[编号] [步骤] [页]",
            "128 5",
            "编号来自 trace list，也可以写任务 ID。写步骤看那一步的参数和结果，"
            "只在私聊里返回；“编号 31-”从第 31 步接着看。"
            "普通成员只能看自己触发的，管理员可看全部。",
            who="self",
        ),
        Command("list", "最近各轮：时间、时长、结果、编号", "[页]", "2", who="self"),
    ),
    ("轨迹", "为什么慢", "为什么没回", "执行过程", "时间线", "卡住"),
)

USAGE = Family(
    "usage",
    "用量：按天和模型",
    (
        Command(
            "",
            "请求数、Token、缓存命中、失败、转到备用的次数，按天和模型",
            "[today|24h|7d|30d|all] [页]",
            "7d",
            "不写范围是最近 7 天。用 ChatGPT 订阅时附本周用掉的额度。",
            who="everyone",
        ),
    ),
    ("用量", "花了多少", "Token", "缓存命中", "额度", "费用"),
)

LOGS = Family(
    "logs",
    "最近的错误",
    (
        Command(
            "",
            "最近的错误：模型、任务、管理操作、定时任务、看门狗",
            "[小时] [页]",
            "24",
            "不写就是最近 24 小时。只有时间、类别和编号，没有正文和密钥。",
        ),
    ),
    ("日志", "报错", "错误"),
)

UPDATE = Family(
    "update",
    "查新版、更新与回执",
    (
        Command("", "比较 Bot 和最新正式版，只查版本", who="everyone"),
        Command(
            "inventory",
            "列出本人安装端上报的组件、当前和可用版本及影响",
            details="先看更新来源和影响。available 为空的项目没有可执行的更新。",
            who="self",
            private=True,
        ),
        Command(
            "apply",
            "委托原安装端更新选中的组件，部署更新还需要超级管理员",
            "<清单里的 token> [其他 token…]",
            "a8d30c2b-9f73-460b-8126-284c51ca4d20",
            "先用 update inventory，按本人要求传一个或多个清单标识。"
            "只提交所选构建。受理不代表完成，重启或断线后用 update status 查原请求。"
            "更新可能中断命令，数据库迁移无法用 undo 撤回。",
            who="self",
            private=True,
            changes=True,
            message_only=True,
        ),
        Command(
            "status",
            "查本人指定的或最近一次更新的各项回执",
            "[请求 ID]",
            who="self",
            private=True,
        ),
    ),
    ("升级", "新版本", "更新", "一键更新", "连接器", "桌面端"),
)

AUTOMATION = Family(
    "automation",
    "定时任务",
    (
        Command(
            "list",
            "自己的，运行中和已暂停的；管理员写 all 看所有人的",
            "[all] [页]",
            "all",
            who="self",
            private=True,
        ),
        Command("completed", "自己的，已结束的", "[页]", "2", who="self", private=True),
        Command("show", "完整定义", "<编号>", "12", who="self", private=True),
        Command("history", "执行记录", "<编号> [页]", "12", who="self", private=True),
        Command("pause", "暂停", "<编号>", "12", who="self", changes=True),
        Command("resume", "恢复", "<编号>", "12", who="self", changes=True),
        Command(
            "cancel",
            "取消",
            "<编号>",
            "12",
            "取消后不能恢复。想以后再用就写 pause。",
            who="self",
            changes=True,
            message_only=True,
        ),
        Command(
            "run", "现在就执行一次", "<编号>", "12", who="self", changes=True, message_only=True
        ),
    ),
    ("定时", "提醒", "自动化", "日程"),
)

AGENT = Family(
    "agent",
    "能用的电脑和编程 Agent",
    (
        Command(
            "",
            "哪些电脑和 Agent 在线、系统、连接器版本、可用模型",
            "[电脑或 Agent 的名称]",
            "claude",
            "列自己连接的和别人授权给自己的。文件传送授权和 Agent 授权是分开的两种。"
            "写名称看这一个。模型和版本由连接器报告，缺失时会标明。",
            who="self",
            private=True,
        ),
        Command(
            "limits",
            "查询本人电脑上 Codex 订阅的剩余额度和重置时间",
            "<实例ID>",
            _WORK,
            "先用 agent 查看本人实例编号。只查所选实例当前登录的账户，"
            "不代表 Yuki 的聊天模型额度。共享实例不能查。",
            who="self",
            private=True,
            message_only=True,
        ),
    ),
    ("电脑", "Agent", "连接器", "在线", "Windows", "macOS", "Linux"),
)

DELEGATION = Family(
    "delegation",
    "交给编程 Agent 的活",
    (
        Command(
            "list",
            "正在跑的，自己的；管理员看到所有人的",
            "[页]",
            "2",
            who="self",
            private=True,
        ),
        Command(
            "stop",
            "停止一个",
            "<委派 ID>",
            _WORK,
            "停止当前回合并结束关系，电脑上已有改动会保留。",
            who="self",
            changes=True,
            message_only=True,
        ),
    ),
    ("委派", "派出去的", "子任务"),
)

ENVIRONMENT = Family(
    "environment",
    "Yuki 自己的电脑和快照",
    (
        Command("", "状态、限额、正在运行的命令数、上次还原", who="everyone"),
        Command("snapshots", "已有的快照", who="everyone"),
        Command(
            "snapshot",
            "现在拍一份",
            "[备注]",
            "升级前",
            "和每天自动拍的放在一起，满了会清最旧的。",
            changes=True,
            message_only=True,
        ),
        Command(
            "restore",
            "还原到一份快照",
            "<快照 ID>",
            _SNAPSHOT,
            "快照之后的文件改动会丢，正在运行的命令会中断。",
            changes=True,
            irreversible=True,
        ),
    ),
    ("沙箱", "快照", "还原", "备份"),
)

SESSION = Family(
    "session",
    "新会话、压缩、停止任务",
    (
        Command(
            "new",
            "开始新会话",
            "",
            "",
            "同 /ai new：聊天记录和长期记忆都留着，这个会话里没做完的任务会取消。"
            "这一轮说完后才切换。群里只限管理员。",
            who="self",
            changes=True,
            message_only=True,
        ),
        Command(
            "compact",
            "压缩公共历史",
            "[重点]",
            "保留接口约定",
            "同 /ai compact，会请求一次模型。在这一轮的下一次请求前压缩。群里只限管理员。",
            who="self",
            changes=True,
            message_only=True,
        ),
        Command(
            "stop",
            "停止这个会话里的任务",
            "",
            "",
            "同 /ai stop。正在回答的这一轮不算，说完就结束。",
            who="self",
            changes=True,
            message_only=True,
        ),
    ),
    ("新会话", "压缩", "停下", "别做了"),
)

STICKER = Family(
    "sticker",
    "表情索引",
    (
        Command("", "每个平台有多少表情，索引好了没有", who="everyone"),
        Command(
            "rebuild",
            "重建索引",
            "[平台]",
            "qq",
            "按已存的表情和说明重建，不请求模型，表情文件不变。",
            changes=True,
            message_only=True,
        ),
    ),
    ("表情", "表情包", "贴纸"),
)

CHANGES = Family(
    "changes",
    "最近改过什么",
    (
        Command(
            "",
            "所有领域的修改：时间、谁、从什么到什么",
            "[领域] [页]",
            "config",
            "普通成员只看到自己改的。每条前面是编号，撤回用 undo <编号>。",
            who="self",
            private=True,
        ),
    ),
    ("改过什么", "谁改的", "修改记录"),
)

UNDO = Family(
    "undo",
    "撤回修改",
    (
        Command(
            "",
            "撤回自己刚才那次修改，或 changes 里指定的一条",
            "[编号]",
            "128",
            "用的是各领域原有的回滚；不能撤回的会说明原因，不会改动任何东西。",
            who="self",
            changes=True,
        ),
    ),
    ("撤回", "撤销", "改回去", "恢复原样"),
)

OPS_FAMILIES = (
    STATUS,
    TRACE,
    USAGE,
    LOGS,
    UPDATE,
    AUTOMATION,
    AGENT,
    DELEGATION,
    ENVIRONMENT,
    SESSION,
    STICKER,
    CHANGES,
    UNDO,
)
