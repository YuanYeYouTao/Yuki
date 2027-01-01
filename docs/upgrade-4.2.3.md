# 从 Yuki 4.2.2 升级到 4.2.3

<!-- release-baseline: version=4.2.3 schema=0193 -->

[English](https://github.com/YuanYeYouTao/Yuki/blob/v4.2.3/docs/upgrade-4.2.3.en.md) · [发布说明与完整 PR 清单](https://github.com/YuanYeYouTao/Yuki/blob/v4.2.3/docs/releases/v4.2.3.md) · [下载](https://github.com/YuanYeYouTao/Yuki/releases/tag/v4.2.3)

**用过插件的部署，请在停机前记录已批权限和启用状态。** 4.2.3 首次发现旧版批准的插件时，会清空旧批准并停用插件。即使插件文件没有改动，也要重新审阅、批准和启用。未使用插件可跳过第 4 节。

**先备份，再沿原渠道升级。** SQLite 从 `0191` 升至 `0193`，升级后不能直接换回 4.2.2 镜像。更早的版本请先看 [4.2.2 升级指南](https://github.com/YuanYeYouTao/Yuki/blob/v4.2.3/docs/upgrade-4.2.2.md)。

## 1. 选择升级路径

- **发行安装器管理的 Docker Compose 部署**按下文在原部署目录操作。标准部署的 Bot 和 Manager 一起更新到 `ghcr.io/yuanyeyoutao/yuki:4.2.3`。
- **Desktop 管理的本机或 SSH 部署**由原连接更新。先按第 2 节记录状态并备份。停机备份后，先沿原方式启动旧服务、恢复原连接，再在 Desktop 里检查更新，确认目标为 4.2.3 后应用。跳过第 3 节。下文的 `docker compose` 示例针对发行安装器，Desktop 部署要保留原项目名、部署模板、挂载和 `YUKI_LOCAL_IMAGE` 等设置。只通过 URL 连接时由服务器管理员升级。
- **开发镜像或自定义部署**先核对实际提交、数据库路径和迁移版本。已在同一迁移链上运行 `0193` 的实例可沿用原库。遇到更新的库或其他分支，请保留能读取它的版本。

| 组件 | 升级影响 |
| --- | --- |
| Desktop | Client API 从 revision 23 升至 24。Desktop `1.0.0-beta.13` 仍可连接。群开关等待状态和私聊原生互动的显示需要支持这些字段的客户端 |
| 本机连接器 | 版本仍为 `0.10.15`，设备协议仍为 5。现有协议 5 连接器无需为这次升级重装或重新配对 |
| 插件 | Plugin API 仍为 10.0。批准范围从清单扩展到清单和 Python 源码。原插件 ID 下的配置、KV 和历史回执保留 |

## 2. 记录现状并备份

确认原目录包含 `docker-compose.yml`、`.env.example` 和现用的 `.env`。保留原 Compose 项目名和所有覆盖文件。平时用多个 `-f` 时，用 `COMPOSE_FILE` 保持原顺序。安装器使用 `--remove-orphans`，漏掉同一项目里的自定义服务可能导致服务被移除。检查 Shell 里的 `YUKI_VERSION` 和镜像覆盖。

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

**仍在运行 4.2.2 时**，用原管理终端执行 `yuki plugin list`。记录每个插件的 `plugin_id`、`version`、`enabled` 和 `approved_permissions`。下例使用向导在容器内配置的 operator。自定义部署请使用原管理凭据，避免在终端输出密钥。

```sh
docker compose exec -T bot sh -c 'YUKI_CONTROL_CREDENTIAL="$YUKI_CONTROL_OPERATOR_TOKEN" yuki plugin list'
```

1. 记录原数据库路径、版本、镜像，以及在途任务、未确认投递和外部操作的原编号。给新镜像、数据库副本和索引构建留出空间。
2. 执行 `docker compose stop bot manager` 停写。若备份随附的 QQ 服务，再执行 `docker compose stop snowluma`。持久环境可能仍在运行，暂停对备份范围内 HOME 与外部挂载的写入。
3. 在部署目录外保存一份同一时点、可恢复的副本。保存整个 `data/`，核对原 SQLite 文件、已有 WAL、SHM 和库旁的 `work-protocol/`。一并保存媒体与附件、`.env`、Compose 文件、`webui-config/`、`config/`、`character/`、`plugins/`、`workspace/`、`social-transfer/`、平台数据、命名卷和自定义挂载。限制备份访问。持久环境快照只覆盖环境根文件系统和 HOME，Bot 数据和 Manager 状态需另存。

## 3. 在原目录运行发行安装器

Linux 或 macOS

```sh
curl -fsSL https://github.com/YuanYeYouTao/Yuki/releases/download/v4.2.3/install.sh -o install-4.2.3.sh &&
sh install-4.2.3.sh --dir "$PWD" --version 4.2.3
```

Windows PowerShell

```powershell
Invoke-WebRequest -Uri https://github.com/YuanYeYouTao/Yuki/releases/download/v4.2.3/install.ps1 -OutFile install-4.2.3.ps1 -ErrorAction Stop
powershell -File .\install-4.2.3.ps1 -InstallDir (Get-Location).Path -Version 4.2.3
```

安装器按 `SHA256SUMS` 校验下载的部署包，更新发行文件和 `.env` 中的 `YUKI_VERSION`，启动服务并等待 Bot 和工作环境就绪。Bot 启动时用 `yuki init-db` 在原库上执行尚未完成的迁移。

| 迁移 | 数据变化 |
| --- | --- |
| [0192](https://github.com/YuanYeYouTao/Yuki/blob/v4.2.3/migrations/versions/0192_group_bot_mark.py) | 在 `account_space_profiles` 增加 `bot_marked` 和 `bot_revision`。已有记录默认未标记，初始版本为 1。手工标记仅作用于该群内的该账号，不改变人物归属 |
| [0193](https://github.com/YuanYeYouTao/Yuki/blob/v4.2.3/migrations/versions/0193_pairing_transport.py) | 在 `control_command_receipts` 增加可空的 `ingress_fingerprint`，对非空值建立唯一索引，供配对入口识别重复投递。旧回执保留空值，不推算历史来源 |

## 4. 重新批准需要运行的插件

**通过私聊管理**时，超级管理员先发送 `/ai admin plugin discover`，再用 `/ai admin plugin show <插件ID>` 核对版本、摘要和权限。另行审阅部署目录中的实际源码。确认后按[插件手册](https://github.com/YuanYeYouTao/Yuki/blob/v4.2.3/src/yuki/handbook/pages/plugins.md)批准、启用和复查。要指定刚审阅的版本或批准空权限集合，请使用下方的管理终端。

**通过管理终端操作**时，使用具备插件读取和管理权限的 operator。下面在 Bot 容器内执行，示例插件为 [Hello](https://github.com/YuanYeYouTao/Yuki/blob/v4.2.3/docs/plugin-development/quickstart.md)。把目录、ID 和权限换成实际值。自定义管理终端需使用 4.2.3 的 CLI，配置 `ADMIN_API_URL` 和 `YUKI_CONTROL_CREDENTIAL`，并在与部署一致的源码目录运行校验。

```sh
docker compose exec bot sh
```

进入容器后继续执行。

```sh
export YUKI_CONTROL_CREDENTIAL="$YUKI_CONTROL_OPERATOR_TOKEN"
yuki plugin discover
yuki plugin validate plugins/com.example.hello
yuki plugin inspect com.example.hello
```

1. 核对 [清单和源代码](https://github.com/YuanYeYouTao/Yuki/blob/v4.2.3/docs/plugin-development/manifest.md)。同目录模块、子目录辅助脚本和 Python 测试也参与版本计算。确认本次 `validate` 和 `inspect` 的 `manifest_hash` 一致，且 `manifest_hash_matches` 为真。原来只批过清单的插件会进入 `pending_approval`。`invalid` 时先检查挂载、清单和源码，再重新发现。
2. 对照升级前记录和当前 `requested_permissions`，决定本次批准哪些权限。每项写一次 `--permission`。不传该参数只批准空集合。下面只批准命令注册。将 `INSPECT_REVISION` 替换成刚才 `inspect` 返回的数字 `revision`。

```sh
yuki plugin approve com.example.hello --revision INSPECT_REVISION --permission command.register
```

3. 批准成功后，只启用确认要运行的插件。将 `APPROVED_REVISION` 替换成批准回执里的新 `revision`。核对 `approval_valid`、`enabled`、`running` 都为真，并检查实际授权和配置。发生版本冲突时，重新发现并审阅变动。

```sh
yuki plugin enable com.example.hello --revision APPROVED_REVISION
yuki plugin inspect com.example.hello
exit
```

如果安装向导有只记录插件名的旧待应用选择，或选择后改过代码，需重新选择当前版本。向导会批准所选插件请求的全部权限、停用未选插件。只想批准部分权限时使用上面的命令。涉及插件工具声明时，批准启用后在原项目运行 `docker compose restart bot`，让主会话重新装配工具，再次检查插件状态。保持目录只读，更新前先停用。插件与 Bot 在同一进程中运行，批准摘要不能隔离插件自行读盘或动态装载的代码。

## 5. 核验服务与任务

将 `10001:10001` 换成部署实际使用的 `YUKI_RUNTIME_UID:YUKI_RUNTIME_GID`。

```sh
docker compose ps
docker compose config --images
docker compose exec -T bot python -c "import json, urllib.request
with urllib.request.urlopen('http://127.0.0.1:8080/healthz', timeout=5) as r:
    h = json.load(r)
    print({k: h.get(k) for k in ('status', 'version', 'database')})"
docker compose exec -T --user 10001:10001 bot yuki setup environment-check
docker compose exec -T --user 10001:10001 bot yuki model routes
```

- 核对 Bot 和 Manager 实际镜像，确认 `status=ok`、`version=4.2.3`、`database=ok`。HTTP 200 也可能返回 `degraded`。重跑第 2 节的数据库查询，确认路径未变、版本为 `0193`。
- 检查平台重连、Desktop 连接、原设备在线状态、附件、工作区与插件。独立连接器可在原环境执行 `yuki-agent-connector --version`。保留原配对、设备配置和本机日志。
- 用一条新测试消息核对回执和客户端显示。逐项核对停机前的原 Work、执行和投递回执。重连成功不能证明断线期间的消息都已补收。已接纳任务按原编号接续，中断的普通对话可能需要用户再次发起。

## 6. 排错与恢复

启动超时或状态异常时，执行 `docker compose logs --tail 100 bot manager`，核对迁移、挂载和运行环境。同一数据库只运行一个 Bot，避免用 `alembic stamp` 跳过迁移。管理命令结果未知时，用原管理身份执行 `yuki admin operation <原请求编号>` 核对回执。先查明外部操作和投递结果，再决定是否重试。

**优先在升级后的库上修复。** 直接降级会丢失 0192 的群内账号标记及版本、0193 的配对来源指纹和去重索引。不要删卷、清空回执或让 4.2.2 直接使用新库。

确需恢复时，停止派发和写入，保全切换后的状态。在隔离环境中成套恢复同一时点的升级前数据库、插件源码、配置、文件、卷与匹配镜像。重新连接平台前，对账切换以来的消息、任务、权限、配对、插件批准、文件和投递回执。恢复数据库无法撤销已经发出的消息、费用或外部操作。
