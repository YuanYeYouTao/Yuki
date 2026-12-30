# 从 Yuki 4.2.1 升级到 4.2.2

<!-- release-baseline: version=4.2.2 schema=0191 -->

[English](https://github.com/YuanYeYouTao/Yuki/blob/v4.2.2/docs/upgrade-4.2.2.en.md) · [发布说明与完整 PR 清单](https://github.com/YuanYeYouTao/Yuki/blob/v4.2.2/docs/releases/v4.2.2.md) · [下载](https://github.com/YuanYeYouTao/Yuki/releases/tag/v4.2.2)

**先备份，再沿原安装渠道升级。** 4.2.2 会把 SQLite 从 `0187` 升至 `0191`。迁移后不能直接换回 4.2.1 镜像。更早版本请先查看 [4.2.1 升级指南](https://github.com/YuanYeYouTao/Yuki/blob/v4.2.2/docs/upgrade-4.2.1.md)中的插件、模型和环境迁移要求。

- **发行安装器管理的 Docker Compose 部署**在原部署目录按下文操作。
- **由 Desktop 管理的本地或 SSH 部署**在原 Desktop 连接里检查更新，保留项目、模板、挂载和镜像设置。不要用下方安装器覆盖 Desktop 的 `YUKI_LOCAL_IMAGE` 等配置。仅通过 URL 连接时，由服务器管理员升级。
- **开发镜像或自定义部署**先核对实际提交、数据库版本和挂载。已运行同一迁移链 `0191` 的实例无需重建数据库。若数据库更高或来自其他迁移链，请保留能读取它的版本。

## 1. 哪些行为会变化

| 项目 | 升级影响 |
| --- | --- |
| Bot 和 Manager | 标准部署一起更新到 `ghcr.io/yuanyeyoutao/yuki:4.2.2`。沿用原工作区与持久环境 |
| 消息与任务 | 断线后，符合条件的未派发分段可以接续。已确认或结果未知的段不会自动重发。升级前的旧计划不会因此取得发送权 |
| Desktop | Client API 从 revision 21 升至 23，新增原请求回执查询、逐段投递状态与聊天页工作摘要。旧客户端可继续用已有接口，新显示功能需兼容版本 |
| 本机连接器 | 0.10.14 → 0.10.15，设备协议仍为 5。已有协议 5 连接器可继续连接。查询本机 Codex 用量窗口需要实例声明 `rate_limits` |
| 插件与搜索 | Plugin API 保持 10.0。保留原模型、搜索和读页选择。可另选 [DeepSeek Search 或 Fetch](https://github.com/YuanYeYouTao/Yuki/blob/v4.2.2/docs/deepseek-search-bridge.md#外部搜索和读页)，需单独配置密钥，两者都可能计费 |

## 2. 核对部署并备份

确认原目录有 `docker-compose.yml`、`.env.example` 和现用的 `.env`。沿用原 Compose 项目名和所有覆盖文件。平时使用多个 `-f` 时，用 `COMPOSE_FILE` 保留相同顺序。安装器以 `--remove-orphans` 启动，遗漏同项目的自定义服务可能将其移除。核对 Shell 中的 `YUKI_VERSION` 和镜像覆盖。先记录实际数据库路径和版本。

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

1. 记下在途任务、未确认投递和外部操作的原编号。为新镜像、数据库副本和索引构建留出空间。
2. 停止旧 Bot 写入。整套停写备份时执行 `docker compose stop bot manager`。若要复制随附 QQ 服务的数据，再执行 `docker compose stop snowluma`。持久环境可能仍在运行，暂停对备份范围内 HOME 和外部挂载的写入。
3. 在部署目录外保存一份可还原的一致副本。完整保存 `data/`，核对原 SQLite 库、现有 WAL 和 SHM 文件及数据库旁的 `work-protocol/` 都在备份中。一并保存媒体与附件、`.env`、Compose 文件、`webui-config/`、`config/`、`character/`、`plugins/`、`workspace/`、`social-transfer/`、平台数据、命名卷和自定义挂载。记录对应镜像，限制对密钥和备份的访问。环境快照仅覆盖环境根文件系统和 HOME，Bot 数据与 Manager 状态需另存。

## 3. 在原目录运行安装器

Linux 或 macOS

```sh
curl -fsSL https://github.com/YuanYeYouTao/Yuki/releases/download/v4.2.2/install.sh -o install-4.2.2.sh &&
sh install-4.2.2.sh --dir "$PWD" --version 4.2.2
```

Windows PowerShell

```powershell
Invoke-WebRequest -Uri https://github.com/YuanYeYouTao/Yuki/releases/download/v4.2.2/install.ps1 -OutFile install-4.2.2.ps1 -ErrorAction Stop
powershell -File .\install-4.2.2.ps1 -InstallDir (Get-Location).Path -Version 4.2.2
```

安装器按 `SHA256SUMS` 校验部署包，更新发行文件和 `.env` 中的 `YUKI_VERSION`，启动服务并等待就绪。Bot 启动时运行 `yuki init-db`，沿原库自动应用尚未执行的迁移。

| 迁移 | 数据变化 |
| --- | --- |
| `0188` | 给发送回执增加父操作、派发来源和下一段位置，建立待派发和在途索引。旧记录不回填派发依据 |
| `0189` | 新入站回执保存客户端请求编号。旧请求可沿已有完成回执反查，缺少关联时返回 `not_found`，不能据此断定消息未发送 |
| `0190` | 按原执行人、状态和工作编号索引根任务 |
| `0191` | 为启用的 Bot 账号和有目标的工作目录增加索引 |

## 4. 核验运行状态

请将下文的 `10001:10001` 替换为实际的 `YUKI_RUNTIME_UID:YUKI_RUNTIME_GID`。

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

核对两项服务的镜像，确认 `status=ok`、`version=4.2.2`、`database=ok`。HTTP 200 也可能返回 `degraded`。重跑第 2 节的数据库查询，确认仍是原路径且版本为 `0191`。检查平台重连、原任务、附件和工作区。用一条新的测试消息核对回执与客户端显示。

**连接器可单独升级。** 随 Desktop 安装的连接器由 Desktop 更新。手动安装者在原 Python 3.12 环境中使用 Git 升级，保留配对、设备配置和本地日志。让重要的本机命令先结束，再重启原连接器并确认设备在线。

```sh
python -m pip install --upgrade "git+https://github.com/YuanYeYouTao/Yuki.git@v4.2.2#subdirectory=packages/yuki-agent-connector"
yuki-agent-connector --version
```

电脑所有者可私聊发送 `/ai admin agent` 查实例编号，再用 `/ai admin agent limits <实例ID>` 查询该实例的 Codex 用量窗口。这项查询只读原生实例提供的数据，不能查询聊天订阅的账户余额。

## 5. 升级失败或需要回退

启动超时或状态异常时，先用 `docker compose logs --tail 100 bot manager` 核对迁移和运行环境。保持同一数据库只有一个 Bot 写入，不要用 `alembic stamp` 跳过迁移。

**先停止新派发，核对原回执。** 只要 `social_operation_receipts.dispatch_source_json` 仍有非空值，[迁移 0188](https://github.com/YuanYeYouTao/Yuki/blob/v4.2.2/migrations/versions/0188_social_dispatch.py) 就会拒绝降至 `0187`。保留未结依据，在新库上向前修复。不要清空字段、重发未知操作或用旧库覆盖新增消息和授权。

必须恢复时，先停写并保全当前状态。在隔离环境中成套恢复升级前同一时点的数据库、配置、文件、卷与匹配镜像。重新接入平台前，对账切换后的消息、授权、任务、文件和投递回执。恢复数据库无法撤销已发出的消息、费用或外部动作。
