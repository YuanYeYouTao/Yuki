---
name: sessions
kind: feature
summary: 会话：开新会话、压缩上下文、停下手上的事、看当前状态。
keywords: 新对话, 新会话, 重新开始, 清空上下文, 压缩, 停, 停下, 取消, 别做了, 状态, 上下文太长, /ai new, /ai compact, /ai stop, /ai status, context.compact_trigger_tokens, 停止回答, 停下来, 别说了
---
## 做什么

- `/ai new`：开一个新会话，之前的聊天不再带进上下文。聊天记录和长期记忆都还在，但这个聊天里没做完的任务会全部取消，不能再接着做。
- `/ai compact`：把旧聊天压成摘要，后面可以写重点，例如 `/ai compact 保留发版计划`。
- `/ai stop`：停掉当前会话正在处理的请求和没做完的任务。
- `/ai status`：看平台连接、主模型、任务是否在处理、定时安排数量、待重启的设置数和版本。

## 怎么说

除了命令，直接说也行：“开个新会话”“把前面的压缩一下”“停一下，这个不做了”。只想停一件、保留其他的，说清是哪件，比 `/ai stop` 合适。

她可以用 `yuki("session new")` 开新会话，`yuki("session compact")` 整理记录，`yuki("session stop")` 停止任务。权限和你自己发对应聊天命令时一样。

## 谁能用

私聊里自己随意用。群里 `/ai new` 和 `/ai compact` 只限超级管理员；`/ai stop` 和 `/ai status` 群成员都能用，所以别人也能停掉你在群里交办的任务。

## 限制

- 上下文到了设定的量会自动压缩，不用手动管。
- `/ai status` 里的“视觉功能”只指单独配置的看图服务。显示未启用，不代表她看不了图，见[图片和视频](images-video.md)。

## 相关设置

自动压缩的触发量是 `context.compact_trigger_tokens`，默认 96000。看全部：`/ai admin config list context`。
