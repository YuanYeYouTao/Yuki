---
name: server-commands
kind: feature
summary: 服务器命令：部署者用 `yuki` 命令管理她，聊天和桌面端都用不了时也能用。
keywords: 服务器命令, 命令行, 终端管理, 运维, 她不回话怎么管, 管理凭据, cli, yuki setup, yuki admin, yuki plugin, yuki model, operator, docker exec, 服务器上, 管理命令, 命令行管理
---
## 做什么

在服务器上直接管理她：看状态、管人和账号、换模型、管插件、查执行过程。她不回话、模型全坏了的时候，这里还能用。

## 怎么说

这些是部署者在服务器上敲的，不是说给她听的。用 Docker 部署时，在部署目录里加上前缀 docker compose exec bot，后面跟命令。加 --help 看参数。

用 `yuki admin` 和 `yuki plugin` 连接运行中的服务时，把管理凭据放在环境变量 `YUKI_CONTROL_CREDENTIAL` 里。检查本地插件目录和迁移旧模型文件可以离线做。

## 部署和检查

- `yuki setup` 或 `yuki setup configure` 打开部署向导。`yuki setup validate` 只检查本地配置，`yuki setup verify` 核对已启动服务的版本和数据库。
- `yuki setup environment-check` 检查她的电脑，加 --network 会实际访问外网。`yuki setup platforms-migrate` 迁移旧平台配置，`yuki setup provider-presets` 查看供应商预设。
- `yuki setup snowluma` 启用配套的 QQ 网关，加 --disable 可停用。`yuki setup apply-pending` 应用之前选好的插件批准和启用状态。
- `yuki setup desktop-configure|desktop-pair` 供桌面端提交配置和配对，使用标准输入接收 JSON。
- `yuki init-db`：建库或升级数据库，正常启动时会自动做。
- `yuki admin health`：各组件状态。
- `yuki gateway doctor --provider snowluma`：检查 QQ 网关。
- `yuki runtime snapshot`、`yuki runtime memory-session`：看运行中的设置和记忆情况，只读。
- `yuki render-snowluma-config`、`yuki render-snowluma-runtime`：安装脚本自己用的，平时不用管。

## 人、账号和设备

- 人：`yuki admin person list|show|create|rename|enable|disable|merge|forget`。
- 管理员：`yuki admin person superuser grant|revoke`。
- 账号：`yuki admin binding list|show|attach|enable|disable|unbind|transfer`。
- 她自己的账号：`yuki admin presence list|show|register|unregister|transfer|enable|disable|ingest`。
- 设备：`yuki admin client pair|revoke|delete`。

## 角色、模型、插件和任务

- 角色：`yuki admin character show|update`、`yuki admin character soul show|set|reload`。
- 模型：`yuki admin model show|apply`、`yuki admin model secret set`、`yuki admin model semantic use`。ChatGPT 订阅：`yuki admin model oauth status|login|logout`。
- 查本地模型路由、档案和调用统计，不用管理凭据：`yuki model routes|profiles|stats`。搬旧的模型配置：`yuki admin model migrate-legacy`。
- 插件：`yuki plugin list|discover|inspect|permissions|approve|enable|disable|doctor|configuration|configure`。看它的记录：`yuki plugin observe`；重发失败的通知：`yuki plugin retry-outbox`。
- 写插件时用：`yuki plugin validate|test|docs`。
- 任务：`yuki admin work list|show|cancel|resume`。
- 查过程和回执：`yuki admin trace`、`yuki admin operation`。

## 谁能用

能登录服务器的部署者。她自己用不了这些命令，也看不到管理凭据。

## 限制

- 改动类的命令大多要带 --revision，数字先用同组的 show 看。数字对不上会拒绝，免得盖掉别人刚改的。
- 结果不确定时，先用 `yuki admin operation <操作ID>` 查原操作。重试支持请求编号的修改时，沿用原来的 --request-id 和参数。

## 相关

记忆的专门工具见[记忆维护工具](memory-tools.md)。电脑连接器的命令见[连接器命令](connector-commands.md)。说明在 `docs/architecture/admin-api.md`。
