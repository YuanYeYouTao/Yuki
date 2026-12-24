# Yuki 4.2.0 升级指南

<!-- release-baseline: version=4.2.0 schema=0181 -->

[English](upgrade-4.2.0.en.md) · [发布说明与完整 PR 清单](https://github.com/YuanYeYouTao/Yuki/blob/v4.2.0/docs/releases/v4.2.0.md) · [下载](https://github.com/YuanYeYouTao/Yuki/releases/tag/v4.2.0)

本文面向已安装 **4.1.0** 的 Docker Compose 部署。请在原部署目录使用 **4.2.0 安装器**。

- 新安装见 [README](https://github.com/YuanYeYouTao/Yuki/blob/v4.2.0/README.md#安装)。使用 Desktop 管理本机部署时，沿用[该部署的目录、模板与配置](https://github.com/YuanYeYouTao/Yuki/blob/v4.2.0/docs/operations/desktop-local-deployment.zh-CN.md)，不要在同一个 Docker 上另起一套 Manager。
- 仍在 4.0.2 时，先看 [4.1 升级指南](https://github.com/YuanYeYouTao/Yuki/blob/v4.2.0/docs/upgrade-4.1.0.md)里的平台配置、SnowLuma 镜像、工作环境和设备协议，这些变化同样适用于直接升到 4.2.0。3.9.0 及更早的部署先按 [4.0 升级指南](https://github.com/YuanYeYouTao/Yuki/blob/v4.2.0/docs/upgrade-4.0.2.md)迁移。
- 运行过开发版时先查实际数据库版本。若已超出 `0181` 或来自另一条迁移链，保留能读取该库的版本，不要用 4.2.0 降级启动。

## 1. 先确认会影响你的变化

| 项目 | 4.1.0 | 4.2.0 及升级操作 |
| --- | --- | --- |
| Bot 和 Manager | `4.1.0` | 两个服务都使用 `ghcr.io/yuanyeyoutao/yuki:4.2.0`，要一起更新。自定义镜像覆盖也要同步检查 |
| 数据库 | `0174` | Bot 启动时自动按顺序执行 7 个迁移至 `0181` |
| 个人客户端 API | revision 15 | revision 19。`/client/v1/stream` 只同步进行中的根任务，历史任务用任务列表接口读取。新增 Agent 授权接口 `/client/v1/agent-shares` |
| 本机连接器 | 0.10.3，设备协议 5 | 0.10.11，设备协议仍为 5。旧连接器照常连接，更新后才有新能力 |
| Plugin API | 9.0 | 仍为 9.0 |

**定时任务和子任务。** `AUTOMATION_ENABLED` 与 `SUBAGENTS_ENABLED` 的默认值改为开。4.1.0 的模板在 `.env` 里写着 `false`，安装器会保留你的值，想打开就改成 `true`。没有写这两项的部署升级后随默认值打开，不想要就写上 `false`。

**没有 embedding 的部署。** 夜间整理（Dream）以前每次都直接报错，升级后会正常运行。启动后先补一次，之后每天在 `MEMORY_DREAM_SCHEDULE_HOUR` 运行。合并记忆每次最多 `MEMORY_DREAM_MAX_MODEL_CALLS_PER_RUN`（默认 24）次模型请求，更新画像和目录另有几次。不想运行就设 `MEMORY_DREAM_ENABLED=false`。

**Dream 的输出上限。** 默认从 4096 提到 16384。`.env` 里写着 `MEMORY_DREAM_MAX_OUTPUT_TOKENS=4096` 的部署，建议改成 `16384`，避免长画像被截断。

**看图。** 主模型能看图时，表情识别和插件看图改由主模型完成，单独配置的 Vision 只在主模型看不了图时使用。请求次数不变，费用记到主模型。

**看视频。** 已有部署不会自动改用原生视频。确认主模型收视频后，给对应 Profile 的 `capabilities` 加上 `video_input`。启用后每看一次视频多一次主模型请求。ChatGPT 订阅不收视频，不要加。

**联网搜索。** 已经写明的搜索配置不变。没有写搜索方式的连接，改为用同一把密钥单独发一次搜索请求，详见[模型服务说明](https://github.com/YuanYeYouTao/Yuki/blob/v4.2.0/docs/architecture/model-providers.md)。

**随附的 SnowLuma。** 新增命名卷 `snowluma-runtime`，由 Compose 自动创建。容器内存默认上限 4 GB，可用 `SNOWLUMA_MEMORY_LIMIT` 调整，`0` 为不限。自动重启默认关闭。改过这项服务的覆盖文件请核对新的启动命令和健康检查。

**缓存。** 系统提示和工具说明有变化，每个会话升级后的第一次请求会重建一次缓存。

## 2. 记录现状并备份

进入原部署目录，沿用实际项目名、Compose 文件与覆盖顺序。若平时用多份 `-f` 文件，先用 `COMPOSE_FILE` 指定同一组文件。安装器会使用 `--remove-orphans`，遗漏同项目的自定义服务可能导致它们被移除。

```sh
docker compose ps
docker compose config --images
docker compose exec -T bot python -c "from yuki.config import Settings
import sqlite3
p = Settings().sqlite_path.resolve()
print(p)
with sqlite3.connect(p.as_uri() + '?mode=ro', uri=True) as db:
    print(db.execute('SELECT version_num FROM alembic_version').fetchall())"
```

1. 等正在跑的命令和任务告一段落，再用 `docker compose stop bot manager` 停止写入。启用了随附 QQ 服务时另执行 `docker compose stop snowluma`。
2. 保存原部署目录的一致副本，包括数据库及其 WAL、SHM、`.env`、Compose 文件、`webui-config/`、`config/`、`character/`、`plugins/`、`workspace/`、`social-transfer/` 和平台数据，以及外部挂载和 Docker 命名卷。沙箱快照只覆盖环境自身的 rootFS 与 HOME，不能替代这份备份。
3. 将自己在发行文件上的改动整理进 `docker-compose.override.yml`。核对 Shell 环境里的 `YUKI_VERSION` 和镜像覆盖，避免它们继续指向旧版本。

## 3. 在原目录升级

Linux 或 macOS：

```sh
curl -fsSL https://github.com/YuanYeYouTao/Yuki/releases/download/v4.2.0/install.sh -o install-4.2.0.sh &&
sh install-4.2.0.sh --dir "$PWD" --version 4.2.0
```

Windows PowerShell：

```powershell
Invoke-WebRequest -Uri https://github.com/YuanYeYouTao/Yuki/releases/download/v4.2.0/install.ps1 -OutFile install-4.2.0.ps1 -ErrorAction Stop
powershell -File .\install-4.2.0.ps1 -InstallDir (Get-Location).Path -Version 4.2.0
```

安装器下载部署包并按 `SHA256SUMS` 校验，替换发行文件，更新 `.env` 的 `YUKI_VERSION`，保留数据和覆盖文件，然后启动服务并等待就绪。新 Bot 启动时会执行 `yuki init-db`。不要执行 `alembic stamp` 跳过迁移，也不要为了刷新上下文重置会话或重发任务。

## 4. 更新使用本机 Agent 的电脑

由 Desktop 管理连接器时，在兼容的 Desktop 版本里更新。独立安装的连接器在原 Python 3.12 环境更新，需要 Git：

```sh
python -m pip install --upgrade "git+https://github.com/YuanYeYouTao/Yuki.git@v4.2.0#subdirectory=packages/yuki-agent-connector"
yuki-agent-connector --version
```

保留设备、配对配置与本机 journal，重启原连接器。停止连接器可能影响它持有的 Shell 进程。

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

- 健康结果应为 `status=ok`、`version=4.2.0`、`database=ok`。若状态为 `degraded`，查看 `docker compose logs --tail 100 bot manager`。
- 重跑第 2 节的数据库检查，确认仍是原库，版本为 `0181`。
- 逐个检查实际启用的平台、Desktop 和本机设备是否在线，并用获准的测试会话确认收发。

## 6. 改用 ChatGPT 订阅（可选）

在带有这项设置的 Yuki Desktop 里打开「设置 → 模型」登录，或在部署目录运行：

```sh
docker compose exec bot sh -c 'YUKI_CONTROL_CREDENTIAL="$YUKI_CONTROL_OPERATOR_TOKEN" yuki admin model oauth login'
```

命令会打印授权地址，登录后把浏览器最后停下的 `127.0.0.1` 网址粘贴回来，那个页面打不开是正常的。然后给要使用的 Profile 写上 `oauth_account`，并配好备用模型。字段、每周上限和条款说明见[模型服务说明](https://github.com/YuanYeYouTao/Yuki/blob/v4.2.0/docs/architecture/model-providers.md)。

## 7. 遇到问题

安装器等待超时后先看日志，确认迁移进度与工作环境状态，避免启动第二个写入同一数据库的 Bot。

4.1.0 的镜像不能直接接管 4.2.0 的数据库。`0180` 之后已经有 Agent 授权的库也不能降级到更早的版本。优先在保留原库和回执的前提下修复。确需恢复旧版时，先停写并保存当前状态，在隔离位置恢复升级前同一时点的数据库、配置、卷和原镜像，再核对升级后新增的消息、文件和回执。恢复备份无法撤销已经发生的外部操作，结果未明的操作仍按原 ID 查证。
