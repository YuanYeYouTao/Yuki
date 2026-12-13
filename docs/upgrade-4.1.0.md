# Yuki 4.1.0 升级指南

<!-- release-baseline: version=4.1.0 schema=0174 -->

[发布说明与完整 PR 清单](https://github.com/YuanYeYouTao/Yuki/blob/v4.1.0/docs/releases/v4.1.0.md) · [下载](https://github.com/YuanYeYouTao/Yuki/releases/tag/v4.1.0)

本文面向已安装 **4.0.2** 的 Docker Compose 部署。请在原部署目录使用 **4.1.0 安装器**。使用本机 Agent 的用户还要同步更新连接器。使用随附 QQ 网关的用户请在停机前确认 SnowLuma 镜像可用。

- 新安装见 [README](https://github.com/YuanYeYouTao/Yuki/blob/v4.1.0/README.md#安装)。使用 Desktop 管理本机部署时，沿用[该部署的目录、模板与配置](https://github.com/YuanYeYouTao/Yuki/blob/v4.1.0/docs/operations/desktop-local-deployment.zh-CN.md)，不要在同一个 Docker 上另起一套 Manager。
- 仍在使用 3.9.0 或宿主机 Manager 时，先按 [4.0 升级指南](https://github.com/YuanYeYouTao/Yuki/blob/v4.0.2/docs/upgrade-4.0.2.md)处理旧库文件名、管理员、人格、插件与工作环境迁移。
- 运行过开发版时先查实际数据库版本。若已超出 `0174` 或来自另一条迁移链，保留能读取该库的版本，不要用 4.1.0 降级启动。

## 1. 先确认会影响你的变化

| 项目 | 4.0.2 | 4.1.0 及升级操作 |
| --- | --- | --- |
| Bot 和 Manager | `4.0.2` | 两个服务都使用 `ghcr.io/yuanyeyoutao/yuki:4.1.0`。自定义镜像覆盖也要同步检查 |
| 数据库 | `0156` | Bot 启动时自动按顺序执行 18 个迁移至 `0174` |
| 个人客户端 API | revision 10 | revision 15。核对自建客户端和 Desktop 的兼容性 |
| 本机连接器 | 0.6.2，设备协议 4 | 0.10.3，设备协议 5。新旧协议不能配对 |
| Plugin API | 9.0 | 仍为 9.0。保留已有插件、数据和授权 |
| 工具调用 | 可选 Code Mode | 仅保留直接工具调用。去掉自定义构建里的 `codemode` 目标与 `CODE_MODE_*` 配置，保留历史回执 |

**Telegram、飞书和 Lark。** 安装器在新 Bot 启动前运行 `yuki setup platforms-migrate`。它读取原 `.env`，缺值时取迁移容器的环境变量。若之前直接改过旧的 `docker-compose.yml`，先把凭据移到受保护的 `.env` 或实际使用的覆盖文件。飞书和 Lark 的 `FEISHU_APP_ID`、`FEISHU_APP_SECRET` 要成对填写。Lark 还要保留 `FEISHU_DOMAIN=https://open.larksuite.com`。

迁移目标是 `webui-config/platforms.toml` 和 `webui-config/platforms.secrets.json`。其中任一文件已存在，自动导入就会保留现状，缺项请在 Desktop 的「设置 → 平台」核对和补齐。新版 Bot 需要能写入 `webui-config/`，检查旧覆盖文件是否仍将它挂为只读。运行中的平台配置取自新文件。确认平台连接正常后，从旧配置里移除 `TELEGRAM_BOT_TOKEN`、`FEISHU_APP_ID`、`FEISHU_APP_SECRET`、`FEISHU_DOMAIN` 的重复副本。不要公开配置文件、密钥或带凭据的 Compose 输出。

**QQ。** 仅当使用随附的 `snowluma` 服务时，检查 `COMPOSE_PROFILES` 和 `SNOWLUMA_IMAGE`。4.0.2 模板中的公开镜像已停止供应，4.1.0 没有默认镜像。升级前准备可用的自备镜像，在备份后将镜像引用写进原 `.env` 的 `SNOWLUMA_IMAGE`。保留原 OneBot 令牌、VNC 密码和登录数据。启用该服务且未设置 `SNOWLUMA_VNC_HOST` 时，迁移程序会补为 `snowluma`。外置网关沿用实际地址，接入 QQ 官方 Bot 则在「设置 → 平台」配置。详见 [SnowLuma 部署说明](https://github.com/YuanYeYouTao/Yuki/blob/v4.1.0/docs/deployment/snowluma.md)。

**工作环境。** 新版 Manager 会检查旧环境的文件挂载。缺少新增挂载时会先拍整机快照，再按快照重建一次容器。HOME 和原软件保留，正在运行的命令可能被中断并记为 `environment_restored`，不会自动重放。提前保存未完成的编辑，安排好不能中断的命令。为数据库索引、环境镜像和快照预留磁盘空间。已有环境和快照共用 Docker 所在磁盘。

**模型配置。** 保留原 `webui-config/model_profiles.toml` 和同目录的密钥文件。旧的 `utility_structured` 和 `conversation_compaction` 路由及其备用链在读取时跳过并提示，下次通过管理 API 保存时移除，无需重建模型配置。

**运行默认值。** 未显式配置时，执行追踪保留 14 天。若需要沿用 30 天，在升级前保留或补上 `EXECUTION_TRACE_RETENTION_DAYS=30`。看门狗默认每 300 秒检查一次，可能向配置了主动收件入口的超级管理员报告问题。`WATCHDOG_CHECK_INTERVAL_SECONDS=0` 可关闭检查。SELF 定时唤醒是独立设置，默认关闭。

## 2. 记录现状并备份

进入原部署目录。在下列命令和安装器中沿用实际项目名、Compose 文件与覆盖顺序。若平时用多份 `-f` 文件，先用 `COMPOSE_FILE` 指定同一组文件。安装器会使用 `--remove-orphans`，遗漏同项目的自定义服务可能导致它们被移除。

```sh
docker compose ls
docker compose ps
docker compose config --images
docker compose exec -T bot python -c "from yuki.config import Settings
import sqlite3
p = Settings().sqlite_path.resolve()
print(p)
with sqlite3.connect(p.as_uri() + '?mode=ro', uri=True) as db:
    print(db.execute('SELECT version_num FROM alembic_version').fetchall())"
```

确认数据库路径，标准部署为容器内 `/app/data/yuki.db`，对应宿主机的 `data/yuki.db`。自定义路径以实际挂载为准。记下一个已有会话、一项任务及其最近回执，方便升级后抽查。

1. 停止正在写入待备份数据的服务。标准部署可用 `docker compose stop bot manager`，启用了随附 QQ 服务时另执行 `docker compose stop snowluma`。独立的环境容器可能继续运行，备份其文件时另行协调写入。
2. 保存原部署目录的一致副本，包括数据库及其 WAL、SHM、`.env`、Compose 文件、`webui-config/`、`config/`、`character/`、`plugins/`、`workspace/`、`social-transfer/` 和平台数据。保存外部挂载、Docker 命名卷和工作环境所需的镜像。沙箱快照仅覆盖环境自身的 rootFS 与 HOME，不能替代 Bot 数据库和配置备份。
3. 将自己在发行文件上的改动整理进 `docker-compose.override.yml` 等覆盖文件。核对旧的 `compose.yaml`、Shell 环境里的 `YUKI_VERSION` 和镜像覆盖，避免它们继续指向旧版本。保留 `.env` 和 `.env.example`，确认部署目录里有 `docker-compose.yml`。

## 3. 在原目录升级

Linux 或 macOS 的终端中运行以下命令。

```sh
curl -fsSL https://github.com/YuanYeYouTao/Yuki/releases/download/v4.1.0/install.sh -o install-4.1.0.sh &&
sh install-4.1.0.sh --dir "$PWD" --version 4.1.0
```

Windows PowerShell 中运行以下命令。

```powershell
Invoke-WebRequest -Uri https://github.com/YuanYeYouTao/Yuki/releases/download/v4.1.0/install.ps1 -OutFile install-4.1.0.ps1 -ErrorAction Stop
powershell -File .\install-4.1.0.ps1 -InstallDir (Get-Location).Path -Version 4.1.0
```

安装器下载对应部署包并按 `SHA256SUMS` 校验，替换发行文件，更新 `.env` 的 `YUKI_VERSION`，保留数据和覆盖文件。它会创建缺少的卷，包括 `yuki-sandbox-snapshots`，拉取所需镜像，迁移平台配置，启动服务并等待 Bot 和工作环境就绪。已经配置的沙箱档位和运行时沿用原值。

**自行维护部署脚本时**，先将新版发行文件和镜像放到位，确认 `.env` 中 `YUKI_VERSION=4.1.0`，Bot 和 Manager 的实际镜像都已更新。下面是 Linux 或 macOS 上替代安装器的关键步骤，已运行安装器的部署跳过本段。

```sh
sh deploy/sandbox/prepare.sh &&
docker compose run --rm --no-deps -T --user 0:0 --entrypoint yuki \
  --volume "$PWD:/deploy" bot setup platforms-migrate --deployment-root /deploy &&
docker compose up -d --pull missing
```

新 Bot 启动时会执行 `yuki init-db`。部分迁移需要重建索引和公共会话窗口。迁移 `0171` 后各会话下次使用时会按原事件重建公开上下文，首次请求的缓存复用可能变化。不要执行 `alembic stamp` 跳过迁移，也不要为了刷新上下文重置会话或重发任务。

## 4. 更新使用本机 Agent 的电脑

由 Desktop 管理连接器时，在兼容的 Desktop 版本里检查「这台电脑」显示的实际连接器版本，沿原数据目录更新。Desktop 与连接器各有版本号。若电脑上使用独立安装，请在原 Python 3.12 环境更新。以下示例从 4.1.0 标签安装，需要 Git。

```sh
python -m pip install --upgrade "git+https://github.com/YuanYeYouTao/Yuki.git@v4.1.0#subdirectory=packages/yuki-agent-connector"
yuki-agent-connector --version
```

保留设备、配对配置与本机 journal，重启原连接器。停止连接器可能影响它持有的 Shell 进程。若看到 `protocol_unsupported`，检查实际启动的服务路径与两端版本，更新仍用旧协议的一端。详见[本机连接器说明](https://github.com/YuanYeYouTao/Yuki/blob/v4.1.0/docs/operations/local-agent-connector.zh-CN.md)。

## 5. 核对升级结果

```sh
docker compose ps
docker compose config --images
docker compose exec -T bot python -c "import json, urllib.request
with urllib.request.urlopen('http://127.0.0.1:8080/healthz', timeout=5) as r:
    h = json.load(r)
    print({k: h.get(k) for k in ('status', 'version', 'database')})"
docker compose exec -T --user 10001:10001 bot yuki setup environment-check
```

自定义了 `YUKI_RUNTIME_UID` 和 `YUKI_RUNTIME_GID` 时，将最后一条命令中的 `10001:10001` 换成实际值。

- 健康结果应为 `status=ok`、`version=4.1.0`、`database=ok`。若状态为 `degraded`，查看 `docker compose logs --tail 100 bot manager` 核对具体依赖。
- 重跑第 2 节的数据库只读检查，确认仍是原库，版本为 `0174`。核对原人物、会话、任务、累计预算和发送回执。
- 确认原工作区和环境文件可读、需要的服务在运行。配置了环境代理时，可追加 `--network` 从沙箱内测试网络。详见[持久工作环境](https://github.com/YuanYeYouTao/Yuki/blob/v4.1.0/docs/operations/persistent-environment.zh-CN.md)。
- 逐个检查实际启用的平台、Desktop 和本机设备是否在线。用获准的测试会话确认收发，不要拿历史待确认的消息或操作当测试样本。

## 6. 遇到问题

配置或平台迁移失败时，先检查原部署目录、Compose 挂载、凭据是否齐全及 `webui-config/` 的写入权限。已有平台文档时，通过平台设置修正缺项。安装器等待超时后先看日志，确认迁移进度与工作环境状态，避免启动第二个写入同一数据库的 Bot。

数据库迁移会删除已退役的表和索引。旧镜像不能直接接管新版库。优先在保留原库和回执的前提下修复。确需恢复旧版时，先停写并保存当前状态，在隔离位置恢复升级前同一时点的数据库、配置、卷和原镜像。核对升级后新增的消息、文件、外部执行与投递回执，再决定切换。恢复备份无法撤销已经发生的外部操作，结果未明的操作仍按原 ID 查证。
