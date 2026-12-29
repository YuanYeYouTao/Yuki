---
name: acp-client
kind: feature
summary: 从编辑器和脚本里用她：通过 ACP 接进编辑器，或用命令行和接口收发消息。
keywords: 编辑器, zed, acp, 命令行, 脚本调用, api, 接口, 二次开发, 自己写客户端, sdk, yuki acp, client api
---
## 做什么

- 支持 ACP v1 的编辑器可以把她当成一个 Agent 来用，每个会话各自独立。
- 命令行可以收发消息、看任务、传文件。
- 想自己写客户端，有公开的个人接口。

## 怎么说

这类接入由使用者自己配置，不用她动手：

- 先配对：把绑定码放进环境变量 `YUKI_CLIENT_CODE`，运行 `yuki client pair --label <名称>`，再把得到的凭据放进 `YUKI_CLIENT_TOKEN`。她不在这台电脑上时，还要用 `YUKI_CLIENT_URL` 写明地址。
- 发消息：`yuki client send <文字>`。看动态：`yuki client watch`。
- 从自己的历史中找到内部事件号后，用 `yuki client receipt <event_id>` 查原消息，或用 `yuki client watch --event-id <event_id>` 跟踪这条消息的回执与关联任务。换设备也能查，不用复制原设备里的草稿和请求号。
- 接编辑器：在编辑器里把 `yuki acp` 设成 Agent 的启动命令。
- 导出接口说明：`yuki client openapi --output <文件>`。

## 命令行客户端

- 看自己和首页：`yuki client me|home|events`。
- 任务：`yuki client work|input|cancel`，看一个任务、补充要求、取消。
- 文件：`yuki client upload` 上传，`yuki client artifact` 下载她交付的。
- 断线后核对：`yuki client pending|request|retry`，先查原来那次有没有送到，再决定重试。

## 谁能用

所有人，用自己的绑定码配对，权限和自己在聊天里一样。

## 限制

- 凭据只属于这台设备，丢了就撤销：`yuki client revoke <设备ID>`。
- 停掉一次请求，不等于撤销已经做完的动作。

## 相关

接口说明在 `docs/architecture/client-api.md`。绑定码见[关联账号](account-link.md)，已经连上的客户端也能用 `yuki client link-code` 取一个。
