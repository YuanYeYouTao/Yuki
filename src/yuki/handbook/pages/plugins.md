---
name: plugins
kind: feature
summary: 插件：给她加新能力，怎么安装、批准、启用、排错，以及插件命令怎么用。
keywords: 插件, 扩展, 装插件, 加功能, 开发插件, 插件市场, 插件安全吗, 能不能放心装插件, 养鲲, 权限批准, plugin, extension, plugins.enabled, /ai plugin run, 插件会话历史, 插件历史条数, 插件 AI 会话
---
## 做什么

插件可以加新命令、新工具、后台监控和通知。自带一个[订阅监控](subscription-monitor.md)。另有单独发布的 GitHub 监控和养鲲游戏。

## 怎么说

用插件的命令：`/ai plugin run <插件ID> <命令> [参数]`。插件也可以设短命令。

安装和管理由超级管理员做，可以直接说，也可以发命令：

1. 把插件文件夹放进部署目录的 `plugins`。
2. `/ai admin plugin discover`，找到它。
3. `/ai admin plugin show <插件ID>`，看清它要什么权限。
4. `/ai admin plugin approve <插件ID> <权限1> <权限2>`，把上一步看到的权限都写上。
5. `/ai admin plugin enable <插件ID>`。

其他操作：`/ai admin plugin list|disable|configuration|configure`。

## 排查通知

超级管理员在私聊里用 `/ai admin plugin observe <插件ID> [游标]` 看插件提供的运行记录。用 `/ai admin plugin outbox <插件ID> [游标]` 查看失败或送达状态未知的通知分段，按编号用 `/ai admin plugin retry <通知分段编号>` 重新排队。只有明确没发出去且还剩重试次数的通知才能重试，重新排队后仍需等实际发送回执。

## 谁能用

所有人都能看装了哪些插件、状态如何。安装、批准、开关和改配置只限超级管理员。插件命令能不能用，由插件自己定。

## 限制

- 插件和她在同一个程序里运行，权限批准管的是接口，不是隔离。只装你看过、信得过的代码。
- 接口不兼容的插件不会加载。适配后的插件清单变了，要重新审阅权限、批准和启用。
- 默认不启用插件系统。总开关是 `plugins.enabled`，目录是 `plugins.directory`，都要重启生效。看全部：`/ai admin config list plugins`。

## 插件会话历史

插件可以有自己独立的 AI 会话。超级管理员用 `/ai admin config set plugins.ai_session_max_history_messages 100` 调整每次请求最多读取的历史消息条数，重启后生效。改小这个值不会删除历史。

## 开发

从 `docs/plugin-development/index.md` 开始。本地检查：`yuki plugin validate <目录>`、`yuki plugin test <目录>`。
