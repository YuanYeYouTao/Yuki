# Yuki 使用与运维帮助

她会做什么、怎么跟她说、谁能用、每个 `/ai` 命令，都写在随包发布的[功能手册](../src/yuki/handbook/pages/)里，一个功能一页，Yuki 自己查的也是这一份。先看[命令一览](../src/yuki/handbook/pages/commands.md)和[设置](../src/yuki/handbook/pages/settings.md)，想知道她怎样运转看[整体组成](../src/yuki/handbook/pages/arch-overview.md)。本页只写部署者在服务器上要做的事。

Yuki 4.2.3 的数据库版本为 `0193`，Client API 修订为 24，设备协议为 5，Plugin API 为 10.0。人物、账号、空间与会话的关系见[当前架构](architecture/canonical-runtime.md)。

从 4.2.2 的 `0191` 升级，请先按 [4.2.3 升级指南](upgrade-4.2.3.md) 停写并备份。`0192` 保存当前群的手动机器人标记，`0193` 让同一次配对请求重投时可以复用原回执。旧回执缺少来源时保持原样。**原有插件需重新发现、审阅、批准并启用**，批准范围现包括清单和 Python 源码。

## 安装与启动

用 [最新稳定版](https://github.com/YuanYeYouTao/Yuki/releases/latest) 的 `install.sh`（Windows 为 `install.ps1`）安装：宿主只需 Docker 与 Compose，安装器配置角色和模型、选沙箱档位并启动全部服务，见[安装说明](install.md)。在原目录重新运行即升级；从 3.9 迁移见 [4.0 指南](upgrade-4.0.2.md)。

源码开发先安装 Python 3.12、uv 和 C 编译器，Python 的 SQLite 须支持扩展加载；平台要求见 [README](../README.md#参与开发)。

```bash
uv sync --all-extras --managed-python
uv run yuki --help
```

命令入口统一为 `yuki`，服务进程使用 `yuki-bot`。引导配置填写模型连接、平台和插件；
密钥输入不回显。Telegram、飞书/Lark 与 QQ 官方 Bot 的凭据只保存在
`webui-config/platforms.toml` 与私有 `platforms.secrets.json`，在 Yuki Desktop「设置 → 平台」
或 `yuki setup` 填写，保存即生效，不写 `.env`。旧部署升级时由
`yuki setup platforms-migrate --deployment-root <目录>` 一次迁移 `.env` 中的旧值。

要给某个人保存[命令密钥](../src/yuki/handbook/pages/command-secrets.md)，在与 Bot 共用数据库和配置目录的服务器上运行
`yuki secret set <Person ID> <名称> --from-env <变量>`。请在本机安全地提供该环境变量，避免把值写进命令行和历史。
配置目录内的 `command.secrets.json` 与模型密钥文件同样需要私密保存，备份时加密并限制访问。恢复旧备份会恢复当时的密钥，必要时重新设置或删除。

日常运维：

```bash
docker compose config --quiet
docker compose up -d
docker compose ps
docker compose logs --tail 200 bot
```

不要提交 `.env`、`data/`、`plugins/` 中的私有数据、Provider 登录目录或任何 Cookie/token。

## QQ Provider

Yuki 不再支持 NapCat，当前附带的 QQ/OneBot v11 Provider 为 SnowLuma。现有 Gateway 抽象保留，
业务 owner 不随网关实现改变。SnowLuma 可以连接不同 QQ；同一 QQ 只能有一条活动连接，
重复连接拒绝新的，不会自动挤掉旧连接。

安装向导只写配置，不执行停止、启动或自动切换。旧部署的 Compose 与 `.env` 不会自动替换，
需要按[旧 NapCat 配置清退](upgrade-3.9.0.md#旧-napcat-部署配置)逐项处理。

配对的管理员在 Yuki Desktop 的电脑窗口选择 **QQ 登入** 查看或接管 SnowLuma 的登录画面。
Bot 在 Compose 内网连接 VNC。SnowLuma 管理页默认在 `http://127.0.0.1:5099`，
由 `SNOWLUMA_WEBUI_BIND_ADDRESS` 控制监听范围。
详见 [SnowLuma 部署](deployment/snowluma.md)。

Provider 合同检查：

```bash
docker compose exec bot yuki gateway doctor --provider snowluma
```

doctor 是只读检查，不发送消息、不调用私有 action，也不输出凭据。

## 模型配置

使用 `yuki setup` 完成初始引导；后续在模型 TOML 中明确选择供应商、协议、
API Base URL、模型与任务路由，通过 `yuki admin model apply` 保存。`apply_mode=restart` 时需重启，再核对 `matches_loaded`。
新增密钥使用 `yuki admin model secret set`，密钥进入服务器私有文件，不回显。
连接配置与命令见[管理 API](architecture/admin-api.md)。

超级管理员可以直接私聊说明要换哪些用途，例如“把自省和夜间整理的主用换到 night，保留备用，聊天不动”。新连接可在同一任务里补充地址、协议、型号和密钥。普通私聊正文会进入模型和历史，需要隐藏原值时请用私聊 `/ai secret` 专用命令，保存后撤回平台原消息。

用 `/ai admin model inventory` 核对已保存和运行中的配置、缺失能力及重启要求。用 `/ai admin model provider` 查预设，已有连接可以添加型号、调节思考程度或指定画图和改图模型。用 `/ai admin help model` 查看命令，例子见[模型手册](../src/yuki/handbook/pages/models.md)。

用 ChatGPT 订阅代替 API Key 见[手册的 ChatGPT 订阅](../src/yuki/handbook/pages/chatgpt-plan.md)。登录后在私聊用 `/ai admin model provider plan subscription <型号> <账户>` 配置首个模型，
字段见[ChatGPT 订阅连接](architecture/model-providers.md#chatgpt-订阅连接)。

画图可以复用参与自动选择的 API 连接。用 `/ai admin model image` 查看当前选择和备用，实际能否出图取决于接口、型号和密钥权限。单独添加供应商会保留原来的画图选择。
所有能和 Yuki 聊天的人都可以用，费用以供应商账单为准。指定模型或备用供应商时，用 `/ai admin model route image_generation <配置名> [备用配置名…]`。
Azure 需要显式指定，只有 ChatGPT 订阅无法画图。见[画图](architecture/drawing.md)。

语义观察不是聊天模型。`yuki admin model show` 会列出 `jev`、`tencent_jev`、`aliyun_decision` 和 `custom`。用 `yuki admin model semantic use` 选定一条连接；需要新钥匙时加 `--from-env`，连接和钥匙同一次保存。没有语义段时仍使用 `SEMANTIC_PARTICIPATION_API_KEY` 和 `SEMANTIC_PARTICIPATION_MODEL`。省略该段的模型保存会留下原段，提交空段才回到这两个环境变量。模型名和地址按所填的保存，程序不另设版本。保存不请求供应商。

验证一项新连接时：

1. 用 `yuki admin model show` 读取当前配置与 revision；先只修改主对话的路由。
2. 通过 `yuki admin model apply <file> --revision <revision>` 应用并确认返回的实际状态。
3. 在明确授权的测试会话发送消息，按需测试图片与工具；用 `yuki admin trace turn <id>` 查询原轮次，
   用 `yuki model stats` 查看原调用记录。配置保存本身不调用模型。
4. 需要恢复时，用同一入口将路由改回并确认应用。

支持 Chat Completions、Responses、Claude Messages 和原生 Gemini GenerateContent；
思考、图片、工具、结构化输出与缓存取决于所选连接。真实密钥和上游可用性通过实际请求验证。
Google 搜索沿显式搜索连接与 `search_mode="bridge"`，不根据消息内容暗中切换 Provider。
用量是 Yuki 入账记录，不是供应商账单。

主 Agent 在启动时冻结工具合同，执行处按当前 Principal 核验授权。Provider 直接声明部署内固定完整工具清单。
Capability 决定 metadata、外部 ID、正文、mutation 与 destructive 操作的不同权限。

管理 CLI 通过 Bearer API 调用原领域服务，权限来自服务器 operator 声明；
QQ 管理仍使用 `/ai`。当前范围见[管理 API](architecture/admin-api.md)。

高风险边界：

- 不开放任意 OneBot action、plugin arbitrary run 或 raw SQL。
- 数据库 URL、token、Cookie 和 API key 不可读回。
- `/healthz` 只返回公开瘦健康载荷。
- 管理审计、路由和内容查询必须经过对应 Capability。

聊天里用 `/ai help` 查看当前可用命令；实际授权以执行处的当前 Principal、会话和运行配置为准。

## Plugin API 10.0

升级前先核对已部署插件。9.x 及更早版本不会加载，适配后须重新发现、批准和启用。插件使用内部Person、Space、Conversation和event ID，真实原生引用读取可空 `native_message_id`；旧 `CurrentMessage.message_id`已删除。人物提及保留原位快照，插件配置使用 `plugin.config.read/write`，主Agent任务使用 `agent.run`。独立模型会话为 `plugin.agent_session.v2`，保留连续历史和真实模型请求预算。实际权限按原manifest批准和当前调用来源核验。

插件发布的主动事件继续以独立 `external_event` 落账，不伪装成真人聊天。插件若请求 Yuki
点评，只会创建可靠 WakeupRequest；Worker 加载该 canonical Conversation 与普通聊天完全相同的
compact 检查点、raw history、本轮资料、Prompt compiler、工具合同和模型 profile，再把当前事件摘要作为
唯一的临时 user 尾部。这个提醒不写入 history；成功发送的 Yuki 主动消息会用
`caused_by_event_id` 指向来源事件。compact 不删除这些原件，也不改变唤醒任务的来源、授权或回执。
工具执行继续核验该提醒的真实来源、当前授权与目标范围。

开发入口：

- [Plugin 开发索引](plugin-development/index.md)
- [架构](plugin-development/architecture.md)
- [权限与安全](plugin-development/security.md)
- [Plugin API 10.0 迁移](plugin-development/api-10.0-migration.md)
- [Plugin API 9.0 消息身份迁移](plugin-development/api-9.0-migration.md)
- [Plugin API 8.0 自动化历史迁移](plugin-development/api-8.0-migration.md)
- [更早的 Plugin API 7.0 迁移](plugin-development/api-7.0-migration.md)

## 数据与升级

源码升级到 `0186` 后，未开启语义参与的群不再产生自主提议。开放群的普通接话、明确呼叫、已有任务和定时 SELF 按原设置处理。原选择、历史回执与回退边界见[语义参与迁移](architecture/semantic-participation.md#迁移与验收边界)。

使用支持一键更新的 Desktop 时，先在「设置 → 连接 → 更新 Yuki」为对应连接开启「允许通过私聊更新」。私聊问“有哪些能更新”，再指定“只更新连接器”或“把可以更新的一起更新”。安装端回报结果后，可以问“上次更新好了吗”。只有网址配对的服务器仍需由主机管理员升级。

从 4.2.1 升级还请查看 [4.2.2 升级指南](upgrade-4.2.2.md) 中关于投递记录和回退的说明。从 4.2.0 升级请一并阅读 [4.2.1 升级指南](upgrade-4.2.1.md)，核对电脑文件共享范围。独立插件需要适配 [Plugin API 10.0](plugin-development/api-10.0-migration.md) 并重新批准。检出源码的版本见[架构索引](architecture/README.md#版本与升级)。从 4.1.0 升级请先读 [4.2.0 升级指南](upgrade-4.2.0.md)。从 4.0.2 升级还要更新本机连接器和平台配置，见 [4.1 升级指南](upgrade-4.1.0.md)。

历史 `0048` bridge 仍按数据库真实来源处理，不能通过手工 stamp 跳过。`0097` 退役 Genie 表前需保全原 Work、发送回执及被引用音频；这些材料不是可随意删除的缓存。

升级前停止实际写入本次数据库与备份目录的进程，并按同一时点备份：

- `yuki.db`
- `yuki.db-wal`
- `yuki.db-shm`
- 配置、Compose 文件、镜像 digest 和 Provider 登录目录
- 宿主插件、协议对象、工具 artifacts、持久 Work 证据及被引用音频

旧镜像无法直接使用 `0193`。降回 `0191` 会丢失新增的机器人标记和配对去重依据。只要有记录保留了 `dispatch_source_json`，`0188` 就会拒绝降至 `0187`。`0097` 与 `0102` 也会拒绝丢失事实的降级。请保留新消息、文件和回执，优先向前修复。不要手工标记版本、删除投递依据或单独换回旧数据库。
备份、切换和核对步骤见 [4.2.3 升级指南](upgrade-4.2.3.md)。

## 故障排查

按现象找是哪一层，见手册的[出问题先看哪里](../src/yuki/handbook/pages/arch-troubleshooting.md)。下面是要在服务器上查的几项。

### 私聊可用但群聊不回复

检查：

1. Space 是否启用，SpaceBinding 是否为 `active`。
2. Yuki 账号的 AccountAssignment 是否为 `active`、允许 ingest，Provider 是否真实在线。
3. 群 ingest 路由是否暂停，所指 Presence 是否与当前入站账号一致。
4. 冷路由或恢复所需的群成员探针是否成功；已认证且同一路由的普通入站无需逐条重查。
5. 检查原生提及是否指向当前 Yuki、是否回复她或用当前名字或别名直接呼叫她。这些情况在群启用后可直接触发。其余消息再查群策略的 `require_mention` 和自主参与配置。

群内超级管理员发送 `/ai off`（即 `/ai admin group current disable`）关闭当前群，发送 `/ai on`（即
`/ai admin group current enable`）恢复。两者改的是同一个 Space `enabled`，不另存状态。关闭后该群
的普通消息、@ 与前缀呼叫、`/ai` 命令、插件直达命令与 `/ai plugin run` 都不入账、不执行，超级管理员
也没有聊天例外；插件 `messages.send_*`、`onebot.send_*`、通知与后台回合发往该群时被拒绝。已接纳
的 Work、已有发送回执和原事件保持原样。只有超级管理员的 `/ai on` 仍在群内处理；非超级管理员发送 `/ai on` 与其他入站一样静默拒绝。
恢复的具体行为见[身份与群接入合同](architecture/canonical-runtime.md)。按原内部编号查询路由与归属，不手工改库或复活已结束的账号阶段。

### Provider 已登录但没有连接

```bash
docker compose --profile snowluma ps --all
docker compose logs --tail 200 snowluma
docker compose logs --tail 200 bot
```

若看到 `provider_conflict`，先停止旧 Provider并等待 Registry 注销。同一 QQ 的新连接不会挤掉旧
连接。

### 回复很慢

分别检查 Gateway 延迟、模型首 token、工具循环、Web/插件调用、Main compact 请求、Memory worker
和发送回执。不要只根据最终回复时间判断网络不稳定。管理健康可提供分类状态，但不包含 secret
或模型 reasoning。

### 数据库升级失败

不要继续启动 Bot。保留日志和故障现场，确认快照 checksum，然后按升级指南判断来源是否满足
historical 0048 bridge。pre-3.8 数据库不能通过关闭检查强行启动。

## 发布与版本

当前版本见 [4.2.3 发布说明](releases/v4.2.3.md)。[版本化 Docker Release](operations/versioned-docker-release.md) 说明如何检查标签和主线提交、验证镜像与部署包、测试迁移及重启。PR 的 Quality 检查覆盖源码与测试。
