# Yuki 4.2.1 升级指南

<!-- release-baseline: version=4.2.1 schema=0187 -->

[English](https://github.com/YuanYeYouTao/Yuki/blob/v4.2.1/docs/upgrade-4.2.1.en.md) · [发布说明与完整 PR 清单](https://github.com/YuanYeYouTao/Yuki/blob/v4.2.1/docs/releases/v4.2.1.md) · [下载](https://github.com/YuanYeYouTao/Yuki/releases/tag/v4.2.1)

以下命令适用于使用发行安装器管理的 Docker Compose 部署。从 **4.2.0** 升级时，在原目录运行 **4.2.1 安装器**。Desktop 管理的部署请在兼容的 Desktop 中检查更新，保留原项目、模板和 Manager。本机部署可能指定了 `YUKI_LOCAL_IMAGE`，请勿直接套用下面的安装命令。新安装见 [README](https://github.com/YuanYeYouTao/Yuki/blob/v4.2.1/README.md#安装)。更早的版本请先看 [4.2.0 升级指南](https://github.com/YuanYeYouTao/Yuki/blob/v4.2.1/docs/upgrade-4.2.0.md)及其中的前置迁移。

## 1. 升级前核对权限、费用和停机影响

| 项目 | 4.2.0 | 4.2.1 |
| --- | --- | --- |
| Bot 和 Manager | 4.2.0 | 一起更新到 `ghcr.io/yuanyeyoutao/yuki:4.2.1` |
| 数据库 | `0181` | Bot 启动时自动执行 6 个迁移，到 `0187` |
| Client API | revision 19 | revision 20 新增 `/client/v1/computer-access`，21 新增 `/client/v1/updates` 下的更新接口 |
| 本机连接器 | 0.10.11 | 0.10.14，设备协议仍为 5 |
| Plugin API | 9.0 | 10.0，旧插件须适配并重新批准 |

**电脑文件共享。** 如果用过中间开发版的“只收文件”，请在更新前检查已发出的 `receive_files` 授权和机主的 `~/Yuki-Received`。原授权现在也允许对方读取和取回该目录里的**所有文件，包括别人放入的文件**。不愿共享的文件先移出，或撤销相应授权。机主关闭“完整访问”也会阻止传入和取回。撤销不会删除已收到的副本。此授权不开放目录外文件、命令或屏幕。

**Agent 共享。** 文件与 Agent 的授权彼此独立，升级不会把一种转换成另一种。另查 `/client/v1/agent-shares`。被授权人能使用实例上已登录的账号，新会话省略范围时默认为完全访问。接续时默认沿用原范围，机主仍负责原生资源审批。详见[两类授权](https://github.com/YuanYeYouTao/Yuki/blob/v4.2.1/docs/architecture/client-api.md#让别人和我的电脑互传文件)。

**群聊和插件。** 自主接话现在只靠启用的语义控制器。控制器关闭或观测失败时不再用本地评分接话。直接呼叫、同名选择不变。记录每个插件的 ID、配置、已批权限和启用状态。Host 在导入前拒绝旧清单，已安装的旧插件会变成 `invalid`。按 [Plugin API 10.0 迁移指南](https://github.com/YuanYeYouTao/Yuki/blob/v4.2.1/docs/plugin-development/api-10.0-migration.md)移除评分注册、权限和拒绝事件订阅，保留插件 ID，更新 `plugin_api = "10.0"` 和 `yuki_requires`，用目标版本的 `yuki plugin validate <路径>`、`yuki plugin test <路径>` 检查可信插件。升级后按第 5 节重新批准。

**记忆和费用。**

- 每小时提取和历史重建已移除。自省写入新经历，Dream 先从新经历沉淀长期记忆，再整理相似记忆。这两步共用每次运行的请求和簇预算，`MEMORY_DREAM_MAX_MODEL_CALLS_PER_RUN` 与 `MEMORY_DREAM_MAX_CLUSTERS_PER_RUN` 的默认值均从 24 升到 48。结构修复重试计入同一请求预算，画像、目录等收尾另计。旧 `.env` 明写的 24 继续生效。关闭 `MEMORY_DREAM_ENABLED` 也会停掉夜间沉淀。
- **向量服务会收到哪些内容。** [向量模板](https://github.com/YuanYeYouTao/Yuki/blob/v4.2.1/docs/architecture/memory-v2-embedding.md)缺省改用 v2，保留正文和查询里的金额、日期、订单号等数字。要沿用 v1 的 5 至 20 位数字遮盖，在现有 `[embedding]` 段保留或设置 `document_template_version = 1`。没有该段时用 `MEMORY_EMBEDDING_DOCUMENT_TEMPLATE_VERSION=1`。请在首次启动或离线迁移前选定。切换模板会按新配置补建向量，可能产生费用，原向量和记忆保留。
- 没有显式 `image_generation` 路由时，可自动使用已有的兼容画图连接。能与 Yuki 聊天的人都可能触发付费画图。用 `/ai admin model image` 核对。`VISION_MAX_FRAMES_PER_TURN` 默认从 16 升至 32，旧显式值保留。任务异常通知发起人通常另用两次模型请求。每个会话升级后的第一次请求会重建提示缓存。

**工作环境。** 从 4.2.0 首次启动时，Manager 为旧环境拍快照并重建一次容器，以挂载真实的 `/workspace`。工作区和已装软件保留，`/tmp` 会清空，请提前移出要保留的文件。正在执行的环境命令会中断，不会自动重跑。先让重要命令结束，确认磁盘能容纳快照。

## 2. 记录版本并备份

在原目录沿用项目名、挂载和完整的 Compose 文件顺序。平时用多份 `-f` 时，用 `COMPOSE_FILE` 指定同一组文件。安装器使用 `--remove-orphans`，遗漏同项目的自定义服务可能将其移除。把自定义改动保存在覆盖文件里，核对 Shell 的 `YUKI_VERSION` 及镜像覆盖。下文 `10001:10001` 请按实际 `YUKI_RUNTIME_UID:YUKI_RUNTIME_GID` 替换。

停写前检查实际库。若开发版已超过 `0187` 或使用不同迁移链，保留可读取该库的版本。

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

1. 保存仍需查阅的历史重建计划、候选和审核记录。若要保留环境容器内安装的软件，先让重要命令结束，通过 Desktop 或请 Yuki 拍整机快照，确认状态为 `ready`。默认只保留一份，升级时的新快照可能替换旧快照。
2. 执行 `docker compose stop bot manager`，使用随附 QQ 服务时另执行 `docker compose stop snowluma`。环境容器仍会运行，另行暂停对 HOME、数据库和外部挂载的写入。
3. 在部署目录外保存一致副本，包含 `data/` 下原库、WAL 和 SHM、`.env`、Compose 及覆盖文件、`webui-config/`（包括模型 TOML 和密钥文件）、`config/`、`character/`、`plugins/`、`workspace/`、`social-transfer/`、平台数据、外部挂载、命名卷及对应镜像。备份整机快照时一并保存 `yuki-environment-snapshot:<id>` 镜像、`yuki-sandbox-snapshots` 卷内的 HOME 副本及 `<id>.complete` 标记和 Manager 状态。限制备份访问并核对能否还原。环境快照只含环境的 rootFS 和 HOME，不能恢复 Bot 数据库或 Manager 记录。

## 3. 核对旧模型档案

升级保留 `webui-config/model_profiles.toml`。先对照[旧向导配置说明](https://github.com/YuanYeYouTao/Yuki/blob/v4.2.1/docs/install.md#旧向导生成的模型配置)检查以下三项。

- **Flash 记忆模型。** 旧向导可能设置 `function_tool` 却没声明 `tools`。聊天能启动，自省或 Dream 会在发请求前失败。核对 `memory_self_reflection`、`memory_dream` 的主备。主模型选 `function_tool` 时主备都要支持并声明 `tools`，选 `json_schema` 时都要支持并声明 `structured_output`。若专用档案的主备均能用普通文本返回 JSON，可设 `structured_output_mode = "text_json"`。改共享档案前核对其他用途。
- **Responses。** 旧向导可能写入 `provider = "deepseek"`，这会省略 `tool_choice`。只在确认实际使用通用 Responses 网关时改为 `provider = "openai_compatible"`。
- **搜索。** 已存的 `search_connection` 优先于全局设置。要让当前聊天模型恢复自动选择，升级后由超级管理员私聊发 `/ai admin model route search auto`。保留其他用途依赖的连接。

**仅旧来源需要离线迁移。** 如果语音转写原来借用聊天连接，或仍依赖旧聊天参数和分散在环境中的独立连接，停写备份后、启动新 Bot 前，用 **4.2.1** 镜像运行 `yuki admin model migrate-legacy` 完成[一次性迁移](https://github.com/YuanYeYouTao/Yuki/blob/v4.2.1/docs/upgrade-model-config-20261031.md)。新运行时不再按聊天型号选择转写连接。先在原 `.env` 将 `YUKI_VERSION` 改为 `4.2.1`，其余来源保持原样，确认以下第一条输出的 Bot 镜像版本正确，再继续。

```sh
docker compose config --images
docker compose pull bot
docker compose run --rm --no-deps -T --user 10001:10001 --entrypoint yuki bot admin model migrate-legacy
```

迁移保留现有独立段（含显式关闭），会写配置并清退已迁移的旧覆盖。核对退出码为 0、`ok=true`、`revision`、`migrated` 和 `migrated_profiles`，再从实际来源移除 `consumed_env_fields` 中列出的旧变量。若 `partial=true`，配置可能已经保存，先比对版本、文件和旧覆盖，再处理未完成部分。

## 4. 在原目录升级

Linux 或 macOS

```sh
curl -fsSL https://github.com/YuanYeYouTao/Yuki/releases/download/v4.2.1/install.sh -o install-4.2.1.sh &&
sh install-4.2.1.sh --dir "$PWD" --version 4.2.1
```

Windows PowerShell

```powershell
Invoke-WebRequest -Uri https://github.com/YuanYeYouTao/Yuki/releases/download/v4.2.1/install.ps1 -OutFile install-4.2.1.ps1 -ErrorAction Stop
powershell -File .\install-4.2.1.ps1 -InstallDir (Get-Location).Path -Version 4.2.1
```

安装器按 `SHA256SUMS` 校验下载的部署包，更新发行文件和 `.env` 的 `YUKI_VERSION`，启动服务并等待就绪。Bot 启动时通过 `yuki init-db` 应用以下迁移。

| 迁移 | 对已有数据的影响 |
| --- | --- |
| `0182` | 删除旧提取队列、历史重建表及 `memory.rebuild_*` 覆盖。保留聊天和正式记忆。新队列从空开始，升级前的经历不补读。旧 `memory_extraction` 路由会跳过，下次保存时移除 |
| `0183` | 新建按人授予的设备访问表，不从 Agent 授权复制权限 |
| `0184` | 新建技能、版本、安装和发布目录表及记忆写入时间索引，模型调用新增原路由首选和上游报告费用 |
| `0185` | 记录新请求使用的订阅账号和估算额度，不按今天的配置回填旧请求 |
| `0186` | 原 `legacy` 控制器改为 `off`，保留总开关、语义开关、已接纳的运行和回执。清除评分阈值、批量上限和在场窗口的旧覆盖 |
| `0187` | 保存配对安装端提供的更新清单、本人选中的操作和执行结果。升级不会替任何设备开启更新权限 |

## 5. 核验、恢复插件和更新连接器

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

- 核对两个服务的镜像和 `status=ok`、`version=4.2.1`、`database=ok`。重跑第 2 节的数据库命令，确认路径相同、版本为 `0187`。检查平台、Desktop、工作区和一条获准的测试消息。
- 超级管理员私聊发 `/ai admin model inventory`，核对主备、`missing_capabilities`、`matches_loaded` 和单独的 `semantic_matches_loaded`。只改档案或路由可对新请求热生效。向量、独立视觉、语音、独立搜索或其有效密钥变化会使整批配置等待重启。回执为 `apply_mode=restart` 时执行 `docker compose restart bot`，改过 `.env` 或 Compose 则用 `docker compose up -d --no-deps --force-recreate bot`。重查实际加载状态，已开始的任务保留原主备顺序。
- 保存成功只说明已写入。用 `/ai admin memory self-reflection status`、`/ai admin memory dream list` 和 `/ai admin memory embedding status` 检查实际执行和向量队列。普通私聊明文会进入模型上下文和历史。需要入站隐藏的密钥用私聊 `/ai secret`，保存后撤回平台原消息。

在 Docker 主机的部署目录还可以做一次本地严格校验。它能报告聊天启动时允许保留的模型能力缺项，不发付费请求。

```sh
docker compose run --rm --no-deps -T --entrypoint yuki --volume "${PWD}:/deploy:ro" bot setup validate --deployment-root /deploy
```

**插件。** 独立安装的插件需在原目录自行替换。以下示例使用容器中已有相应权限的 operator。先发现并检查。即使只改了清单版本，哈希也会变化，新清单进入 `pending_approval`。

```sh
docker compose exec -T bot sh -c 'YUKI_CONTROL_CREDENTIAL="$YUKI_CONTROL_OPERATOR_TOKEN" yuki plugin discover'
docker compose exec -T bot sh -c 'YUKI_CONTROL_CREDENTIAL="$YUKI_CONTROL_OPERATOR_TOKEN" yuki plugin inspect com.example.hello'
```

将示例 ID 换成实际 ID。仅在核对代码和权限后按需批准，每项权限各写一个 `--permission`。以下示例只批准命令注册。启用后核对配置、私有存储和实际运行状态，后台服务另查原授权。

```sh
docker compose exec -T bot sh -c 'YUKI_CONTROL_CREDENTIAL="$YUKI_CONTROL_OPERATOR_TOKEN" yuki plugin approve com.example.hello --permission command.register'
docker compose exec -T bot sh -c 'YUKI_CONTROL_CREDENTIAL="$YUKI_CONTROL_OPERATOR_TOKEN" yuki plugin enable com.example.hello'
docker compose exec -T bot sh -c 'YUKI_CONTROL_CREDENTIAL="$YUKI_CONTROL_OPERATOR_TOKEN" yuki plugin inspect com.example.hello'
```

**本机连接器。** 协议 5 的旧连接器仍能连接。放文件需 0.10.12，取回需 0.10.13，0.10.14 修复了观察 Claude 时将空闲误认作完成的问题。Desktop 管理的连接器通过兼容的 Desktop 更新。独立安装在原 Python 3.12 环境中使用 Git 更新。

```sh
python -m pip install --upgrade "git+https://github.com/YuanYeYouTao/Yuki.git@v4.2.1#subdirectory=packages/yuki-agent-connector"
yuki-agent-connector --version
```

保留原配对、设备配置和本机 journal，待本机命令结束后重启原连接器，确认版本为 0.10.14 且设备在线。

首次升级仍需使用原安装方式。配套 Desktop 在「設定 → 連線」为当前连接启用后，可私聊检查并选择更新。超级管理员可更新原来由 Desktop 管理的本机或 SSH 部署。只有网址配对时由主机管理员更新。若安装期间断线，先按原请求查结果，避免重复安装。

## 6. 故障与还原

若等待超时或健康状态为 `degraded`，先查 `docker compose logs --tail 100 bot manager`，核对迁移、快照和工作环境进度。不要启动第二个 Bot 写同一数据库。

优先保留当前数据和回执修复。`0182` 删除的数据无法靠降级重建，`0186` 中“总开关开、控制器关闭”的状态也可能无法降级。不要用 `alembic stamp` 跳过迁移或让 4.2.0 接管新库。必须还原时先停写、另存当前状态，在隔离位置恢复升级前同一时点的库、配置、插件、挂载、卷和镜像。对照升级后的消息、文件、任务和投递回执，再恢复接入。还原无法撤销已发送的消息、已发生的费用或外部操作，结果未知的操作先查原回执。
