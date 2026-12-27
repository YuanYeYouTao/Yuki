---
name: settings
kind: feature
summary: 设置：查看和修改她的运行设置，全局、单个群或单个人，改错了怎么退回。
keywords: 设置, 配置, 参数, 改设置, 在哪里改设置, 配置入口, 怎么关掉, 怎么打开, 开关, 恢复默认, 撤销修改, 重启生效, config, settings, /ai admin config
---
## 做什么

运行设置按类别分组。有的保存就生效，有的要重启才生效，有的只能看。

## 怎么说

超级管理员直接说就行，例如“把主动接话关掉，只关这个群”，她会自己找到对应的设置去改，见[一句话管理她](manage.md)。也可以发命令：

- 看有哪些：`/ai admin config list`，或只看一类，例如 `/ai admin config list reply`。
- 看一项：`/ai admin config get reply.delay_max_seconds`。
- 改一项：`/ai admin config set reply.delay_max_seconds 1`。
- 恢复默认：`/ai admin config unset reply.delay_max_seconds`。
- 按意思找：`/ai admin config search <词>`。
- 看最近改过什么：`/ai admin config history`。退回某次：`/ai admin config rollback <change_id>`。

`reply`、`context`、`conversation` 这几类里的部分设置，可以只对一个群或一个人生效：在最后加“group current”或“user 加 Person ID”。越具体的越优先。要重启的设置只能全局改。

## 有哪些类别

- 说话：`reply` 分条和间隔，`conversation` 主动接话和定时醒来，`rate_limit` 条数限制，`context` 会话长度。
- 能力：`web` 搜索，`vision` 看图，`asr` 听语音，`memory` 记忆，`automation` 定时安排，`plugins` 插件，`agent` 和 `tooling` 工具结果。
- 运行：`watchdog` 看门狗，`storage` 执行记录占多少磁盘，`diagnostics` 执行过程保留多久，`global` 同时请求数。
- 只能看：`secret` 密钥有没有配，`app` 监听地址，`database` 数据库，`groups` 启动默认。

每项的说明见对应功能页。

## 谁能用

所有人都能查有哪些设置、什么意思、现在是多少。含账号或群编号名单的，普通人只看得到说明。修改只限超级管理员，例外是自己的[偏好](preferences.md)。

## 限制

- 标着需要重启的，改完先记着，重启后才生效。`/ai status` 会显示有几项在等重启。
- 运行设置只显示密钥有没有配好。个人跑命令用的密钥另有[专用入口](command-secrets.md)。
- 模型在另一处改，见[模型](models.md)。平台凭据见[聊天平台](platforms.md)。
- 部分设置只在部署目录的 `.env` 里，见[部署选项](deploy-options.md)。

## 相关

只读和运维类别：`/ai admin config list app`、`/ai admin config list database`、`/ai admin config list storage`。存储总量默认 2 GiB，由 `storage.protocol_total_max_bytes` 决定。
