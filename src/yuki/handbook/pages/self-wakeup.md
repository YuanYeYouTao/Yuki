---
name: self-wakeup
kind: feature
summary: 定时醒来和在意清单：她没人找时也会按节奏醒一次，看看自己惦记的事，有话才说。
keywords: 主动找我, 自己醒来, 惦记, 在意的事, 挂念, 关心我, 主动私聊, 自主唤醒, 心跳, concerns, concerns.md, heartbeat, proactive, conversation.self_wakeup_interval_seconds
---
## 做什么

打开以后，她每隔一段时间自己醒一次，看看惦记的事有没有进展。有值得说的才发消息，没有就安静结束。

她惦记的事写在自己电脑的 `/workspace/notes/concerns.md`，由她自己增删，比如“主人在等快递”“周五前要确认场地”。

## 怎么说

- “帮我惦记着这件事，有消息告诉我。”她会写进清单。
- “你现在惦记着什么？”
- “这件事过去了，不用再想。”

## 怎么打开

默认关闭。超级管理员设一个间隔秒数，例如每三小时一次：

`/ai admin config set conversation.self_wakeup_interval_seconds 10800`

设成 0 就是关。`conversation.proactive_wakeup_enabled` 和 `conversation.autonomous_enabled` 也要开着，两项默认都开。

## 谁能用

她只在超级管理员的私聊里醒。那位管理员要设过主动消息入口，并且没有暂停。

## 限制

- 每醒一次都用一次模型，有费用。
- 错过的时间不补。
- 清单是一个普通文件，没人提过要惦记的事时，它可能还不存在。
- 要准点做的事，用[定时安排](schedules.md)，不要靠它。
