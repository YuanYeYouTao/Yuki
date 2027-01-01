---
name: memory
kind: feature
summary: 长期记忆：让她记住、想起、改正或删掉关于你和群里的事。
keywords: 记忆, 记住, 记得吗, 忘了, 你记得我什么, 改一下记忆, 记错了, 删记忆, 长期记忆, memory, save_memory, edit_memory, search_memory, /ai memory
---
## 做什么

她会记住人物的事实、偏好，和一起做过的事。别人讲你的事，她只当是听来的。她也有关于自己的记忆，比如喜好和原则。

## 怎么说

- “记住，我对花生过敏。”明确要求记的，优先级最高。
- “你还记得我们上次去哪儿吗？”
- “你记错了，我是周三休息。”
- “你都记得我什么？”

## 用命令管理

- 在私聊里用 `/ai memory list` 看列表。按编号查正文、证据或历史也只在私聊返回。
- 用 `/ai memory add <内容>` 加一条。在群里修改记忆时，回执不会重复旧内容。
- 改和删：`/ai memory update|delete|correct|invalidate|restore <ID>`。改内容的要在后面写新内容。
- 看来历：`/ai memory show|explain|evidence|history <ID>`。
- 看互相矛盾的：`/ai memory conflicts`。

桌面端的记忆页也能查看、纠正和撤回。

## 谁能用

用命令只能管关于自己的。群的共同事实，直接跟她说就行，让她记、改或作废。别人的只有超级管理员能用命令管，见[记忆管理](memory-admin.md)。

## 限制

- 刚记住的当时就能搜到。但出现在她“随时记得”的那部分，要等当晚整理完。
- 撤回的记忆不再使用，但修改历史还留着。要彻底删除，用[忘掉我](forget-me.md)。
- 和你同群的人能通过她问到关于你的事，见[忘掉我](forget-me.md)里的隐私一节。

## 相关

- 超级管理员可以让 Yuki 调整 `memory.self_enabled`，控制模型在已有权限内搜索和写入自己的记忆。开关在线生效，关闭会保留旧记录。夜间整理和自省各有自己的开关。
- 工具：`save_memory`、`edit_memory`、`search_memory`。
- 每晚的整理见[夜间整理](memory-nightly.md)。原理见[记忆怎样运转](arch-memory.md)。
