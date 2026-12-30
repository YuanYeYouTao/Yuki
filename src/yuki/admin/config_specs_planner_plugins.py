"""Conversation Runtime and plugin host runtime configuration declarations."""

from __future__ import annotations

from yuki.admin.config_spec_helpers import _G, _GG, _GGU, _field, _spec
from yuki.admin.models import ConfigApplyMode, ConfigSpec


def planner_plugin_config_specs() -> tuple[ConfigSpec, ...]:
    """Return reviewed conversation, reply-sequence, and plugin host settings."""

    return (
        _spec(
            "reply.hard_max_messages",
            "回复消息硬上限",
            "按行分条时一次发送最多合成的消息数；超过单条字符上限的长文仍按长度继续分条。",
            aliases=("单轮发送硬上限", "单轮消息上限"),
            value_type="integer",
            scopes=_GGU,
            getter=_field("reply_hard_max_messages"),
            settings_fields=("reply_hard_max_messages",),
            category="reply",
        ),
        _spec(
            "conversation.auto_reply_enabled",
            "自动接话",
            "允许新的群聊开放接话、持续接话和语义邀请；原 Work、明确呼叫与定时安排不受此开关影响。",
            value_type="boolean",
            scopes=_GG,
            getter=_field("conversation_auto_reply_enabled"),
            settings_fields=("conversation_auto_reply_enabled",),
            category="conversation",
        ),
        _spec(
            "conversation.proactive_wakeup_enabled",
            "主动唤醒",
            "允许 SELF 新的无消息苏醒；原 run、Work 和定时安排不受此开关影响。",
            value_type="boolean",
            scopes=_GG,
            getter=_field("conversation_proactive_wakeup_enabled"),
            settings_fields=("conversation_proactive_wakeup_enabled",),
            category="conversation",
        ),
        _spec(
            "conversation.self_wakeup_interval_seconds",
            "SELF 定时唤醒间隔（秒）",
            "按这个节奏让 SELF 在每位超级管理员已设主动路由的私聊里醒一次，与其他自主唤醒同一条"
            "执行链；0 关闭。同样受 SELF 总开关与主动唤醒开关约束，不看群热度和语义参与开关。",
            value_type="number",
            scopes=_G,
            getter=_field("conversation_self_wakeup_interval_seconds"),
            settings_fields=("conversation_self_wakeup_interval_seconds",),
            category="conversation",
        ),
        _spec(
            "conversation.autonomous_enabled",
            "群聊自主参与",
            "SELF 新机会总开关；须同时满足 Space 自主资格。普通原 Work 与定时安排保持原路径。",
            value_type="boolean",
            scopes=_GG,
            getter=_field("conversation_autonomous_enabled"),
            settings_fields=("conversation_autonomous_enabled",),
            category="conversation",
        ),
        _spec(
            "conversation.semantic_participation_enabled",
            "语义参与控制器",
            "开启 Jev 语义参与。关闭后停止群自主提议，开放群仍按普通接话设置处理。",
            value_type="boolean",
            scopes=_GG,
            getter=_field("conversation_semantic_participation_enabled"),
            settings_fields=("conversation_semantic_participation_enabled",),
            category="conversation",
        ),
        _spec(
            "conversation.autonomous_debounce_seconds",
            "群聊接话去抖",
            "合并尚未开始的开放群聊与续聊机会；原 Work 输入与明确邀请即时尝试。",
            value_type="number",
            scopes=_GG,
            getter=_field("conversation_autonomous_debounce_seconds"),
            settings_fields=("conversation_autonomous_debounce_seconds",),
            category="conversation",
        ),
        _spec(
            "conversation.interrupt_autonomous_on_new_message",
            "新消息中断自主轮次",
            "群内新消息是否中断旧的自主轮次和未发送回复。",
            value_type="boolean",
            scopes=_GG,
            getter=_field("conversation_interrupt_autonomous_on_new_message"),
            settings_fields=("conversation_interrupt_autonomous_on_new_message",),
            category="conversation",
        ),
        _spec(
            "plugins.hook_timeout_seconds",
            "插件 Hook 超时",
            "插件事件 Hook 的默认超时秒数。已声明独立超时的 Hook 沿用自己的设置。",
            value_type="number",
            scopes=_G,
            live_settings=True,
            getter=_field("plugin_hook_timeout_seconds"),
            settings_fields=("plugin_hook_timeout_seconds",),
            category="plugins",
        ),
        _spec(
            "plugins.enabled",
            "外部插件系统",
            "重启后是否发现和启动已批准的本地插件。",
            value_type="boolean",
            scopes=_G,
            mode=ConfigApplyMode.RESTART_REQUIRED,
            getter=_field("plugin_system_enabled"),
            settings_fields=("plugin_system_enabled",),
            category="plugins",
        ),
        _spec(
            "plugins.directory",
            "插件目录",
            "重启后扫描的本地可信插件目录。",
            value_type="string",
            scopes=_G,
            mode=ConfigApplyMode.RESTART_REQUIRED,
            getter=lambda settings: str(settings.plugin_directory),
            settings_fields=("plugin_directory",),
            category="plugins",
        ),
    )
