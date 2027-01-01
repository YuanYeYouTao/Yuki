---
name: platforms
kind: feature
summary: 聊天平台：她能接 QQ、Telegram、飞书和桌面端，各自支持什么、在哪里配置。
keywords: 平台, 接入, 支持哪些平台, 微信, wechat, discord, 接 QQ, 机器人平台, 渠道, 掉线, 连不上, platform, lark, onebot.access_token
---
## 做什么

一个 Yuki 可以同时接几个平台，记忆和任务共用。目前支持：

- QQ，两种接法：[SnowLuma](qq-snowluma.md) 用普通 QQ 号，功能最全；[QQ 官方 Bot](qq-official.md) 用官方机器人，限制多。
- [Telegram](telegram.md)。
- [飞书和 Lark](feishu.md)。
- [Yuki Desktop](desktop-app.md) 桌面端，以及支持 ACP 的[编辑器](acp-client.md)。

没有微信、Discord 等其他平台。

## 怎么说

- “你现在连着哪些平台？”发 `/ai admin platform list` 查连接状态，不显示账号。
- “我在 Telegram 上也能找你吗？”能不能要看部署者接没接，接了就去那边关联账号，见[关联账号](account-link.md)。

## 在哪里配置

Telegram、飞书和 QQ 官方 Bot 的凭据在 Yuki Desktop 的平台设置里填，保存就生效。也可以在服务器运行 `yuki setup`。凭据只写不读，填完看不到原文。

也可以用聊天命令管理已配置的接入：

- 私聊用 `/ai admin platform show feishu` 看飞书接入参数，用 `/ai admin platform set feishu app_id <应用编号>` 改应用编号。不能通过聊天填写密钥。
- `/ai admin platform enable telegram` 和 `/ai admin platform disable telegram` 启用或停用 Telegram。看回执确认是否需要重启。停用当前入口后，可能收不到回复。

## 谁能用

所有人都能查现在连着哪些平台。配置平台只限超级管理员。

## 限制

- 同一个 QQ 号只能有一条连接，重复的会被拒绝。
- 各平台能发的东西不同，她会按平台能力调整。做不到时会直说。
- 各平台如何首次启用、查群和重新打开已关闭的群，见[群管理](groups.md)。
