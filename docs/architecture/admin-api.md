# 管理 API 与 CLI

管理入口为原 Bot HTTP 服务的 `/admin/v1`。`yuki admin` 与在线
`yuki plugin` 调用这个入口，不启动另一个 Bot 或直接写运行中的数据库。
CLI 的 `ADMIN_API_URL` 默认 `http://127.0.0.1:8080`；它只决定客户端连接地址，
HTTP 监听与部署端口继续沿原服务器配置。

Compose 将 `webui-config/` 可写挂到 `/app/webui-config`，`scripts/start.sh` 启动时把它
交给 Bot 运行用户；管理 API 在这个既有路径保存模型连接与其 secrets。

## 身份与权限

服务器通过 `CONTROL_OPERATORS_FILE` 读取 operator TOML，格式见
[`config/control-operators.example.toml`](../../config/control-operators.example.toml)。
实际 token 放在声明所指的服务器环境变量中。CLI 从 `YUKI_CONTROL_CREDENTIAL`
取得同一凭据，以 `Authorization: Bearer …` 逐次认证。未配置 operator 时不产生 operator 身份；
operator 角色只作描述，能力逐项声明。operator 凭据本身不能作为聊天设备发言。

超管人物的个人聊天设备可用现有 `purpose=chat` token 调用同一管理 API，能力等于
`SUPERUSER_CAPABILITIES`；普通人物仍按逐项能力返回 403，connector token 不接受。
此身份沿 `ControlAccess.principal_for_person` 使用原 Person 和 `PrincipalSource.PLATFORM`，
并携原设备 ID 供原执行处复核设备撤销、原 Person／当前根 Person 的有效性和当前超管资格。
它不是 operator 凭据，不获得 operator 独有能力，也不要求重新配对或另领 token。
认证先核 operator，只有 `UNAUTHENTICATED` 才尝试聊天设备；已识别 operator 的停用或能力不足
保留原拒绝。设备 token 泄露会暴露其当前 Person 的管理能力，应按原设备入口撤销。

旧浏览器管理入口、前端与旧控制面查询层已从源码退役。管理 API 使用同一个模型文件服务
与原领域服务，不创建浏览器登录会话，也不需要 Cookie 或 CSRF token。

## 方法与 CLI

[HTTP 路由与请求模型](../../src/yuki/admin_api/http.py)使用 UUID4 `request_id` 标识命令。版本化操作另带非负整数 `expected_revision`，身份类例外见下文。主体由凭据解析。
返回 `data`；命令含 `success`、资源 ID、revision、审计 ID 与公开结果，外部命令可含原 operation。
`GET /operations/{id}` 对原 control 回执另投影其 `expected_revision`（旧非 CAS 请求可为 null），
供可信调用方携原 UUID 和原 CAS 重放原命令；操作类型、目标及内容仍由原命令指纹校验，不根据当前 revision 猜测。

| 方法 | CLI／消费者 | 权限 |
| --- | --- | --- |
| `GET /health` | `admin health` | `control.health.read` |
| `GET /operations/{id}` | `admin operation <id>` | `control.operation.read` |
| `GET /traces/{turn\|work\|event}/{id}` | `admin trace <kind> <id>` | `control.execution.metadata.read`；`content=true` 另需 `control.execution.content.read` |
| `GET /persons`、`GET /bindings`、`GET /presences`、`GET /works` | 各领域 `list --after <cursor> --limit <n>` | 对应人物/绑定/Presence/Work 读取能力 |
| `GET /presences/{id}`、`POST /presences/{id}` | `admin presence show\|enable\|disable\|ingest` | `identity.presence.read\|set_ingest` |
| `POST /presences` | `admin presence register` | `identity.presence.register` |
| `POST /presences/{id}/unregister` | `admin presence unregister` | `identity.presence.unregister` |
| `POST /presences/{id}/transfer` | `admin presence transfer <id> --to-person <id>` | `identity.presence.transfer` |
| `POST /bindings/{id}/unbind` | `admin binding unbind <id>` | `identity.binding.unbind` |
| `GET /works/{id}` | `admin work show <id>`，含当前 revision | `control.work.read` |
| `POST /persons/{id}/enable`、`POST /bindings/{id}/enable` | `admin person\|binding enable` | `identity.person.enable\|identity.binding.enable` |
| `POST /persons/{id}/superuser/{grant\|revoke}` | `admin person superuser grant\|revoke <id>` | `identity.person.superuser` |
| `POST /persons`；`GET /persons/{id}`；`POST /persons/{id}/disable` | `admin person create\|show\|disable` | 对应 `identity.person.create\|read\|disable` |
| `POST /persons/{id}/bindings`；`GET /bindings/{id}`；`POST /bindings/{id}/disable` | `admin binding attach\|show\|disable` | 对应 `identity.binding.attach\|read\|disable` |
| `POST /persons/{id}/client-pair`；`POST /devices/{id}/revoke`；`POST /devices/{id}/delete` | `admin client pair --person <id>`；`admin client revoke <id>`；`admin client delete <id>` | `identity.client.pair\|revoke`（删除只接受已撤销的聊天设备，沿用 revoke 资格） |
| `POST /bindings/{id}/transfer` | `admin binding transfer <id> --to-person <id>` | `identity.binding.transfer` |
| `POST /persons/{id}/forget` | `admin person forget <id>` | `identity.person.forget` |
| `POST /persons/{id}/merge`；`POST /persons/{id}/rename` | `admin person merge <id> --to-person <id>`；`admin person rename <id> <name>` | `identity.person.merge\|rename` |
| `GET /plugins`、`GET /plugins/{id}` | `plugin list\|inspect\|permissions`、部署向导 | `control.plugin.read` |
| `POST /plugins/{id}/actions/{discover\|approve\|enable\|disable\|doctor}` | 同名 `plugin` 命令、部署向导 | `control.plugin.mutate` |
| `GET /plugins/{id}/configuration`；`POST` 同路径 | `plugin configuration\|configure` | `control.plugin.config.content.read\|mutate` |
| `GET /plugins/{id}/observe` | `plugin observe` | `control.plugin.config.content.read` |
| `POST /plugin-outbox/{id}/retry` | `plugin retry-outbox` | `control.plugin.mutate` |
| `GET /models`；`POST /models/apply`；`POST /models/secrets` | `admin model show\|apply`、`admin model secret set`、`admin model semantic use` | `control.config.file.content.read\|mutate` |
| `POST /models/test`；`POST /models/discover` | 保存前或已保存连接的显式探测 | `control.config.file.mutate` |
| `GET /models/oauth`；`POST /models/oauth/{account}/{login\|complete\|logout}` | `admin model oauth status\|login\|logout`，见[ChatGPT 订阅连接](model-providers.md#chatgpt-订阅连接) | `control.config.file.content.read\|mutate` |
| `GET /models/stats` | 按明确时间范围、原用途与真实供应商/模型读取调用统计 | `control.config.file.content.read` |
| `GET /platforms`；`POST /platforms/apply` | Yuki Desktop「设置 → 平台」，见[聊天平台凭据](#聊天平台凭据) | `control.config.file.content.read\|mutate` |
| `GET /character`；`PATCH /character` | `admin character show\|update` | `control.character.read\|mutate` |
| `GET /character/soul`；`PUT` 同路径；`POST /character/soul/reload` | `admin character soul show\|set\|reload` | `control.character.read\|mutate` |
| `POST /works/{id}/{cancel\|resume}` | `admin work cancel\|resume` | `control.work.mutate` |

解绑、登记 Presence、注销 Presence 及将 Presence 转给 Person 的四项能力不在 [SUPERUSER_CAPABILITIES](../../src/yuki/admin/control_resolution.py) 或示例 operator 的授权集内。实际调用需要显式具有相应能力的 operator。启停与接入资格走 `POST /presences/{id}`，不能替代上述操作。

健康投影分别报告 enabled、running、healthy 和检查时间；没有健康证据时为 null。平台行另带
网关 owner 记录的 `last_error_category`（没有 owner 时为 null）。
角色名称与单 SOUL 沿同一领域服务发布，保原 UUID、profile revision、文件 CAS 和实际生效结果；
不会编辑工具或授权规则，也不重写已付请求。个人客户端的共享资料／头像写入与 SOUL 原文读取、修改和重载使用 Person 当前超管资格；旧 character owner 授予入口已退出，历史授权行与回执保留且不自动升级。operator 的独立控制凭据及能力不因此改变。
平台项来自已登记 Provider 的平台声明、实际 Presence 与原生网关 owner，公共 `/healthz`
的 `gateways` 与管理健康行复用同一事实投影。已停用或结束的 Presence 仍保留其平台项；
无 owner 的平台按 active Presence 是否存在及其与已绑定连接的交集判断运行和健康；没有
active Presence 时健康未知。物理连接另按实际 registry 状态读取。旧 `onebot_connected`、
`telegram_gateway` 字段保留原形状；未知健康证据保持 null。数据库分别报告 reader 可读与 writer 接受写入。
公共 `llm_configured` 读取当前 `chat_agent` 路由及其 Pool 的已配置事实，支持显式 Profile、
sidecar 密钥及注入客户端；健康检查不创建模型调用，也不返回密钥。
聊天 status 显示当前 Conversation 所在平台连接与 `chat_agent` 当前选中 Profile 的模型。
轨迹查询使用内部事件 ID 与原 turn/Work ID，按有效期过滤，使用 `after` 与 `limit`
续读；正文单独授权。它不读取私有恢复 journal，也不制造恢复或重新发送资格。

插件的 `manifest_hash` 绑定规范化清单和插件目录的 Python 源码，取值范围见[插件清单](../plugin-development/manifest.md#哈希与重新批准)。
本地审阅的版本与服务端 `inspect` 结果核对后，可以用 `plugin approve --revision` 提交所见记录版本。
批准后启用时使用批准回执中的新版本。清单或源码变更时重新发现和审批，单独停用再启用同一版本不改原批准时间。

[身份操作](../../src/yuki/admin/operations/identity.py)按下列对象核验版本。归属阶段的状态见[主体与身份](canonical-runtime.md#永久主体与身份)。

- 创建 Person 时 HTTP 传 `expected_revision=0`，CLI 自动填入。新 Person 的 revision 为 1。
- 挂接外部账号用当前 Person 的 revision。无归属时新建 Binding，同人重复关联返回原阶段，保留停用状态。已有其他人或 Yuki 的未结束归属时返回 `binding_ambiguous`。
- `POST /presences` 用 `platform`、`external_account_id` 登记 Yuki 账号。无当前归属时省略 `expected_assignment_id` 并传 revision 0。已有归属时同时提供阶段 ID 和该阶段 revision。
- 解绑、注销与 Presence 转移用原阶段的 revision。转移另传 `to_person`。解绑和注销结束阶段，停用仅暂停。
- `POST /bindings/{id}/transfer` 只传 `request_id` 与 `to_person`。换人保留旧阶段与原会话，旧主动路由暂停，未来消息沿新归属。停用的外部 Binding 仍可转移。服务器生成的 App/ACP 账号不能手动挂接或转给他人。
- 配对码、撤销、删除设备、遗忘、人物归并和改名均使用 `request_id`，不传 revision。签发码可选 `purpose=chat|connector`，缺省为 `chat`。

当前超级管理员的聊天设备、获授 `identity.client.pair` 的 operator 可以通过
`POST /persons/{id}/client-pair` 为指定人物代配。签发记录认实际管理主体。兑换 chat 码后，
新设备以目标 Person 身份聊天，使用目标人物的当前权限。connector 码仍只配对电脑。
这项管理能力与原生私聊本人取码的适用入口不同。

配对码明文只返回一次。相同请求重放返回原码 ID 与到期时间，不能取回明文。operator 经
`client-pair` 签发的码 24 小时内有效，一次兑换；安装器与 `deploy/pair.sh` 都走这里。

## 人物归并与名称

`POST /persons` 可带 `display_name`，缺省为空；名称不是主键，允许重名和没有账号。
`POST /persons/{id}/merge {request_id,to_person}` 需 `identity.person.merge`；
`POST /persons/{id}/rename {request_id,display_name}` 需 `identity.person.rename`。
两者调用共同人物领域操作，当前查询解析最终人物，原请求按原 UUID/参数返回原回执。
归并不授予或撤销超管资格：来源当前人物是超管而目标不是时返回 409 `superuser_merge_direction`，
改为把目标并入来源，或先用 `admin person superuser grant`（需 `identity.person.superuser`）授予目标。
归并和改名不创建 App、不切换入口、不重写 Conversation、原事件或已付输入。
`GET /persons/{id}` 同时返回当前 `id`、原查询 `source_person_id`、主名和当前 `revision/enabled`，
另以 `source_revision/source_enabled` 展示该原来源的真实状态。显式 `enable` 使用该来源的
`source_revision`，恢复指定来源并启用当前人物；其他已停用的合并成员、设备与 Binding 保持原状。
disable、超管资格和新账号挂接继续使用当前人物的 `revision`。旧请求重放只返回原回执。
账号真正转给另一人继续用独立 `binding transfer`，不会创建同人关系。

## 回执与效果

数据库命令与结果回执在同一个短事务提交。领域拒绝先回滚领域写入，再登记可缓存的失败。
短写通过 Database 的统一准入进入；跨多次查询的准备使用显式 reader 快照。旧配置审计缺少
row_id 且已随人物归并移动时，merge 配置谱系在 reader 解码，writer 核原审计、当前配置和
实际相关 move 成员及内容，避免把历史扫描留在命令的 savepoint 里。
外部命令先提交原表中的意图，在事务外调用真实 Manager／文件服务，再登记结果。
使用原 `control_command_receipts`，不保存请求正文或密钥。

同一原主体、同一请求号、同一操作与内容返回原结果；换内容返回
`idempotency_conflict`。HTTP 中断或超时保留原请求号，查原回执；CLI 不自动重发。
`admin operation` 同时接受完整 operation ID，或当前管理主体的 request UUID。
`running`／`unknown` 沿原 ID 查证，未知不重发；CLI 遇到未确认结果会停止当前流程，
部署向导不会把它当成插件配置已完成。已确认未写入或整体回滚的失败按原失败回执返回；
效果或回滚仍未确认才保留 unknown。旧 unknown 不自动重试，也不永久阻挡新 UUID 的显式操作；
真实并发由原领域 Manager／文件服务的锁和 revision 裁决，无需清空旧回执。

插件授权、版本检查、启动与停止由原 PluginManager 执行。配置使用已批准安装定义的 schema，首次启用前、停用或启动失败后均可修正，查询不启动插件；
observe 只调用运行中插件的观察合同。通知只允许原领域规则证明可重试的发送前失败；
已发送、未知、处理中或预算耗尽均不重发，已有尝试次数保持不变。

Work 取消与续跑调用 `manage_work`，沿原 revision、执行身份、来源与效果回执处理。failed 的 Work 可以取消（放弃恢复），
详情的 `actions.cancel` 为 true；completed/cancelled 仍返回 `precondition_failed`。

## 模型与重启配置

模型保存调用共享 `ConfigFileService` 原子保存并热应用，返回 `applied` 或实际的待重启状态。
安装向导与模型保存共用搜索默认配置生成：每个主连接用自己的密钥在同一主机另发搜索请求，
官方 DeepSeek 使用独立 Messages 搜索连接，其他 Chat Completions 使用 Responses。已有的显式
关闭、搜索模式、后端和手选连接保留；自定义网关沿实际地址与凭据处理。详见[独立原生搜索](../deepseek-search-bridge.md)。
安装向导（`yuki setup`、桌面端首配）新建连接时发一次可能计费的[纯文字请求](../../src/yuki/deployment_setup/connection_check.py)，只报告有无文字回复、上游提供的用量与错误类别，未提供的用量保持未知，不进入 Yuki 账本。失败仍可保存。
主会话按固定工具合同声明 `tools`。本次检查不验证工具、图片、视频、向量和转写，不按回复内容或型号推定能力或改变输出上限。选用 Flash 时沿主协议为自省和 Dream 配置 `text_json`，不要求工具或结构化输出接口。
安装向导写 `model_profiles.toml` 也只走这一个保存：以向导读取模型文件时的
bundle revision 做比较交换，向导不编辑的 `semantic_observation` 段和服务端 headers 按磁盘原值保留。
确认前文件已被其他入口修改时保存被拒绝，本次不写入任何配置文件，向导重新读取后再确认。
密钥写入 `model_profiles.secrets.json`，可新增或更新已有别名；别名使用合法环境变量名称。
模型文件与密钥 sidecar 共用一个 bundle revision；更新任一文件都会使旧 revision 失效。

模型路由、向量、视觉、语音和外部搜索连接共用同一版本。写文件前解析配置、验证回退目标并准备新资源，成功后在同一事件循环步骤内切换。已经借出的客户端留到使用者释放。未改变的向量连接不重开索引。联网模式跨越 `disabled` 会改变固定工具目录，此时同批模型配置等待重启，语义接话另按自己的加载回执报告。离线设置工具只保存文件。

### 全局与按范围配置

`ConfigSpec.settings_fields` 指向 Settings 与所属领域模型的真实字段，沿用字段约束。`live_settings` 表示进程内共享的全局参数。服务按使用时机读取这些参数，只有持有并发队列、本地缓存或等待唤醒的服务需要订阅对应字段。群和个人偏好、按轮使用的值保持原来的快照优先级。

写入、撤销或回滚时，从同一写事务查询有效覆盖。先验证下次启动的完整组合，再验证当前进程实际可用的组合，避免把待重启地址提前用于当前请求。校验不读 SOUL。最外层提交成功后，同一服务只接收最后一个已验证的结果。回滚的保存点不发布。旧版本标为 `restart_required` 的全局值按当前声明加载，不改原审计记录。撤销启动覆盖后，待重启比较使用环境原值。

插件总开关与目录决定启动时信任的本地代码。环境视觉、语音地址单独修改可能改变现有凭据的发送目标。以上四项仍随进程启动加载。显式独立连接通过有权限的模型管理入口整体切换。

ChatGPT 订阅的令牌在同目录的 `model_oauth_accounts.json`，由 Bot 自己续期，不参与 bundle revision；
登录接口只返回授权地址、状态与用量，不返回令牌、issued client ID 或邮箱。登录与退出不写操作回执：
授权码和回调只能用一次，重试从 `login` 重新开始。退出时 OpenAI 未确认撤销，返回 `revocation_confirmed=false`。
配置文件中的 `api_key_env` 必须引用该别名。聊天 Profile 与语义连接都可以引用它。
读取模型时只返回配置与已配置状态，响应、审计和 TOML 不包含密钥值。
`base_url_env`、`model_env`、`reasoning_effort_env` 只返回变量名，读取不返回它们解析出的地址、
模型或思考强度；任何来自环境的值都不经管理读取或 `/ai admin model show` 回传。
`matches_loaded` 只比较聊天目录。`semantic_matches_loaded` 只比较语义段；`semantic_providers` 是四个可选 provider 的目录，不写入 TOML。

语义观察写在同一份 `model_profiles.toml` 的 `semantic_observation` 段，不进入聊天 Profile，保存时也不创建聊天客户端。`route` 选定一条已保存的连接。`jev` 和 `tencent_jev` 省略地址时分别补上各自的公开 System One 地址，写了地址就按所写的保存。`aliyun_decision` 和 `custom` 必须自己写地址。请求模型和响应修订都按提交原样保存；省略响应修订时与请求模型相同。程序不设默认模型版本。第五个 provider 名、缺少请求模型，或后两家缺少地址时，保存失败。

没有 `semantic_observation` 段时，新观察继续使用进程里的 `SEMANTIC_PARTICIPATION_API_KEY` 和 `SEMANTIC_PARTICIPATION_MODEL`，地址是 Jev 的预设地址，记录的 provider 是 `typesafe`。段一旦存在，环境变量里的模型不再补洞。空路由、未知连接或空密钥不产生新观察，也不改试另一条。普通 `model apply` 省略该段时保留磁盘上的原段；提交空段才删除并回到环境变量。已开始的请求保持进入时的连接。

```sh
yuki admin model show
yuki admin model semantic use --provider jev --request-model <id> --revision <revision>
yuki admin model semantic use --provider tencent_jev --request-model <id> --response-model <id> --from-env NEW_KEY --revision <revision>
yuki admin model semantic use --provider aliyun_decision --endpoint <完整地址> --request-model <id> --revision <revision>
yuki admin model semantic use --provider custom --name custom_example --endpoint <完整地址> --request-model <id> --key-env YUKI_SEMANTIC_CUSTOM_API_KEY --from-env NEW_KEY --revision <revision>
```

`--name` 省略时用 provider 值作为连接名。`--from-env` 在同一次 apply 里把钥匙写入该连接的 `api_key_env`。自定义连接用 `--key-env` 指定这个名字。腾讯公开接口返回的模型修订和请求模型不是同一个字符串，响应修订要按该端点的实际返回值填写。保存不请求供应商。

模型快照包含只读 `provider_presets`、`task_requirements`、`profile_schema` 与
`connection_schemas`；这些目录和 schema 不写回 TOML。`tasks` 是必须有路由的用途，`optional_tasks` 是可以不写的用途（目前是 `image_generation`）。`valid=true` 时 `document` 是可编辑的
`ModelDocument`，`valid=false` 时只报告现有部分投影和解析状态，不能作为可保存文档。

`POST /models/test` 接受 `{profile_id}` 或 `{draft_profile, api_key?}`；后者使用完整 Profile
字段（含临时 `id`），不接受 `headers`。它复用原协议适配器，发送一次无工具、最多 16 输出
token 的真实请求，关闭该次重试，不写模型调用账本或 Work 预算。结果为
`{ok, latency_seconds, error_category}`。草稿的地址由调用方填写，所以只使用同一请求原样给出的
`api_key`，只在本次调用内存中使用；省略时不读取任何已保存、Settings 或进程环境中的密钥，
声明了 `api_key_env` 的草稿返回 `configuration` 且不发出请求。要用已保存的密钥就提交
`{profile_id}`，它只把该连接自己的密钥发往该连接自己的地址。不保存草稿，不将密钥、上游错误
正文写入结果或审计。

`POST /models/discover` 接受 `{profile_id}` 或 `{draft_connection, api_key?}`。
草稿连接字段为 `provider/protocol/base_url/api_key_env/timeout_seconds`，密钥规则与草稿探测相同。沿原认证与 Base URL
调用一次上游 `models` GET，读取该响应页，不跟随分页或重试；Chat／Responses／Messages 读取
`data[].id`，Gemini 保留 `models[].name` 原值。返回 `{models:[{id,display_name?}], error_category}`，
不从名字推断能力。404、405、501 表示 `unsupported`，用户仍可手工填模型 ID。

两类探测结果的错误类别为 `authentication/rate_limit/quota/timeout/protocol/unavailable/
configuration/unsupported`，成功时为空。分类沿原 LLM 异常；仅上游明确报告
`insufficient_quota` 时区分额度不足。每次发送前复核当前管理权限，撤销设备或人物资格不会因
先前通过入站认证而继续发送。探测不增加业务调用数。

### 聊天平台凭据

Telegram、飞书、Lark 与 QQ 官方 Bot 的凭据唯一来源是 `PLATFORMS_FILE`（默认
`webui-config/platforms.toml`）与同目录 0600 的 `platforms.secrets.json`，不再读取 `.env`。
两文件共用一个 bundle revision，沿模型配置的原子替换、`control.config.file.*` 权限、外部命令
回执与 `request_id` 幂等；命令回执与审计只存请求指纹，不存正文或密钥。

`GET /platforms` 返回 `{revision, writable_directory, platforms}`。`platforms` 含 `telegram`、
`feishu`、`lark`、`qq_official` 四项，各为 `{configured, enabled, settings, saved_secrets,
apply_mode, health}`：`settings` 是非密设置（飞书/Lark `app_id`；QQ 官方 Bot `app_id`、`sandbox`），
`saved_secrets` 只列已保存的字段名（`bot_token` 或 `app_secret`），从不返回明文；`apply_mode`
为 `hot`（运行中可热切）或 `restart`（当前没有该平台的运行时）。`health` 为 `{enabled, running,
healthy, connected, last_error_category, last_success_at, accounts:[{presence_id,
external_account_id, display_name}]}`，账号取当前已连接的 Presence。另有 `qq`
（SnowLuma/OneBot）只报 `{apply_mode:"restart", savable:false, login_available, health}`；
其镜像、`COMPOSE_PROFILES` 与 `ONEBOT_ACCESS_TOKEN` 留在部署 `.env`，不经此接口保存。

`POST /platforms/apply {request_id, expected_revision, platform, enabled, settings, secrets}`
只改一个平台：`settings` 与 `secrets` 中给出的字段覆盖原值，未给出的保留，空 secret 删除已保存值。
ID 与 Secret 须成对、启用须凭据完整，否则 `validation_error`；revision 过期为
`version_conflict`。启用且有运行时工厂时，用新凭据预检。预检失败返回 409 `precondition_failed`，`problem.details` 带 `error_category` 及平台提供的 `error_code`，文件与原连接都不变。停用跳过预检。
保存成功后再交接网关，交接完成返回 `applied`，未注册工厂返回 `saved_pending_restart`。保存和交接分开查证，见[平台热启停](platform-adapters.md#平台凭据与热启停)。

旧部署写在 `.env` 的 `TELEGRAM_BOT_TOKEN`、`TELEGRAM_POLL_INTERVAL_SECONDS`、`FEISHU_APP_ID`、
`FEISHU_APP_SECRET`、`FEISHU_DOMAIN` 已删除。`yuki setup platforms-migrate --deployment-root <目录>`
把 `.env` 中的旧值（为空或缺失时取进程环境，即 Compose 内联的值）一次写入平台文档，
`FEISHU_DOMAIN` 为 Lark 地址时写入 `lark`；平台文档已存在则只读返回、不覆盖。它也为已选
`snowluma` profile 但缺少 `SNOWLUMA_VNC_HOST` 的 `.env` 补上 `snowluma`。`install.sh`／
`install.ps1` 升级时在启动新 Bot 前以 root 经 `docker compose run` 执行它。

### 用量读取

`GET /models/stats` 必填 `range=today|24h|7d|all` 与 IANA `timezone`，例如
`?range=today&timezone=Asia%2FTaipei`。可选 `end` 是带时区偏移的 ISO 时间，省略时使用
本次请求的 UTC 时间；调用方可复用响应中的 end，固定切换维度时的同一个窗口。
今日从该时区零点开始，24h/7d 为滚动 24/168 小时。返回的范围为 `[start,end)`，
`all` 的 start 为 null，表示全部仍留存的记录，不代表完整生命周期或供应商账单。

`group_by=model|task` 缺省为 model。`task/provider/model/profile_id` 为可选精确筛选，
任务与来源保留记录中的原字符串，不从当前配置补名或恢复退休枚举。
返回 `range/group_by/filters/options/summary/groups`；每个 group 含 `stats/sources`，
模型组使用真实 `(provider,model)`，用途组使用原 task；另一个维度字段返回 null。
每个 source 保留原 `task/provider/model/profile_id/stats`。options 来自同一窗口的未筛选
四维组合，包含 tasks 和 `{provider,model}` 列表，筛选后不丢失其他可选项。

一次只读 SQL 从现有 `model_invocations` 按四维聚合；筛选、摘要、分组与来源都由这个
结果生成，不另查当前 routes/Profile，不建第二账本或聚合缓存。原 created_at 索引服务范围读取。
stats 保留调用数、成功/失败、已报告 Token 小计和平均调用延迟，并增加：

- `coverage`：七个 Token 字段各有多少调用报告了该字段；0 小计与 coverage=0 不证明零用量。
- `cache_read`：只对输入和缓存读取都已报告的同一批调用返回 reported_calls、prompt_tokens、
  cached_prompt_tokens 与 ratio；分母为零时 ratio=null。不能用全部输入配部分缓存，不平均行比例。
- `unknown_usage`：总量为 null，或原 unknown_usage_request_count 大于零的逻辑调用数。
  已报告部分总量仍保留；coverage.total_tokens 只说明有小计，不能证明每个物理请求都有报告。

缓存读取属于规范化输入，不额外加到 total_tokens；缓存写入各字段沿原报告单独求和。
Person 超管设备及 operator 沿原 `control.config.file.content.read` 授权，普通设备返回 403，
撤销设备返回 401；响应不含提示词、用户、工具正文、端点或密钥。

用量响应从个人 API revision 9 起采用以上结构。旧客户端无参数请求返回 422。当前 revision 见[个人客户端 API](client-api.md)。`yuki model stats` 与聊天统计保留各自的展示格式。

## CLI 示例

例如，先读取 `admin model show` 的 revision，再执行：

```sh
yuki admin model apply ./models.toml --revision <revision>
yuki admin model secret set MY_MODEL_KEY --from-env NEW_MODEL_SECRET --revision <revision>
yuki admin person create --display-name "人物名称"
yuki admin person merge <source-person-id> --to-person <target-person-id>
yuki admin person rename <person-id> "新名称"
yuki admin binding attach --person <person-id> --platform qq --account <account> --revision <revision>
yuki admin binding unbind <binding-id> --revision <revision>
yuki admin presence register --platform qq --account <account> --revision 0
yuki admin presence register --platform qq --account <account> --expected-assignment <stage-id> --revision <revision>
yuki admin presence unregister <presence-id> --revision <revision>
yuki admin presence transfer <presence-id> --to-person <person-id> --revision <revision>
```

`--request-id` 可显式保留原请求；不要在未知结果后换 ID 重做。密钥从命令进程环境读取，
不作为命令行参数传入。配置覆盖、Space 启停与表情使用 `/ai admin <领域>` 命令。人物启停也可使用上表的 HTTP 和 CLI 入口。自主参与参数沿原 JSON 文件热更新。


## 人物资格、恢复与查询

超管资格持久化于 Person，换账号/平台不改变，账号转移不携带资格。Person 停用暂停使用而不撤销资格；显式 revoke 后旧 grant 请求重放只返回原结果，不再次授予。可无账号，不能以昵称作为授权键。

列表返回 `items/next_cursor`，沿内部 ID 续读。Binding 可按 person_id、platform、external_account_id 明确检索；外部账号仅用于发现，后续操作使用内部 ID。人物详情列出实际绑定。Work 列表/详情含原来源分类（origin/owner/initiative_run_id），详情复用原暂停原因、信号和可执行操作投影；不含原始 source 正文、恢复 journal、checkpoint 或工具正文。

Presence POST body 在原 request_id/expected_revision 外接受 enabled、ingest_eligible。启停与接入资格分开，保持历史作者/原投递事实；恢复不代表连接在线。所有管理 GET 没有 DML。

```sh
yuki admin person list
yuki admin person show <PersonID>
yuki admin person superuser grant <PersonID> --revision <当前revision>
yuki admin person superuser revoke <PersonID> --revision <当前revision>
yuki admin person enable <PersonID> --revision <source_revision>
yuki admin binding list --person <PersonID>
yuki admin binding enable <BindingID> --revision <当前revision>
yuki admin presence disable <PresenceID> --revision <当前revision>
yuki admin work list --state waiting_user
yuki admin work show <WorkID>
```

CLI、HTTP 与聊天共用 `admin/operations`，秘密不通过聊天参数提交。聊天语法和一次升级准备见[人物授权升级与命令迁移](../operations/person-admin-control-plane-upgrade.md)。
