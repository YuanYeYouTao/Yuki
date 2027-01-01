"""The one registration of management commands: names, arguments, help and who may use them.

The parser, ``/ai admin``, the model's ``yuki`` tool, layered help and search all read
this catalog.

Adding a family:

1. Declare a ``Family`` of ``Command`` in its own file, importing both from ``family.py``,
   and add it to ``FAMILIES`` below. Parsing, permissions, all help layers and the search
   entries of its commands follow from that declaration.
2. Write ``async def run(caller, command_name, argument)`` and attach it once where its
   services exist: ``command_service.management.commands.attach(FAMILY, run)``. A handler
   returns text or a JSON-ready dict and raises ``UsageProblem`` for a wrong argument or
   ``CommandRefused(code, text)`` when nothing was done; domain errors are translated.
3. ``who`` is ``everyone`` only for reads that hold nobody's private data; ``self`` when it
   concerns the asking person (the handler refuses other people's data to a non-superuser
   with ``others_refused()``); otherwise ``superuser``. ``changes`` marks a write,
   ``private`` a result for private chats only. Mark a one-off effect or a write
   requiring this message as evidence ``message_only``: a schedule cannot request it.
4. A change goes through ``prepare_chat_command`` or an existing idempotent operation keyed
   by ``caller.actor.call_id``, and answers with from, to, effect and undo (``changed()``).
5. ``irreversible`` needs ``impact=`` in ``attach``: a text saying what would be affected.
   The confirmation itself is done by the tool.
6. Things that differ per person or at run time, such as skills, join search with
   ``entries=`` in ``attach``: an async function from the caller to ``lookup.entry(...)``.
7. Keep to the limits the catalog test checks: ``help`` 800, ``help <family>`` 1200,
   ``help <family> <command>`` 800 characters. Every ``example`` must parse.
"""

from __future__ import annotations

from dataclasses import dataclass
from difflib import get_close_matches

from yuki.admin.operations.model_profiles import MODEL_PARAMETERS
from yuki.services.commands.family import (
    WHO_MAY,
    Command,
    CommandRefused,
    Family,
    UsageProblem,
    Who,
)
from yuki.services.commands.group import GROUP_BOT_ACTIONS
from yuki.services.commands.ops_catalog import OPS_FAMILIES
from yuki.services.commands.personal_catalog import PERSONAL_FAMILIES
from yuki.services.commands.skill_catalog import SKILL

_UUID = "11111111-1111-4111-8111-111111111111"
_OTHER = "22222222-2222-4222-8222-222222222222"
_RUN = "33333333-3333-4333-8333-333333333333"

CONFIG = Family(
    "config",
    "配置项：查看、修改、恢复默认、历史、回滚",
    (
        Command(
            "list",
            "有哪些类别；带类别列出配置项",
            "[类别]",
            "context",
            who="everyone",
        ),
        Command("search", "按名称和说明找配置项", "<词>", "压缩", who="everyone"),
        Command(
            "get",
            "看一项的说明、当前值和可选值",
            "<配置名> [group current|user <Person ID>]",
            "context.compact_trigger_tokens",
            who="everyone",
        ),
        Command(
            "set",
            "修改一项",
            "<配置名> <值> [group current|user <Person ID>]",
            "context.compact_trigger_tokens 90000",
            "不写范围就是全局。group current 只对当前群生效，user 只对那个人生效。"
            "开关写 true 或 false。取值范围用 config get 看。",
            changes=True,
        ),
        Command(
            "unset",
            "恢复默认值",
            "<配置名> [group current|user <Person ID>]",
            "context.compact_trigger_tokens",
            changes=True,
        ),
        Command("history", "最近改过什么", "[配置名]", "context.compact_trigger_tokens"),
        Command(
            "rollback",
            "撤回一次修改",
            "<变更编号>",
            "12",
            "编号在修改结果和 config history 里。",
            changes=True,
        ),
    ),
    ("设置", "参数", "开关", "调整"),
)

MODEL = Family(
    "model",
    "模型：配置、思考档位、切换、备用、试连、用量",
    (
        Command("show", "主模型、各用途、备用顺序、最近成功的主备和思考设置", who="everyone"),
        Command("list", "已有配置、协议、思考开关和档位", who="everyone"),
        Command(
            "keys",
            "查密钥状态和私聊填写方法",
            private=True,
            details="只查状态。超管私聊直接提供新值后用 model apply。工具参数不填密钥。",
        ),
        Command(
            "inventory",
            "私聊查看已存和运行中的模型、用途、主备、连接和本人输入编号",
            details=(
                "purposes 列主备与能力，shared_keys 列共享引用，running 列当前选择。"
                "核对自动画图、看图、主聊与插件的搜索、读页和独立连接。"
                "共享配置换密钥影响所有引用方，有排除项时另建配置。保留关闭的功能。"
                "配置保存、加载、试连和实际使用分别核对。"
            ),
            private=True,
            message_only=True,
        ),
        Command(
            "apply",
            "按本人私聊指定的目的地新增模型、换密钥、修改指定用途",
            "<JSON>",
            '{"profiles":{"night":{"base_url":"https://example.org/api/v3/responses","protocol":"responses","model":"example","key":{"line":2},"structured_output_mode":"text_json"}},"routes":{"memory_dream":"night"}}',
            "先查 model inventory，带 revision。共享档案有排除项时另建。"
            "profiles 按名新增，需 protocol、model、base_url 或 preset，只报已知 capabilities。"
            "已有档案可单换 key。只引用本人原文，event 默认原委托，可填本工作补充事件号。"
            "line 从 1 起，after 和 before 取行内片段。补充地址用 destination_event。"
            "connections 按名选，search 对应 Tavily，search.deepseek 对应 DeepSeek。"
            "routes 改主用，fallbacks 填完整备用数组，互不清空。主聊用 use 和 fallback。"
            "不试连。缺项在原工作等本人补充。",
            example_message=(
                "https://example.org/api/v3/responses\n<example-key>\n"
                "请新增 night，型号 example，使用 Responses 和 text_json，只切换记忆做梦。"
            ),
            private=True,
            changes=True,
            message_only=True,
        ),
        Command(
            "inspect",
            "查看运行中配置的参数和协议选项",
            "<配置名>",
            "main",
            "读取目前生效的值。环境变量只显示 env，不显示地址或密钥。",
        ),
        Command("options", "按协议查看可编辑参数、取值和可恢复项", "<配置名>", "main"),
        Command(
            "unset",
            "清除单项覆盖，恢复默认值",
            "<配置名> <参数>",
            "main max_input_tokens",
            "用 model options 查看可清除项。none 是档位值。",
            changes=True,
        ),
        Command(
            "provider",
            "列出供应商或新增模型连接",
            "[新配置名 供应商 模型ID [协议 [地址]]]",
            "local custom local-model chat_completions http://localhost:1234/v1",
            "不传参数列预设。预设地址使用默认密钥名，自填地址不带密钥。"
            "订阅用 model provider <新配置名> subscription <型号> <已登录账户>。",
            private=True,
            changes=True,
        ),
        Command(
            "search",
            "全局联网或单个模型的搜索设置",
            "[show|mode|backend|default|profile] [参数…]",
            "profile main auto native",
            "mode 选 disabled、native、tavily、both 或 auto。"
            "backend 选 model、tavily、deepseek 或 auto。"
            "default 指定配置或 auto。"
            "profile <配置名> <搜索配置名|auto> [bridge|native|both|external|auto] "
            "[deepseek|tavily]。"
            "仅改指定配置可用 profile main auto external deepseek。",
            changes=True,
        ),
        Command(
            "connection",
            "管理独立看图、语音识别和向量连接",
            "[show|add|enable|disable|edit|delete] [类型] [参数…]",
            "add vision main image-model",
            "类型为 vision、asr 或 embedding。add <类型> <已有 API 配置> <型号>。"
            "edit <类型> <参数> <值>。删除连接保留密钥。",
            changes=True,
        ),
        Command(
            "semantic",
            "管理语义接话连接和型号",
            "[show|use|add|edit|delete] [参数…]",
            "show",
            "use <连接名|none>。add <新名> <原名> <请求型号>。"
            "edit <连接名> <request_model|response_model|timeout_seconds> <值>。delete <连接名>。",
            changes=True,
        ),
        Command(
            "account",
            "设置订阅的本地计费周",
            "<账户> <周几> <时间> <时区>",
            "main mon 08:00 Asia/Shanghai",
            "周几用 mon 到 sun。按本地记录重新统计，不改变服务商实际重置时间。",
            changes=True,
            private=True,
        ),
        Command(
            "bind",
            "为订阅配置切换已登录账户",
            "<订阅配置名> <账户>",
            "plan main",
            "私聊用 model plan 查看已登录账户。改聊天主备时先试连。",
            changes=True,
            private=True,
        ),
        Command(
            "rates",
            "设置订阅本地估算费率，可同时换型号",
            "<订阅配置名> auto 或 <输入> <缓存输入> <输出> [型号]",
            "plan 25 1.25 125",
            "单位为每百万 token 的 credits。可为未知价格的型号同时指定费率。"
            "auto 恢复已知费率。只影响后续估算和缺少历史费率的旧记录。",
            changes=True,
            private=True,
        ),
        Command(
            "discover",
            "查询已有连接上可用的模型 ID",
            "<模型配置名> [页码]",
            "deepseek_flash",
            "按当前 API 或订阅查询，服务商列出不代表可调用。用 model add 添加配置。",
        ),
        Command(
            "effort",
            "调整思考程度",
            "[模型配置名] <档位>",
            "high",
            "默认改聊天主模型。档位有 none、minimal、low、medium、high、xhigh、max。"
            "服务商支持的档位各异，部分协议只用预算或开关。思考已关时仅保存档位。",
            changes=True,
        ),
        Command(
            "thinking",
            "打开或关闭思考请求",
            "[模型配置名] on|off",
            "main off",
            "默认改聊天主模型。off 保留档位，省略思考参数，由上游决定行为。"
            "要显式请求不思考，用 on 和 effort none。",
            changes=True,
        ),
        Command(
            "add",
            "沿用已有 API 连接或订阅新增模型配置",
            "<新配置名> <已有配置名> <模型ID> [image_generation]",
            "fast main new-model",
            "沿用连接和参数，不改当前用途。用 model test 试连或 model use 切换。"
            "末尾加 image_generation 建专用画图配置，再用 model route image_generation <配置名>。"
            "用 model provider 新增服务商，model keys 查看私聊填密钥的方法。",
            changes=True,
        ),
        Command(
            "edit",
            "修改一个模型配置的参数",
            "<模型配置名> <参数> <值>",
            "main default_temperature 0.7",
            f"支持{'、'.join(MODEL_PARAMETERS)}。"
            "能力用英文逗号分隔。用 model options 查看协议适用的参数。"
            "修改聊天主备的型号或协议会带工具试连，失败不保存。",
            changes=True,
        ),
        Command(
            "delete",
            "删除未被引用的模型配置",
            "<模型配置名>",
            "unused",
            "先从用途、备用和搜索连接中移除。确认后无法撤回，不删除密钥或退出订阅。",
            changes=True,
            irreversible=True,
        ),
        Command(
            "image",
            "查看画图模型、选择方式和备用顺序",
            details="用 model route image_generation <配置名> [备用…] 指定或用 auto 恢复自动。",
            who="everyone",
        ),
        Command("plan", "ChatGPT 订阅的本周估算和上限", who="everyone"),
        Command(
            "limit",
            "修改订阅的每周额度上限",
            "<账户> <额度|none>",
            "primary 1000",
            "管理员在私聊用 model plan 看账户名。none 取消上限。",
            changes=True,
            private=True,
        ),
        Command(
            "route",
            "其他用途的模型和备用顺序",
            "<用途> <模型配置名或独立连接的模型名> [备用配置名…]",
            "memory_dream deepseek_flash",
            "非聊天用途只保存配置，不发付费请求。image_generation auto 恢复自动。"
            "search <配置名|auto> 改当前聊天模型的联网搜索。"
            "embedding、vision、asr 后写现有独立连接上的模型名，重启生效。"
            "聊天必须用 model use。",
            changes=True,
        ),
        Command("stats", "累计用量，按用途和模型", who="everyone"),
        Command(
            "use",
            "切换主模型",
            "<模型配置名>",
            "deepseek_flash",
            "只能用 model show 里已配置的名称。保存前会带工具真实请求一次，失败就不改。"
            "原来的主模型自动排到备用第一位。",
            changes=True,
        ),
        Command(
            "fallback",
            "设定备用顺序",
            "<模型配置名…>",
            "deepseek_flash gemini_main",
            "按顺序写全部备用模型，写 none 就是不要备用。新加入的会先试连，任何一个失败就不改。",
            changes=True,
        ),
        Command("rollback", "撤回上一次切换，不请求模型", changes=True),
        Command(
            "test",
            "试连一个或多个聊天配置，每项带工具真实请求一次，可能收费，不改配置",
            "<模型配置名…>",
            "deepseek_flash gemini_main",
            "model show 查配置名。多项并行试连，按指定顺序逐项返回。",
            message_only=True,
            ordered=True,
        ),
    ),
    ("模型", "换模型", "主模型", "兜底", "备用", "思考程度", "推理强度", "LLM"),
)

PLUGIN = Family(
    "plugin",
    "插件：列表、批准、启停、诊断、配置",
    (
        Command("list", "已发现的插件和状态", who="everyone"),
        Command("show", "一个插件的状态、权限和诊断", "<插件 ID>", "douyin", who="everyone"),
        Command("discover", "重新扫描插件目录", changes=True, message_only=True),
        Command("observe", "插件提供的运行记录", "<插件 ID> [游标]", "douyin", private=True),
        Command(
            "outbox", "未发出的通知和状态未知的通知", "<插件 ID> [游标]", "douyin", private=True
        ),
        Command(
            "retry",
            "重新排队一条确认未发出的通知",
            "<通知分段编号>",
            "12",
            changes=True,
            private=True,
            message_only=True,
        ),
        Command(
            "approve",
            "批准权限",
            "<插件 ID> <权限…>",
            "douyin network.http",
            "权限名写 plugin show 里 requested_permissions 的原文，写全部要批准的。",
            changes=True,
        ),
        Command("enable", "启用", "<插件 ID>", "douyin", changes=True),
        Command("disable", "停用", "<插件 ID>", "douyin", changes=True),
        Command("configuration", "看插件配置（密钥在部署环境里，这里没有）", "<插件 ID>", "douyin"),
        Command(
            "configure",
            "改插件配置",
            "<插件 ID> <JSON>",
            'douyin {"quality":"high"}',
            "JSON 是完整的新配置，先用 plugin configuration 看现在的值。不能写密钥。",
            changes=True,
        ),
    ),
    ("插件", "扩展"),
)

WORK = Family(
    "work",
    "任务：自己的任务，管理员可看全部、取消、恢复",
    (
        Command(
            "list",
            "自己的任务；管理员看到所有人的",
            "[状态|all] [游标]",
            "running",
            "状态：queued、running、waiting_user、waiting_external、suspended、failed、"
            "completed、cancelled。下一页把 next_cursor 接在最后。",
            who="self",
            private=True,
        ),
        Command("show", "一个任务的详情", "<任务 ID>", _RUN, who="self", private=True),
        Command("cancel", "取消任意任务", "<任务 ID>", _RUN, changes=True, message_only=True),
        Command("resume", "恢复暂停的任务", "<任务 ID>", _RUN, changes=True, message_only=True),
    ),
    ("任务", "取消", "恢复"),
)

GROUP = Family(
    "group",
    "群：查已登记群、平台群列表，启停群，管理本群账号的机器人标记",
    (
        Command(
            "list",
            "本地群目录，含已关闭的群、原生群号、绑定和 Space ID",
            "[群名片段或完整群号或 Space ID]",
            "读书会",
            "同名群按平台和群号核对。用 group <Space ID> enable 恢复已登记群。"
            "实时列表查 group live。",
            private=True,
        ),
        Command(
            "live",
            "查平台账号及其能列出的群",
            "[Presence ID [群名片段或完整群号]]",
            "",
            "省略参数列出各账号及 Presence ID。指定一个账号后才向平台查询。"
            "查到的群不会自动登记或启用。",
            private=True,
        ),
        *(
            Command(
                action,
                summary,
                "[Account ID]",
                details=(
                    "只在当前平台群内操作。省略编号时取本人这条消息实际 @ 的唯一成员，"
                    "不计对助手本身和全体的提及。也可指定 get_members 返回的本群 account_id。"
                    "取消只清本群手动标记，平台识别和全局设置仍然有效。"
                ),
                changes=marked is not None,
                message_only=True,
            )
            for action, (marked, summary) in GROUP_BOT_ACTIONS.items()
        ),
        Command(
            "enable",
            "启用一个群",
            "<current|Space ID>",
            "current",
            "current 是当前群。私聊用 group list 查 Space ID。",
            changes=True,
            target_first=True,
        ),
        Command(
            "disable",
            "停用一个群，停用后不再回应",
            "<current|Space ID>",
            "current",
            "current 是当前群。停用后 Yuki 在群里连这一次也不再回话；"
            "要由管理员在群里发 /ai on，或在私聊里用 Space ID 启用。",
            changes=True,
            target_first=True,
        ),
    ),
    ("群聊", "关群", "开群", "机器人标记"),
    (("bot", "、".join(f"group {name}" for name in GROUP_BOT_ACTIONS)),),
)

PERSON = Family(
    "person",
    "人物：查看、新建、改名、停用、合并、管理员资格、删除数据",
    (
        Command("list", "所有人物", "[游标]", private=True),
        Command(
            "show",
            "自己或某人的资料和账号",
            "[Person ID]",
            _UUID,
            who="self",
            private=True,
        ),
        Command("create", "新建人物", "[名称]", "新朋友", changes=True, message_only=True),
        Command("rename", "改名", "<Person ID> <新名称>", f"{_UUID} 小明", changes=True),
        Command("enable", "启用", "<Person ID>", _UUID, changes=True),
        Command("disable", "停用，停用后不再回应这个人", "<Person ID>", _UUID, changes=True),
        Command("revoke", "取消管理员资格", "<Person ID>", _UUID, changes=True),
        Command(
            "grant",
            "授予管理员资格",
            "<Person ID>",
            _UUID,
            changes=True,
            irreversible=True,
        ),
        Command(
            "merge",
            "把前一个人物并入后一个",
            "<Person ID> <目标 Person ID>",
            f"{_UUID} {_OTHER}",
            changes=True,
            irreversible=True,
        ),
        Command(
            "forget",
            "删除自己的全部数据；管理员可指定一个人",
            "[Person ID]",
            _UUID,
            "不写编号就是删除自己的：记忆、资料、偏好、任务和可归属的聊天消息。",
            who="self",
            changes=True,
            irreversible=True,
        ),
    ),
    ("用户", "管理员", "权限", "删除数据"),
)

BINDING = Family(
    "binding",
    "平台账号：看自己的绑定，管理员可绑定、停用、转移",
    (
        Command(
            "list",
            "自己的账号；管理员看到所有人的，可指定一个人",
            "[Person ID|all] [游标]",
            "",
            who="self",
            private=True,
        ),
        Command("show", "一条绑定", "<Binding ID>", _UUID, who="self", private=True),
        Command(
            "attach",
            "给人物绑定账号",
            "<Person ID> <平台> <账号> [名称]",
            f"{_UUID} telegram 10001",
            changes=True,
        ),
        Command("enable", "启用", "<Binding ID>", _UUID, changes=True),
        Command("disable", "停用", "<Binding ID>", _UUID, changes=True),
        Command("unbind", "解除绑定，历史仍归原人物", "<Binding ID>", _UUID, changes=True),
        Command(
            "transfer",
            "把账号转给另一个人物",
            "<Binding ID> <Person ID>",
            f"{_UUID} {_OTHER}",
            changes=True,
            irreversible=True,
        ),
    ),
    ("账号", "绑定", "QQ", "Telegram"),
)

PRESENCE = Family(
    "presence",
    "Yuki 自己的平台账号：登记、启停、是否收消息",
    (
        Command("list", "所有登记过的账号", "[游标]", private=True),
        Command("show", "一个账号", "<Presence ID>", _UUID, private=True),
        Command(
            "register",
            "登记账号",
            "<平台> <账号> [Assignment ID 版本]",
            "telegram 10002",
            changes=True,
        ),
        Command("unregister", "结束归属", "<Presence ID>", _UUID, changes=True),
        Command("enable", "启用", "<Presence ID>", _UUID, changes=True),
        Command("disable", "暂停使用", "<Presence ID>", _UUID, changes=True),
        Command("ingest-enable", "接收消息", "<Presence ID>", _UUID, changes=True),
        Command("ingest-disable", "不接收消息", "<Presence ID>", _UUID, changes=True),
        Command(
            "transfer",
            "把账号转给一个人物",
            "<Presence ID> <Person ID>",
            f"{_UUID} {_OTHER}",
            changes=True,
            irreversible=True,
        ),
    ),
    ("自己的账号", "机器人账号", "收消息"),
)

_OWN_MEMORY = "管理员可在命令名后加 user <Person ID> 操作别人的。"
MEMORY = Family(
    "memory",
    "记忆：查找、改正、作废、恢复、合并、索引、整理",
    (
        Command(
            "list",
            "今天记了什么，按写入时间从新到旧",
            "[all|user <Person ID>] [YYYY-MM-DD] [before <记忆 ID>]",
            "2026-12-27",
            "只在私聊里查看，默认只列自己的记忆。管理员可加 all 查全部人物、群和自己的记忆，"
            "或用 user 指定某人。日期取写入当天，和原消息的日期可能不同。",
            who="self",
            private=True,
        ),
        Command(
            "add", "记下一条", "<内容>", "喜欢喝茶", _OWN_MEMORY, "self", True, message_only=True
        ),
        Command(
            "update",
            "改写内容",
            "<记忆 ID> <内容>",
            "12 喜欢喝咖啡",
            "",
            "self",
            True,
            message_only=True,
        ),
        Command(
            "correct",
            "改正，保留原条历史",
            "<记忆 ID> <内容>",
            "12 住在海边",
            "",
            "self",
            True,
            message_only=True,
        ),
        Command(
            "invalidate",
            "作废，仍可恢复",
            "<记忆 ID> [原因]",
            "12",
            "",
            "self",
            True,
            message_only=True,
        ),
        Command("restore", "恢复作废的", "<记忆 ID>", "12", "", "self", True, message_only=True),
        Command("delete", "删除一条", "<记忆 ID>", "12", "", "self", True, message_only=True),
        Command("show", "一条的内容和状态", "<记忆 ID>", "12", "", "self", False, True),
        Command("explain", "为什么记下", "<记忆 ID>", "12", "", "self", False, True),
        Command("evidence", "依据哪些消息", "<记忆 ID>", "12", "", "self", False, True),
        Command("history", "一条的变化", "<记忆 ID>", "12", "", "self", False, True),
        Command(
            "conflicts", "互相矛盾的", "[user <Person ID>]", "", _OWN_MEMORY, "self", False, True
        ),
        Command(
            "search",
            "在某人或某群的记忆里找",
            "<person|group> <ID> <词>",
            f"person {_UUID} 喝茶",
            private=True,
        ),
        Command(
            "merge", "合并两条", "<来源 ID> <目标 ID>", "12 13", changes=True, message_only=True
        ),
        Command(
            "resolve",
            "解决矛盾，保留第一条",
            "<保留 ID> <作废 ID…>",
            "12 13",
            changes=True,
            message_only=True,
        ),
        Command(
            "profile show",
            "查看人物画像",
            "[user <Person ID>] <private|public>",
            "private",
            _OWN_MEMORY,
            who="self",
            private=True,
        ),
        Command(
            "profile history",
            "画像变化历史",
            "[user <Person ID>] <private|public> [此前版本号]",
            "private",
            _OWN_MEMORY,
            who="self",
            private=True,
        ),
        Command(
            "profile diff",
            "比较两个版本",
            "[user <Person ID>] <private|public> <旧版本> <新版本>",
            "private 1 2",
            _OWN_MEMORY,
            who="self",
            private=True,
        ),
        Command(
            "profile rollback",
            "恢复旧版本并锁定",
            "[user <Person ID>] <private|public> <版本>",
            "private 1",
            "只恢复证据仍然有效的条目。" + _OWN_MEMORY,
            who="self",
            changes=True,
            private=True,
        ),
        Command(
            "profile lock",
            "锁定画像",
            "[user <Person ID>] <private|public>",
            "private",
            _OWN_MEMORY,
            who="self",
            changes=True,
            private=True,
        ),
        Command(
            "profile unlock",
            "交还夜间整理",
            "[user <Person ID>] <private|public>",
            "private",
            _OWN_MEMORY,
            who="self",
            changes=True,
            private=True,
        ),
        Command(
            "resident status",
            "常驻记忆状态",
            "[user <Person ID>]",
            "",
            _OWN_MEMORY,
            who="self",
            private=True,
        ),
        Command(
            "episodes status",
            "经历目录状态",
            "[user <Person ID>]",
            "",
            _OWN_MEMORY,
            who="self",
            private=True,
        ),
        Command("doctor", "一致性检查", who="everyone"),
        Command("index status", "全文索引是否完整", who="everyone"),
        Command("index rebuild", "重建全文索引", changes=True, message_only=True),
        Command("embedding status", "向量覆盖和排队", who="everyone"),
        Command("embedding doctor", "向量服务试连"),
        Command("embedding retry", "重试失败的", changes=True, message_only=True),
        Command("embedding rebuild", "全部重新排队，会产生费用", changes=True, message_only=True),
        Command("embedding purge-old", "清理旧向量", changes=True, message_only=True),
        Command("maintenance status", "维护是否在运行", who="everyone"),
        Command("maintenance run", "立即维护一次", changes=True, message_only=True),
        Command(
            "self-reflection status",
            "查周期和原批次进度，默认最近一次人工周期",
            "[周期编号] [页码]",
            "",
        ),
        Command("self-reflection run", "立即整理一次，会产生费用", changes=True, message_only=True),
        Command(
            "self-reflection retry",
            "让失败批次恢复等待",
            "<批次>",
            "12",
            changes=True,
            message_only=True,
        ),
        Command("dream list", "所有整理任务"),
        Command("dream status", "一次任务的进度", "<任务 ID>", _RUN),
        Command("dream show", "处理了哪些记忆", "<任务 ID> [页码]", _RUN),
        Command("dream plan", "只做计划，不写记忆", changes=True, message_only=True),
        Command(
            "dream preview",
            "预览一组的改写，会产生费用",
            "<任务 ID> <组号>",
            f"{_RUN} 1",
            changes=True,
            private=True,
            message_only=True,
        ),
        Command(
            "dream start", "开始，会产生费用", "<任务 ID>", _RUN, changes=True, message_only=True
        ),
        Command("dream cancel", "取消", "<任务 ID>", _RUN, changes=True, message_only=True),
        Command(
            "dream resume", "继续已取消的任务", "<任务 ID>", _RUN, changes=True, message_only=True
        ),
        Command(
            "dream retry",
            "补跑失败或因预算延后的组",
            "<任务 ID>",
            _RUN,
            changes=True,
            message_only=True,
        ),
        Command(
            "dream rollback",
            "撤回一次任务或一步",
            "<run|operation> <ID>",
            f"run {_RUN}",
            changes=True,
            message_only=True,
        ),
    ),
    ("记忆", "忘记", "记错", "梦"),
    (
        ("profile", "人物画像"),
        ("index", "全文索引"),
        ("embedding", "向量索引"),
        ("maintenance", "过期维护"),
        ("self-reflection", "日常整理"),
        ("dream", "夜间合并旧记忆"),
    ),
)

PREFERENCE = Family(
    "preference",
    "交互偏好：怎么称呼、怎么说话",
    (
        Command("list", "自己的偏好", "[user <Person ID>]", "", _OWN_MEMORY, "self", False, True),
        Command(
            "set",
            "设置一项",
            "<键> <值>",
            "language 中文",
            _OWN_MEMORY,
            "self",
            True,
            message_only=True,
        ),
        Command(
            "delete", "删除一项", "<键>", "language", _OWN_MEMORY, "self", True, message_only=True
        ),
    ),
    ("偏好", "称呼", "语气"),
)

PLATFORM = Family(
    "platform",
    "平台接入和连接状态",
    (
        Command("list", "各平台是否启用、在线", who="everyone"),
        Command("show", "查看接入配置，不含密钥", "<平台>", "feishu", private=True),
        Command("enable", "启用已配好的接入", "<平台>", "telegram", changes=True),
        Command("disable", "停用接入", "<平台>", "telegram", changes=True),
        Command(
            "set",
            "修改非密钥设置",
            "<平台> <设置名> <值>",
            "qq_official sandbox true",
            "用 platform show 看可用的设置名。密钥在桌面端配置。",
            changes=True,
            private=True,
        ),
    ),
    ("平台", "连接", "飞书", "Telegram", "QQ"),
)

OPERATION = Family(
    "operation",
    "查操作回执，重试或取消整理任务",
    (
        Command("show", "按编号查回执", "<操作 ID>", _RUN),
        Command(
            "retry",
            "只重试 Dream 失败的组，会产生费用",
            "<操作 ID>",
            f"dream:{_RUN}",
            "操作编号见 operation show。普通管理回执没有可重放的任务。",
            changes=True,
            message_only=True,
        ),
        Command(
            "cancel",
            "取消待处理或运行中的 Dream",
            "<操作 ID>",
            f"dream:{_RUN}",
            "已完成的组保持原结果。",
            changes=True,
            message_only=True,
        ),
    ),
    ("回执",),
)

SECRET = Family(
    "secret",
    "本人的命令密钥",
    (
        Command("list", "只列名称和最近使用时间", who="self", private=True),
        Command(
            "delete",
            "删除本人密钥",
            "<名称>",
            "DEMO_TOKEN",
            who="self",
            private=True,
            changes=True,
            message_only=True,
        ),
    ),
    ("密钥", "令牌", "环境变量"),
)

FAMILIES: tuple[Family, ...] = (
    SECRET,
    CONFIG,
    MODEL,
    PLUGIN,
    WORK,
    GROUP,
    PERSON,
    BINDING,
    PRESENCE,
    MEMORY,
    PREFERENCE,
    PLATFORM,
    OPERATION,
    *OPS_FAMILIES,
    *PERSONAL_FAMILIES,
    SKILL,
)

LEGEND = "无标记：所有人可用。° 只能看或改自己的，别人的要管理员。* 只限管理员。"
_MARK: dict[Who, str] = {"everyone": "", "self": "°", "superuser": "*"}


def family(name: str) -> Family | None:
    return next((item for item in FAMILIES if item.name == name), None)


def mark(command: Command) -> str:
    return (command.name or "（只写领域名）") + _MARK[command.who]


def near(word: str, names: tuple[str, ...]) -> tuple[str, ...]:
    """The closest registered names, best first; empty when nothing resembles the word."""
    return tuple(get_close_matches(word, names, n=5))


def written(owner: Family, command: Command, argument: str) -> str:
    """The command line as it is typed."""
    middle = (argument, command.name) if command.target_first else (command.name, argument)
    return " ".join(part for part in (owner.name, *middle) if part)


def usage(owner: Family, command: Command, *, prefix: str = "") -> str:
    return f"用法：{prefix}{written(owner, command, command.arguments)}"


@dataclass(frozen=True, slots=True)
class Parsed:
    family: Family
    command: Command
    argument: str

    def check_audience(self, *, group: bool) -> None:
        if group and self.command.private:
            name = written(self.family, self.command, "")
            raise CommandRefused(
                "private_chat_required", f"“{name}”的结果含私人内容，只在私聊里返回。"
            )


def parse(line: str) -> Parsed:
    """The registered command a line names, or a refusal that shows only what is close."""
    words = line.split(maxsplit=1)
    if not words:
        raise CommandRefused("unknown_command", "没有写命令。用 help 看有哪些领域。")
    name = words[0].casefold()
    rest = words[1].strip() if len(words) > 1 else ""
    owner = family(name)
    if owner is None:
        close = near(name, tuple(item.name for item in FAMILIES))
        raise CommandRefused(
            "unknown_command",
            f"没有“{words[0][:40]}”这个领域。"
            + (f"最接近的是：{'、'.join(close)}。" if close else "")
            + "工具里直接写 /ai admin 后的命令。用 search <词> 查找或用 help 看目录。",
        )
    parts = rest.split()
    if (
        len(parts) == 2
        and owner.command(parts[0].casefold()) is None
        and (action := owner.command(parts[1].casefold()))
        and action.target_first
    ):
        return Parsed(owner, action, parts[0])
    for size in (2, 1):
        command = owner.command(" ".join(parts[:size]).casefold()) if len(parts) >= size else None
        if command is not None and not command.target_first:
            # Cut the matched words off the original text; the argument keeps its spacing.
            fields = rest.split(maxsplit=size)
            return Parsed(owner, command, fields[size] if len(fields) > size else "")
    # The original short form "operation <id>" is printed on existing receipts.
    if (len(owner.commands) == 1 or owner is OPERATION) and rest:
        return Parsed(owner, owner.commands[0], rest)
    if not rest and (listed := owner.command("") or owner.command("list")) is not None:
        return Parsed(owner, listed, "")
    names = tuple(item.name for item in owner.commands if item.name)
    typed = " ".join(parts[:2]).casefold()
    whole = owner.command("")
    if whole is not None and whole.arguments and not near(parts[0].casefold(), names):
        return Parsed(owner, whole, rest)
    grouped = tuple(item for item in names if parts and item.split()[0] == parts[0].casefold())
    close = grouped or (near(parts[0].casefold(), names) if parts else ()) or near(typed, names)
    raise CommandRefused(
        "unknown_command",
        (f"{owner.name} 没有“{typed[:40]}”。" if typed else f"{owner.name} 后面要写操作。")
        + (
            "最接近的是：" + "、".join(f"{owner.name} {item}" for item in close[:10]) + "。"
            if close
            else f"用 help {owner.name} 看全部操作，或用 search <词> 按意思找。"
        ),
    )


def directory() -> str:
    """Help layer 1: every family, one line each."""
    return "\n".join(
        (
            *(f"{item.name}：{item.summary}" for item in FAMILIES),
            "help <领域>：看该领域的命令。search <词>：按意思找手册、命令和配置。",
            "manual：功能手册目录。",
        )
    )


def family_help(owner: Family) -> str:
    """Help layer 2: the family's commands, one line each, long groups folded."""
    groups = dict(owner.groups)
    lines = [owner.summary]
    shown: set[str] = set()
    for command in owner.commands:
        first = command.name.partition(" ")[0]
        if not first:
            # With no action word, the family page is also the command's own help.
            lines.append(command_help(owner, command))
        elif first not in groups:
            lines.append(f"{mark(command)}：{command.summary}")
        elif first not in shown:
            shown.add(first)
            lines.append(f"{first} …：{groups[first]}，help {owner.name} {first}")
    return "\n".join((*lines, LEGEND, f"help {owner.name} <命令>：看参数和例子"))


def group_help(owner: Family, group: str) -> str:
    return "\n".join(
        (
            f"{owner.name} {group}：{dict(owner.groups)[group]}",
            *(
                f"{mark(command)}：{command.summary}"
                for command in owner.commands
                if command.name.partition(" ")[0] == group
            ),
            LEGEND,
        )
    )


def command_help(owner: Family, command: Command) -> str:
    """Help layer 3: arguments, choices and one example of one command."""
    lines = [
        f"{written(owner, command, '')}：{command.summary}",
        usage(owner, command),
    ]
    if command.example_message:
        lines.append(f"本人消息示例：\n{command.example_message}")
    lines.append(f"例子：{written(owner, command, command.example)}")
    if command.details:
        lines.append(command.details)
    lines.append(f"谁能用：{WHO_MAY[command.who]}；{'会修改' if command.changes else '只读'}")
    if command.private:
        lines.append("结果含私人内容，只在私聊里返回。")
    if command.irreversible:
        lines.append("不能撤回：第一次只说明影响，本人在下一条消息里确认后才执行。")
    elif command.message_only:
        lines.append("需本人当轮发消息要求，定时任务不能执行。")
    return "\n".join(lines)


def help_text(argument: str) -> str:
    """``help``, ``help <family>`` and ``help <family> <command>``."""
    words = argument.split()
    if not words:
        return directory()
    owner = family(words[0].casefold())
    if owner is None or len(words) == 1:
        if owner is None:
            parse(words[0])
        assert owner is not None
        if len(owner.commands) == 1:
            return command_help(owner, owner.commands[0])
        return family_help(owner)
    name = " ".join(words[1:3]).casefold()
    command = owner.command(name) or owner.command(words[1].casefold())
    if command is not None:
        return command_help(owner, command)
    if words[1].casefold() in dict(owner.groups):
        return group_help(owner, words[1].casefold())
    return command_help(owner, parse(" ".join(words)).command)


__all__ = [
    "FAMILIES",
    "LEGEND",
    "WHO_MAY",
    "Command",
    "CommandRefused",
    "Family",
    "Parsed",
    "UsageProblem",
    "command_help",
    "directory",
    "family",
    "family_help",
    "group_help",
    "help_text",
    "mark",
    "near",
    "parse",
    "usage",
    "written",
]
