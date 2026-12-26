---
name: deploy-options
kind: feature
summary: 部署选项：只能在 `.env` 里改的设置，比如时区、代理、端口、她的电脑多大。
keywords: 部署设置, 环境变量, .env, 时区, 代理, 翻墙, 端口, 内存不够, 改命令前缀, 忽略机器人, 日志级别, proxy, timezone, docker compose
---
## 做什么

有些设置在她启动前就要定好，聊天里和桌面端都改不了，写在部署目录的 `.env` 文件里。

## 怎么说

由部署者改文件，再在部署目录运行 docker compose up -d。每一项的说明都写在 `.env.example` 里。

## 她是谁、听谁的

- `DEFAULT_TIMEZONE`：时区，默认北京时间。
- `BOT_ALIASES`：别名，群里叫到也算叫她。
- `AI_PREFIX`：除了 `/ai` 以外的另一个前缀，默认是 !ai。
- `ENABLED_GROUPS`：启动时就启用的 QQ 群。`IGNORED_BOT_USERS`：当成机器人、不理会的 QQ 号。
- `OBSERVE_ENABLED_GROUPS`：设成 false，没点名她的群消息就不看也不记。
- `MAX_INPUT_CHARACTERS`：一条消息最长多少字，默认 4000。

## 网络

- `YUKI_PORT`：在服务器本机用哪个端口，默认 8080。`CLIENT_PUBLIC_URL`：别的电脑连她用的网址。
- `HTTPS_PROXY`、`ALL_PROXY`、`NO_PROXY`：她访问模型和网页走的代理。说明在 `docs/operations/http-proxy.zh-CN.md`。
- `WEB_DOH_URL`：服务器用了虚拟地址的代理，读不了网页时填。

## 她的电脑

- `YUKI_SANDBOX_PROFILE`：大小，见[她的电脑](her-computer.md)。
- `YUKI_SANDBOX_MEMORY_MIB`、`YUKI_SANDBOX_CPUS`、`YUKI_SANDBOX_PIDS`：内存、处理器和进程数上限，不填用默认。
- `YUKI_SANDBOX_PACKAGES`：额外装的软件。`YUKI_SANDBOX_PROXY`：她电脑里的程序走的代理。
- `YUKI_SANDBOX_SNAPSHOT_KEEP`、`YUKI_SANDBOX_SNAPSHOT_INTERVAL_HOURS`：快照留几份、隔多久拍。`YUKI_SANDBOX_DISPLAY_IDLE_MINUTES`：画面闲置多久休眠。

## 其他

- `MEMORY_SELF_REFLECTION_SCHEDULE_HOURS`：每天几点自省。
- `SUBAGENT_CONCURRENCY`：同时跑几个子任务，默认 2。
- `PLUGIN_DIRECT_COMMAND_BINDINGS`：给插件命令设短写法。
- `SNOWLUMA_RESTART_INTERVAL_HOURS`：QQ 网关隔多久自动重启，默认 0，不重启。
- `LOG_LEVEL`：程序日志的详细程度。

## 谁能用

能登录服务器的部署者。

## 限制

- 同一项如果在聊天里或桌面端改过，以那边改的为准，改 `.env` 不起作用。
- 里面有密钥，不要发给别人，也不要发给她。

## 相关

聊天里能改的见[设置](settings.md)。模型和平台凭据不在这个文件里，见[模型](models.md)和[聊天平台](platforms.md)。
