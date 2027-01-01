---
name: telegram
kind: feature
summary: Telegram：用 BotFather 的机器人接入，群里收不到消息时要改哪里。
keywords: telegram, tg, 电报, botfather, token, 隐私模式, privacy mode, 群里没反应, setprivacy
---
## 做什么

用 Telegram 机器人接入，私聊和群聊都行，支持图片、视频、文件、贴纸、引用和撤回。

## 怎么接

1. 在 Telegram 找 BotFather 建一个机器人，拿到 token。
2. 填进 Yuki Desktop 的平台设置，保存就生效。

## 怎么说

- “我把你拉进了 Telegram 群，怎么没反应？”先看下面的限制。

## 谁能用

配置只限超级管理员。

## 限制

- 机器人默认开着隐私模式，群里只收得到点名它的消息。想让她看到全部群消息，在 BotFather 里关掉隐私模式，再把她移出群、重新拉进来。
- 机器人设过 webhook 的要先删掉，她用的是长轮询。
- 机器人不能主动找没跟它说过话的人，要对方先发一条。
- 首次收到可处理的群消息并确认机器人成员身份后启用。已关闭的群见[群管理](groups.md)。
