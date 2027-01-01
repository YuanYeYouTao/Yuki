---
name: chat
kind: feature
summary: 聊天：私聊和群聊里什么时候会回、怎样叫她、为什么有时不回。
keywords: 聊天, 私聊, 群聊, 怎么叫你, 艾特, @, 不回我, 没反应, 不理我, 为什么不说话, 触发, 唤起, chat, mention, 消息太长, 发不出去
---
## 做什么

私聊默认开放。在已启用的群里，可以这样叫她。

- @ 她。
- 引用她的消息。
- 消息里直接叫她的名字或别名。
- 以 `/ai` 或设好的前缀开头。

其他群消息是否接话取决于群设置和语义参与开关，见[群里主动接话](group-participation.md)。

## 怎么说

直接说就行，不用固定格式。她忙的时候也可以插话，补充要求或改主意都行。QQ 私聊（用 SnowLuma 接的）和 Telegram 里，她在忙时会显示“正在输入”。

## 谁能用

所有人。群的首次启用方式因平台而异，关闭后由超级管理员恢复。私聊默认开放。

## 为什么没回

- 群没有启用，见[群管理](groups.md)。
- 她看完觉得不需要回。不是每句都会接。
- 说得太快。默认每人每分钟 10 条、每群每分钟 30 条。群里普通聊天超限时不再逐条回复。私聊和一般命令仍会提示稍后再试。
- 新发正文默认上限为 4000 字。引用的原文不占这个额度，超过上限的正文可以改成文件发。
- 前一件事还在处理，这条在排队。

## 限制

其他机器人发的消息不处理。

## 相关设置

超级管理员可以直接请 Yuki 调整这些设置，无需重启。

- `/ai admin config list rate_limit` 查看限流设置。个人上限用 `rate_limit.per_user_per_minute`，每群用 `rate_limit.per_group_per_minute`。改动后仍按最近一分钟的实际请求数计算。
- `conversation.max_input_characters` 设置单条聊天正文的字符上限。新消息按新值判断。
- `conversation.observe_enabled_groups` 控制是否记录已启用群里没有触发回复的普通消息。关闭后仍处理直接请求，原有聊天记录保留。
- `conversation.onebot_reconnect_catchup_max_age_seconds` 控制 QQ 重连后最多向前补收多少秒内的漏接消息。设为 0 关闭补收。
- `conversation.effect_gate_timeout_seconds` 设置同一会话的操作相互等待的最长秒数。新命令、发送和切换会话时使用。
- `conversation.ai_prefix` 设置额外的聊天触发前缀。`conversation.bot_aliases` 设置用英文逗号隔开的别名，不改角色名。
- 名字和别名见[名字和性格](character.md)。
