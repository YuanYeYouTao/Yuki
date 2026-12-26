"""Personal connections, grants and the character profile."""

from yuki.services.commands.family import Command, Family

_RESOURCE = "11111111-1111-4111-8111-111111111111"
_PERSON = "22222222-2222-4222-8222-222222222222"

SHARE = Family(
    "share",
    "共享 Agent",
    (
        Command("list", "我收到的授权，管理员另见自己发布的授权和实例", who="self", private=True),
        Command(
            "grant",
            "分享自己的 Agent",
            "<实例 ID> <Person ID> <名称>",
            f"{_RESOURCE} {_PERSON} 编程",
            "对方可以接着用这个 Agent 以前的会话。",
            changes=True,
            private=True,
        ),
        Command(
            "revoke",
            "停止新的使用，运行中任务另用 stop",
            "<授权 ID>",
            _RESOURCE,
            changes=True,
            private=True,
        ),
        Command(
            "stop",
            "请求停止授权下全部或指定的运行",
            "<授权 ID> [运行 ID]",
            _RESOURCE,
            changes=True,
            private=True,
            message_only=True,
        ),
    ),
    ("授权", "分享", "借用 Agent"),
)
COMPUTER = Family(
    "computer",
    "共享收发文件",
    (
        Command("list", "我收到的授权，管理员另见自己发布的授权和电脑", who="self", private=True),
        Command(
            "grant",
            "允许某人使用我的 Yuki-Received 文件夹",
            "<设备 ID> <Person ID> <名称>",
            f"{_RESOURCE} {_PERSON} 收发文件",
            changes=True,
            private=True,
        ),
        Command("revoke", "收回收发文件权限", "<授权 ID>", _RESOURCE, changes=True, private=True),
    ),
    ("分享电脑", "授权", "互传"),
)
DEVICE = Family(
    "device",
    "配对设备",
    (
        Command(
            "list", "查看我的设备，管理员可指定人物", "[Person ID]", "", who="self", private=True
        ),
        Command(
            "revoke",
            "撤销这台设备的配对",
            "<设备 ID>",
            _RESOURCE,
            changes=True,
            private=True,
            message_only=True,
        ),
    ),
    ("连接器", "设备", "撤销配对"),
)
CHARACTER = Family(
    "character",
    "角色资料与性格",
    (
        Command("show", "查看名字和简介", who="everyone"),
        Command("name", "改名", "<名字>", "小雪", changes=True),
        Command("bio", "修改简介，- 清空", "<简介>", "来自雪山", changes=True),
        Command("soul", "读现在的性格全文", private=True),
        Command(
            "soul set",
            "替换性格全文",
            "<新全文>",
            "你是 {{name}}，语气温和。",
            "先用 character soul 阅读原文，保留要继续使用的内容。",
            changes=True,
            private=True,
        ),
    ),
    ("人设", "人格", "改名", "性格"),
)
ROUTE = Family(
    "route",
    "主动联系渠道",
    (
        Command("show", "查看主动联系走哪个绑定", "[Person ID]", "", who="self", private=True),
        Command(
            "set",
            "选择主动联系的绑定",
            "<绑定 ID> [Person ID]",
            _RESOURCE,
            "绑定 ID 见 binding list。仅管理员能指定别人。",
            who="self",
            private=True,
            changes=True,
        ),
    ),
    ("联系路由", "主动消息", "首选账号"),
)
PERSONAL_FAMILIES = (SHARE, COMPUTER, DEVICE, CHARACTER, ROUTE)
