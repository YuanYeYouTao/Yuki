---
name: qq-snowluma
kind: feature
summary: QQ（SnowLuma）：用普通 QQ 号接入，扫码登录、掉线和重连怎么办。
keywords: QQ, 登录 QQ, 扫码, 掉线, QQ 离线, 重新登录, onebot, 小号, snowluma, qq 网关, qq.login_credentials
---
## 做什么

用一个普通 QQ 号当她的账号，私聊、群聊、图片、文件、表情、引用、撤回都支持。需要自备 SnowLuma 镜像。

## 怎么接

1. 在部署目录运行 `sh deploy/snowluma.sh <镜像>`。
2. 在 Yuki Desktop 的电脑窗口选“QQ 登入”，扫码。

启停和查看也用这个脚本：后面写 start、stop、restart、status、logs 或 disable。

## 怎么说

- “QQ 掉线了吗？”
- 掉线后重新扫码的画面在桌面端“QQ 登入”里。

## 谁能用

只限超级管理员。

## 限制

- 用个人号登录有被平台限制的风险，请自己判断。
- 重连后会尝试补收已启用的群和最近 50 个已知私聊，每个目标向网关请求最近 20 条。私聊不用等群路由检查完成。补收范围默认最多一小时，可用 `conversation.onebot_reconnect_catchup_max_age_seconds` 调整，设为 0 即关闭。
- 新私聊、网关历史缺页、已过期的附件可能补不到。新消息也可能比断线期间的旧消息先到。
- 网关默认最多用 4 GB 内存，部署者可以用 `SNOWLUMA_MEMORY_LIMIT` 调整。
- 在服务器上检查：`yuki gateway doctor --provider snowluma`，只读，不发消息。
