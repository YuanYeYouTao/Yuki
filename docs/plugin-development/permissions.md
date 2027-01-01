# 权限与风险

插件要同时满足三层条件：Manifest 请求、管理员按[清单和源码版本](manifest.md#哈希与重新批准)批准、当前真实调用上下文允许。模型文本、历史、OCR、网页 和插件参数都不能增加权限。

```text
实际能力 = Manifest 声明 ∩ 当前批准 ∩ 真实主体/目标权限 ∩ 显式只读策略
```

原执行来源、插件批准权限和显式只读策略继续约束执行。普通、SELF 和定时 Main 不另设
来源菜单；图片或网页资料本身不撤销其他已获准能力，也不改变固定工具声明。

## 权限家族

| 家族 | 示例 | 风险提示 |
|---|---|---|
| 当前消息/历史 | `message.current.read`, `message.history.read` | 可能读取聊天数据，必须按真实场景隔离 |
| 主动发送 | `message.group.send`, `onebot.send` | 会对 QQ 外部状态产生可见影响 |
| 人物/群 | `person.read`, `group.members.read` | 不得跨未批准目标枚举 |
| 记忆 | `memory.write` | 写操作影响长期人格上下文 |
| 模型 | `agent.run`, `agent.session` | 消耗额度。主入口遵循[工具声明和授权](../architecture/tool-kernel.md#声明与目录)，独立会话无工具 |
| 联网 | `network.http.allowlisted` | 仅 Manifest 精确公共域名 |
| 自动化 | `automation.manage_self`, `automation.read` | 使用 Host 原主体和安排所有权 |
| 配置/Secret/KV | `plugin.config.*`, `storage.private` | Secret 不等于普通配置，不得记录 |
| OneBot | `onebot.read/send/mutate` | `mutate` 是高风险外部操作 |
| 扩展注册 | `tool.register`, `event.subscribe` | 只允许在 `register()` 声明 |

完整枚举见 [Permission Catalog](api-reference/permissions.md)。

## 组件自身权限级别

工具和命令还声明 `PermissionLevel`：`user`、`trusted`、`moderator`、`superuser`。
普通执行级别与 Person 的当前持久超管资格按原 actor 核验，原人物及当前 root 都须启用。账号关联、转移或插件缓存不能创造资格；长执行中的特权读取和新效果沿执行处当前事实。预留等级不能由插件分配，SELF 不借真人或超管身份，固定工具声明不随资格变化。

## 高风险权限

SDK 把以下权限标记为高风险：

- `memory.delete`
- `network.http.unrestricted`
- `onebot.mutate`
- `agent.run`
- `agent.session`

批准前应逐项审阅代码、用途、目标范围和失败行为。权限批准不是恶意 Python 的沙盒。

## 不能声明的能力

不存在“读取完整系统提示词”“读取所有 Secret”“取得数据库连接”“执行 Shell”“访问 Docker Socket”“成为超级管理员”等权限。插件也不能通过 `user_id` 参数伪造当前真实发送者。

