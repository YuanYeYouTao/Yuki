# 个人客户端 API

个人入口使用原 Bot HTTP 服务的 `/client/v1`。operator 与个人设备使用不同凭据，
聊天设备凭据解析当前 Person，保留原设备与 App 入口。角色资料与头像写入、SOUL 原文读写／重载、服务器电脑详细环境／画面／文件／控制和 SELF 安排目录要求该设备原 Person 当前为超管；公开名称／头像、本人安排和基础电脑可用性仍可读取。Person 私有资料、安排创建者、Work、Native 设备与实际电脑租约仍认原归属。超管的聊天设备 token 可访问原 `/admin/v1`，按 Person 当前能力授权；它不变成 operator 凭据，也不继承 operator 单独声明的能力。公开服务沿部署提供 HTTPS。

`GET /meta` 公开当前角色名称、`api_revision`、`connector_protocol`、`server_revision` 和能力声明。当前个人 API 为 [revision 24](../../src/yuki/client_api/version.py)，`connector_protocol` 公布最高支持协议，`GET /agents/v1/devices` 同时公布最低协议。镜像构建记录完整提交，未标记的部署和源码运行返回 `server_revision=null`。相同 `server_version` 不能证明是同一构建，也不授予部署权限。请求模型与方法见[路由](../../src/yuki/client_api/http.py)。

[按人共享 Agent](#授权他人使用我的-agent)自 revision 18 引入，revision 19 的授权按实例和 Person 确定，`candidates` 替代旧 `groups`，授权不再包含 `scope`、`environment`、`group` 或 `environment_changed` 状态。revision 20 增加[让别人和我的电脑互传文件](#让别人和我的电脑互传文件)。

## 由原安装端执行更新

revision 24 的私聊事件增加可选 `interaction`，按原方向显示 poke 或 react。后者给出原内部事件号和表情。原生动作没有文字正文，客户端不接收互动段中的平台用户号和图片链接。等待条件增加 `kind=space`，只展示在等待群开关变化，不提供目标群标识。老版本缺少这些字段时沿用已有展示。连接器协议不变。

revision 23 增加随事件页返回的可见工作摘要，并区分流内替换快照与重连。旧字段及连接器协议保持独立。

revision 22 声明 `message_receipts`，增加从原入站事件只读查看请求、按段核对投递、按原操作查审批和 `receipts` 流提示。旧服务没有相应字段时只能展示已有证据，不能推断已发、未发或已批准。

revision 21 在 `GET /meta` 声明 `managed_updates`。安装端沿本人已配对的聊天设备身份交接更新。只上报自己能核实的本机信息，旧设备不声明的能力保持未知。安装方持有真实安装渠道、部署授权和本地开关。服务端不持有安装端的登录凭据，不下发下载地址或脚本。

- `POST /updates/sync` 提交 `targets`，每项包括本机 `id`、`scope`（`device` 或 `deployment`）、`label`、`current`、`available`、`reference` 和 `detail`。`available=null` 只供说明，`reference` 标识安装端选定的构建。空清单撤下本机候选。返回 `pending`，包含本机待领和执行中的原操作，含 `operation_id`、`target`、`status`。
- `POST /updates/claim` 携带 `operation_id`。安装端仅在本次收到 `claimed=true` 后执行。每个操作只能领取一次。另一台电脑、不同的人、已撤销的来源和失效的目标不可领取。部署更新要求当前超管。
- `POST /updates/result` 按原 `operation_id` 回报 `status` 和 `detail`，响应 `recorded`。安装端核验实际运行后报 `succeeded`，确认失败报 `failed`，无法判断时保留 `unknown`，拿到原操作的真实结果可继续核对。重连通过原操作查证，不重复安装。

聊天入口、执行人和请求编号见[管理控制面](control-plane-foundation.md#一键更新)。协议不改变连接器的配对关系和原授权。

## 本机 Agent 设备

凭据资格由共同 identity 服务处理，App／ACP 再附加聊天入口。`client_devices` 与一次性码使用明确的 `purpose=chat|connector`；迁移 0149 将旧行全部保为 chat，不自动扩大授权。`POST /link-codes` 可显式提交 `purpose="connector"`，operator 对应 `yuki admin client pair --person <id> --purpose connector`。现有设备列表展示 purpose，原撤销入口同时管理本人这两类设备。

电脑使用独立 `/agents/v1/pair` 兑换 connector 码，再用该 token 建立 `/agents/v1/connect` WSS；不能使用聊天 token。电脑归原 Person，不依赖 App Binding、Conversation 或其 generation；同人合并保原 device namespace，账号转移不转电脑。电脑连接只传输原生控制和重要事件，不自行发聊天消息。

`GET /agents/v1/devices`、`/agents/v1/instances/{instance_id}/sessions?cursor=...`、`/agents/v1/operations?work_id=...&cursor=...&limit=...` 和 `/agents/v1/operations/{id}?cursor=...` 使用现有 chat token 的共同人物资格，不为了查询另建或启用一个聊天会话。目录只返回本人设备，原操作查询保内部资源 ID、原回执及分页事件。设备目录包含尚无实例的本人 connector 设备，online 仅来自当前服务端连接；实例 `local_id` 仅用于本地配置匹配，控制仍使用服务端内部 `id`。会话目录 cursor 沿该实例原 native 分页，查询不启动任务。操作列表按原 created_at/id 分页，cursor 为上一页原 operation ID，默认每页 50 条，next_cursor 为 null 表示当前已读完；不另建持久游标。操作列表复用原持久回执和离线 unknown 投影，不把 accepted 当作已完成。新控制沿 Main 的子任务工具（执行者为本机 Agent）在执行处核本人设备与当前真实来源，详见[连接器操作说明](../operations/local-agent-connector.zh-CN.md)。

Connector 的 hello 与 catalog 都是当前完整实例清单：缺席的实例退出当前目录，暂时不可用的实例仍在目录，断线不等于删除；保留原实例 ID、操作和事件，旧连接不能覆盖当前连接的清单。设备撤销后退出当前目录，但本人仍可读取服务器已存的原操作和终端历史；新的远程效果仍要求有效设备授权。

设备连接使用协议 `5`；Bot 接受 `[min_connector_protocol, connector_protocol]` 内的协议，目录同时公布这两个值，范围外在握手时以 1008 `unsupported_connector_protocol` 拒绝。完整访问的授权开关只保存在本机 Connector 配置，默认关闭；云端目录中的 `device_capabilities` 是当前连接的能力事实，不充当派发授权。`GET /agents/v1/devices/{device_id}` 主动刷新本机当前能力，包含本机实际系统与 Shell 信息；不宣称随附浏览器 CLI 或代替外部工具查浏览器状态。无 Agent instance 的电脑也可以运行 Shell。原 Agent-only 授权和整设备撤销仍各认原含义。

`GET /agents/v1/terminals?device_id=...&cursor=...&limit=...` 返回本人原本机终端调用，按原 request ID 续页；`GET /agents/v1/terminals/{run_id}?cursor=...` 读取原设备的增量字节游标与稳定 completion。原生操作列表另支持 `device_id`，过滤原 instance 的设备，不以当前在线实例裁掉旧历史。`POST /agents/v1/terminals/{run_id}/control` 以原 `request_id` 提交 cancel；丢失返回时用 `GET /agents/v1/terminals/{run_id}/controls/{request_id}` 查同一控制回执，不重新取消。未知、原控制接纳和原进程退出分别呈现。关闭完整访问后，原查询和定向取消仍可使用；退出 App 不等于停止独立 Connector。

撤销设备授权后无法再读取该设备上的实时字节或下发控制；已保存在服务端的完成回执仍可按原 run 查询，未确认结果保持 unknown。

服务端沿原 `SandboxTaskRunModel.source_json` 保存设备目标及真实来源，复用已有 completion/continuation；本批不新增主库迁移或另一套任务表。字节传输复用同一设备连接及原 Connector journal，内部帧不作为模型文本。配套安装、浏览器授权和完整访问语义见[本机连接器说明](../operations/local-agent-connector.zh-CN.md)。

## 个人管理、产物与工作步骤

`GET /memory/facts?about=me|self` 和 `GET /memory/facts/{fact_id}`只返回本人及当前可见 SELF 事实，证据另核原 Conversation 的实际读取资格。本人用 `POST /memory/facts/{fact_id}/corrections` 提交 `request_id`、`expected_revision` 和 `action=correct|retract`。纠正时提供 `text`；共享角色编辑不允许读取或修改其他人的私有记忆。SELF 页只读。

明确的桌面纠正动作作为真实本人 App 输入，以 `origin=memory_correction` 入原账本，不调用 Main。原 namespace、UUID 和实际操作正文用于定位同一次动作。源事件先短写落账，然后在 reader 准备现行 Memory mutation；同一 writer 提交事实、原 mutation receipt 和个人命令回执。崩溃后查原 UUID，缺少个人命令结果不把源事件误当成纠正成功；沿同一源事件继续，不再生成第二条输入。embedding 在提交后调度。

- `GET /automations?scope=mine|self` 默认返回本人安排，SELF 目录要求当前超管。`POST /automations/{automation_id}/actions/{action}` 仅允许本人对自己创建的安排执行 `pause`、`resume` 或 `delete`，携带原 UUID 和预期 revision。领域状态、审计和个人命令回执共用 writer。
- `GET /me/proactive-route` 读取当前主动收件入口，`PUT` 同路径用 `request_id`、`expected_revision` 和本人 `binding_id` 更新。Binding 只选择入口，不能反向重建人物或证明可达性。
- `GET /character/status` 读取状态，`GET /character/capabilities` 只投影实际批准的插件与 Manager manifest，不增加授权或改变主工具声明。

`GET /artifacts` 只列本人私聊或可见 Work 关联的已发布产物。目录按成功的 Social 操作或已发送的插件通知核对出站事件，保留原发布版本。按 `cursor`、`limit` 与 `kind=all|image|document|code` 筛选。正文下载另核[精确版本](#上传与原文件下载)。

`GET /works` 按 `group=active|ended` 和 `origin=all|this_entry|other` 分页列出可见根 Work，默认 `active` 和 `all`。选页时按现有状态集合的互斥分支分别应用原会话权限、来源和游标，按 `(updated, id)` 倒序合并。委派列表先按工作所属会话关联与筛选，再截取结果。卡片按本页有委派的工作批量取材，普通工作不逐项查空。工作详情和步骤的 `wait.conditions` 用 `question` 表示等待被问者回答，区别于等待一般消息的 `conversation`。原问题事件 ID 只用于运行时匹配。`/works/{id}/steps` 投影当前 Work 效果与等待，不恢复旧执行状态机，不返回私有工具参数或原内部调用键。每步的 `kind` 按原调用（历史名称先映射到当前工具）分类，未知工具为 `tool` 并给出 `tool` 名，不再归入“其他”；`action` 只返回外部 Agent 调用记录的协议枚举；`detail` 只含结构化公开事实（终端退出码与执行位置、文本是否送出与目标类型、记录跨度）。跨资源引用（外部 Agent 的 `operation_id`）在生成前按查看者当前对该电脑的读取权限核验，能读 Work（actor 同人物族或私聊所有者同人物族）不等于能读其设备操作。旧字段 `category`／`label` 保留给旧客户端。分类只是展示，不参与授权或 Work 完成。实际 HTTP DTO 从服务端统一导出，客户端不再维护另一份产品模型。

`/stream` 只同步活动根 Work（没有父 Work、未进入终态），先过滤终态再聚合步骤提示；按状态索引只读活动 Work，历史 Work 再多也不增加每次同步读取的行。`works` 参数已从 `/stream` 删除，仍带 `works=active` 的 Desktop 按未声明的查询参数忽略，结果与不带参数相同。`home` 按需读取一次：`home?works=active` 只返回活动根 Work，省略参数返回全部可见 Work。事件页的 `work_ids` 仅按本页内部事件、原 Work 触发来源或真实已送达 Social 回执关联，再核当前 Work ACL。`work_card_revisions` 按可见工作 ID 返回当前 revision，保持 `work_ids` 的顺序展示。子任务结束或重开时可以识别同一事件下发生变化的卡片。从同一份关联中排除仅为承载请求而建立的 `host_execution`，避免聊天页先逐项查详情再隐藏。原始关联和工作列表不变。客户端连接旧服务时仅在字段缺失时回退到 `work_ids`，明确空映射表示无需卡片。历史终态卡片不依赖活动 Home，当前已打开的详情与目录可由既有提交提示复读，不逐提交扫描整份历史步骤。

## 远程电脑与本机原生 Agent

当前超管使用 `GET /computer` 读取 Manager 环境。控制、唤醒和休眠分别调用 `POST /computer/control`、`POST /computer/wake`、`POST /computer/sleep`。文件列表与内容分别走 `GET /computer/files` 和 `GET /computer/files/content`。`POST /computer/display-tickets` 签发电脑画面票据，`POST /computer/snowluma/display-tickets?control=false` 签发 QQ 登录画面票据，两者都通过 `/computer/display` WebSocket 兑换，不能混用为控制授权。
ClientComputer 核当前有效设备与 Person；控制先登记原操作，再向 Manager 查原 key，原回执丢失不授予重复效果资格。画面使用一次性 ticket 与同一 HTTPS/WSS 入口；有头组件未配置或不可达时返回实际不可用状态，不影响聊天和其他页面。其生命周期与原生 Agent 会话独立。

文件块、画面输出和客户端输入在转发前都按原设备复核当前权限。设备用途、撤销状态、原人物与当前人物的有效性一起查询，所选 App 或 ACP 入口按原 Binding、会话和 Presence 一起读取，并在同一读快照中核验当前超管资格。复核只取所需字段，不读取设备凭据摘要。其他进程的写入不会触发本进程的提交提示，文件下载也不在画面观察列表中，因此观察任务不能代替转发时的复核。

Bot 启动恢复电脑观察，没有桌面客户端时也能按当前撤权归还原 human 租约。Manager 事件和授权观察各自保留来源。暂时断线后重新核对。协议明确不支持或宿主没有 Unix transport 时停止无用重连，实际访问仍可启动。授权观察单独合并尚未处理的核对请求，核对中再到的变更继续处理，服务关停优先。慢画面独立关闭，不阻塞其他画面和原租约的归还。已经确认原授权失效时，按原租约与 release key 查回执，换代后不归还新租约。两次观察间的瞬时状态不能从合并提示还原。只有现持有人设备首次上线或最后一条连接断开才会改变超管看到的在线状态，Manager 公开环境的变化另计。

桌面只管理现有 NativeConnector 连接，云端通过子任务工具（`start_subtask` 的执行者参数）委派或观察本人明确授权的 Codex、Claude Code 或 ACP 实例。配置编辑或删除沿原实例更新当前目录，不重启无关 Agent、Shell 或文件传输；原操作与执行回执保留。当前设备仍获授权时，显式原操作的查证和控制沿原 owner；新任务仍核当前目录，撤销设备后不再产生远程效果。连接不要求选择项目；任务目录和原生会话 cwd 沿真实任务与驱动处理，不增加目录授权白名单。角色远程电脑继续沿 Manager，与本人原生 Agent 的授权和会话各自独立。

Client API revision 7 退出 `/client/v1/executors`、`/executor/v1` 和 `local_device` 活执行功能。迁移 0152 的原三张表、原操作 UUID、调用键和历史字节继续保留；旧 Work 只按原 Work、调用键和 `local_device:<op UUID>` 读取原回执，不创建 Native 操作、不重发或重做。已确认效果保持原事实，pending/unknown 不转成成功，也不恢复派发资格。

`/meta.capabilities` 的 `computer_snapshots` 表示支持整机快照。`GET /computer` 返回 `snapshots`、`snapshot_keep`、`last_restore`、`idle_sleep_minutes` 和 `session`。
`POST /computer/snapshots {request_id, note?}` 和 `POST /computer/restore {request_id, snapshot_id, confirm_active_work?}` 沿原个人命令回执和 `manager_key` 结算。Manager 接纳后进度经 `computer_revision` 进入 SSE。还原前若有未完成 Work 的标签页、活动终端或 Agent 租约且未确认，返回 `precondition_failed` 及清单。进行中的快照或还原返回 `snapshot_in_progress` 或 `restore_in_progress` 与原请求 ID。快照不存在返回 `not_found`。

## 角色资料与单 SOUL

有效设备读取 `GET /character`。当前超管通过 `PATCH /character` 按原 UUID 和 profile revision 修改资料。`GET /me` 中的 `is_superuser` 核原设备、原 Person 与当前根 Person。SOUL 管理变更提示只发给当前超管。历史 `character_owner_grants` 不作授权依据，旧回执中的 `owner_required` 保留，新拒绝返回 `403 forbidden`。

`GET /character/soul`、`PUT /character/soul` 和 `POST /character/soul/reload` 只处理同一份 `SOUL_FILE`。
保存使用原 UUID、文件 hash CAS 和原子替换；写入与当前生效 hash 分别报告。
空正文合法，`{{name}}` 只在装配时精确展开。改名或改人格影响后续合法新激活，原已付输入和历史保持原件。
SDK 的 SOUL 受控写在确认丢失后先查原 UUID，恢复仍用原 payload；不把一般未知外部效果重新派发。
旧双文档路径与 key 不保留。安装、旧草稿整理与权限见[升级说明](../operations/soul-deployment-20261022.md)。

## 角色头像

`/meta.capabilities` 中的 `character_avatar` 表示实际提供头像写入与读取；原 UUID、revision 和读取 URL 合同继续保留。
头像属于原 `character_profile.id`，跨该角色的桌面设备共用，不与 Person、QQ 等平台账号头像混合。

`PUT /character/avatar?request_id=&expected_revision=&sha256=&size=` 接收裁切后的 1024×1024 PNG
字节。当前设备与 Person 的有效性在收流前和提交前分别核验。流长及 SHA-256 必须与原声明一致，
客户端以 sRGB 导出；服务端完整解码、去元数据并发布 sRGB PNG，生成 1024/512/256/128/64 图。图片 I/O、解码和变体生成
全部在写事务外执行；同盘临时目录在变体写入并刷新后原子发布，短事务才推进头像版本及原命令回执。
没有新增文件大小经验上限、持久上传队列或后台重放。

`DELETE /character/avatar {request_id,expected_revision}` 还原已配置的 `default_avatar`；没有默认图时
还原名称字首。两种写入都返回完整角色资料。`expected_revision` 认独立的 `avatar_revision`，即使
`avatar=null` 也保留该版本；名称、简介的 profile revision 不随头像修改推进。

原请求的 `operation_kind` 为 `client.character_avatar`，target 是角色 UUID。指纹沿
`fingerprint(operation_kind, character_id, {action,expected_revision,sha256,size})`；action 为 set/reset，
reset 的 sha256/size 明确为 null。同一 UUID 按原个人入口命名空间查回执，冲突不换版本覆盖；
响应丢失先查 `GET /requests/{request_id}`，不通过生成新 UUID 或新头像账本恢复。

`GET /character/avatar/{sha256}/{size}.png` 返回 immutable PNG。当前头像的 128 图允许配对前读取；
其他尺寸和旧图需要当前有效设备资格。实际读字节后再次核验资格或公开头像指针，撤权与当前头像
变化不能被在途读取越过。sha256 是上传资产的内容身份，尺寸变体保留同一资产路径，不将它冒充
每个变体文件的字节摘要。旧资产目录保留，不自动删除默认图或原回执指向的内容。

头像提交沿现有数据库 commit hint 发布 `character.avatar_revision` 变化，其他设备据此刷新角色资料，
不新增轮询。普通修改不重建角色、Person、Binding、Conversation、历史或 Work，也不改人物管理员资格或历史 owner 授权行。

## 配对与账号绑定

管理侧可为指定人物签发配对码，见[管理 API](admin-api.md)。聊天设备归码对应的人物，
配对者的个人角色不会随设备授予目标人物。第一台设备可由 operator 执行 `yuki admin person create`，再执行
`yuki admin client pair --person <id>` 取得绑定码；已有 QQ 或 Telegram 用户也可在自己的私聊
发送 `/ai link`。operator 签发的码（安装器、`deploy/pair.sh` 也走这里）有效期 24 小时，留给配置
网络的时间；`/ai link` 与设备自助 `/link-codes` 签发的码有效期十分钟。码仅存 SHA-256，一次兑换。
过期码沿原维护循环清理。配置了 `CLIENT_PUBLIC_URL` 时，安装器、`deploy/pair.sh` 与 `/ai link`
另给出 `yuki://pair?server=…&code=…`，供 Yuki Desktop 打开或从粘贴文本识别。

| 请求 | 授权与结果 |
| --- | --- |
| `POST /pair {code, device_label}` | 只接受码，不接受 Authorization；返回独立 `device_id` 与 token |
| `GET /me` | 设备 Bearer；当前 Person、凭据来源、实际 App 入口、原请求 namespace、绑定与设备列表 |
| `POST /link-codes {request_id?, purpose?}` | 设备 Bearer；为本人签发新码，明文仅首次返回 |
| `DELETE /devices/{id} {request_id?}` | 设备 Bearer；撤销本人的指定设备，其他设备继续可用 |
| `POST /devices/{id}/delete {request_id}` | 设备 Bearer；删除本人已撤销的聊天设备记录；未撤销返回 `precondition_failed`（先撤销），Connector 设备同样拒绝 |
| `POST /messages {request_id, text, attachments:[media_id,...], agent_target?}` | App 普通消息；返回内部 event_id、conversation_id 与 replay |
| `GET /requests/{request_id}` | 原消息／命令查询，先核本人归属，不重新派发 |
| `GET /events/{event_id}/request` | 从本人原 App 入站事件查同一回执，不需要发送设备的 UUID 或本地草稿 |

每个原 App 入口由服务器生成账号、Binding 和独立 Conversation；多设备进入同一入口时共用会话。
人物归并保留各原 App Binding、Conversation 和设备所属，不自动建新 App 或切换默认会话。
一个当前 Person 可以拥有多个原 App 入口；各入口的上下文、generation 和 session 继续独立。
默认入口仍是设备配对时的原 App；新设备使用所兑换绑定码的原 App 来源，缺少入口时才由配对创建。

所有设备鉴权请求可带 `X-Yuki-Entry: <内部 App Binding ID>`，显式选择当前本人拥有的入口；
该选择同时用于发送、Work 输入、上传、原请求查询及快照，不按今日默认入口猜测旧请求。
`/me.person_id` 是当前最终 Person，`source_person_id` 是原设备所属，`request_person_id` 是所选
App 的原 Person namespace，`binding_id` 和 `conversation_id` 是实际入口。绑定列表的
`source_person_id` 保该 Binding 原所属。主展示名来自独立 Person 名称，账号昵称仍属于各账号。
来源 Person 显式禁用或设备撤销不会因归并到启用的 Person 而复活。
仅停用 App Binding 不撤销设备／人物身份：资料、原回执和内部 Work 管理继续可用；
新的普通 App 消息、Work inputs 仍由所选实际入站检查停用状态，新配对也须有可用入口。
App／ACP 新入站携带原认证 Binding 的 Person 与实际 Conversation，在普通接纳处核对原阶段、账号和入口；不从今日账号重新创建或选择人物。
原 input 回执可重放；新补充可显式选择本人另一个合法 App 入口，接续原 Work，保持原来源与预算。
设备 token 只存哈希；码、token 和密钥不写聊天账本、Main、Memory 或命令回执。
配对响应丢失时原码已使用，重新签发码；未领取的设备可从设备列表撤销。
已撤销的聊天设备可再从列表删除：只删 `client_devices` 这一行凭据。没有外键指向聊天设备；聊天事件、命令回执与审计、绑定码签发者等以字符串保存原设备 ID，原样保留，本人其他设备仍可按原 `request_id` 查询。Connector 设备经 `ON DELETE CASCADE` 挂着原生实例、操作与事件，删除会抹掉原执行回执，所以撤销后只退出列表、不删除。同一 `request_id` 重放原结果，新请求对已删设备返回 `not_found`。operator 对应 `POST /admin/v1/devices/{id}/delete`（`yuki admin client delete <id>`），沿用 `identity.client.revoke` 资格。
未知设备与他人设备均返回 `not_found`；失效凭据统一返回 `unauthenticated`。

原生 `/ai link` 在聊天入账前核对认证连接、当前账号、人物可用性与命令额度。签发需要原有活跃绑定。群内不签发、不兑换，只有已启用的群在额度内可收到私聊引导。首次兑换前还没有人物的账号，按平台及账号计命令额度。

迁移 0193 在原控制回执上增加可空的入口指纹。接收账号、原生私聊及话题范围和平台投递键只用于识别重复输入，操作仍使用独立请求号。首次成功的回执与签发或兑换在同一事务提交。即使过期码清掉，重投仍不再签发或返回原码。没有投递键的消息和历史回执不猜来源。编辑与引用不作为兑换请求。

新平台账号可经其认证网关私聊发送 `/ai link <code>`，在普通入账和自动建 Person 前兑换。
持有证明核实际连接、Presence 与平台；App 聊天正文仍不执行平台控制命令，配对使用个人 API。
这条控制命令不进入聊天、Main 或 Memory。已有同一 Person 绑定时消耗码并返回已绑定；
已有账号属于另一 Person 时，真实持有证明确认两者为同一人，归并到绑定码所指的当前 Person。
该账号当前人物有超管资格而绑定码所属人物没有时拒绝兑换：不归并、不消耗码，回复改从超管一侧
签发绑定码（私聊 `/ai link` 或 App），再用另一个账号兑换。超管一侧签发、其他账号兑换照常归并，
并入的账号按最终人物取得当前资格；归并本身不授予或撤销资格（见 [Canonical runtime](canonical-runtime.md#人物归并账号转移与名称)）。
原账号、App、历史事件、执行和设备来源不改写；当前人物资料和权限按归并集合读取。
这与 operator 明确转移账号给另一人的操作不同；转移与 Person 遗忘命令见[管理 API](admin-api.md)。

## 历史与隐私

Account 保稳定原生账号，Assignment 保每次实际归属阶段。转移、真解绑和人↔Yuki 结束旧阶段，
创建新阶段；停用保归属，恢复不创建阶段。当前查询只排除 ended，不把 disabled 当作解绑。
起止时间只保存有证据的事实；旧阶段结束但准确时刻未知时保持空值，不用升级时刻或 updated_at 填造。
原主动路由若指向结束阶段则暂停，原 Person、设备、Conversation 与回执不改归新持有人。

新的平台历史读取按原阶段的真实区间授权，不用今日账号反推过去的人物。首次迟到消息按可证明的
原生时间与阶段入账；无法证明原人物时保 Account 来源，不造人物或临时私聊 Conversation。
没有原生时间时保真实接收时间，不声称已辨清历史归属。重复接入先读原回执，已发生的发送
继续沿原内部来源、调用参数与派发事实读取，不以今日 Binding 或 Presence 可用性重裁原效果。

遗忘按当前 Person 的归并集合删除作者事件、全部所属私聊、Work、Memory、设备、码和个人命令回执；
历史原所属用于定位删除资料，不在读取时重写。
聊天中的 `/ai forgetme` 和 `person forget` 先向本人说明影响。同一个 Person 另发确认，事件入账并核对原请求后才进入隐私删除流程，删除回复不重新写入账本。operator 可按 Person ID 删除没有
可用账号的原身份。归属有界的账号不参与跨时期账号字符串清理；号码在正文、转写和
segments 中的脱敏只覆盖其拥有区间。账本的服务器创建时间为 `observed_at`，平台提供的
`occurred_at` 保存原生发生时间，有证据时用于查原归属阶段；不把接收时刻假装原生时间。消息正文在写事务前准备，短事务复核来源元数据并应用。

这些命令复用原审计与 `control_command_receipts`。SQLite 确认未提交的 busy 返回
`unavailable`；提交确认丢失返回 `unknown`，保留原请求号查询，不创建替代效果。
迁移 0121 保账号区间，0129 增加人物归并与设备请求原 scope；原 NULL scope 回执保留，
按原设备所属证明兼容读取，不重算指纹。迁移按现行升级链前进，不将本地验证写作生产上线。

普通消息号由服务器生成：`<app 绑定外部 ID>:<request_id>`。每个原 App 来源有独立请求号空间，
同一入口的多设备共享 UUID，不同原入口即使归并为当前同一人也不相互覆盖。
命令回执保存原 `request_person_id`；同一原入口内消息与命令仍共享 UUID，不按操作另开空间。
重放先核当前本人访问权与原事件作者／App 会话，再核规范化正文和附件，
已有请求不构造新入站、不通知轮次。并发首次提交在原入账处遇到 receipt_conflict 时，
回到同一授权与内容核对；同号不同操作或正文返回 request_conflict。正文是个人聊天输入，
App 消息与 `POST /works/{id}/inputs` 可附显式 `agent_target`：本人设备、实例、会话、执行、原 operation、项目 cwd，以及可选 intent、permission_id、option_id、response JSON 对象。intent 不默认为 prompt；没有显式意图时以用户正文为准。目标在首次接纳前沿原 Person／资源／当前 connector 授权查证，以子任务工具的术语（`start_subtask` 的 executor／session／relationship、`message_task`、`manage_task`）随原事件与 Work 输入进入 Main，不由个人 HTTP 另建执行驱动；唯一例外是设备所属人物对自己设备上原生请求的回答：`POST /works/{id}/native-requests/{permission_id}/answer`由服务端直接结算到原生请求，不经 Main、不花模型调用，与 Yuki 的回答走同一原 respond 登记，原生只消费一次、先答者生效；观察记录的请求返回 `observe_only`；无主等待（`answer_at: deny_only`）只接受 deny；未派发时返回原错误（如 `device_offline`），不报告操作。目标、意图和原问题答案都参与同 UUID 一致性；未提供 target 的旧输入保持原正文和指纹。原请求查证先返回原回执，不依赖该电脑当前在线或目录就绪。此选择不构成整个 Work 后续工具操作的固定锁；实际控制继续核原资源、原问题和真实执行回执。

不在个人 API 中执行 QQ `/ai` 管理命令。附件使用本人已登记的 media_id，经原媒体链准备。

App 经过原 Processor、Main、Social 与 Memory；配置、读取与执行来源使用 canonical Person
及真实入口平台。管理权限按 Person 当前资格在管理入口核验，App 聊天正文不执行管理命令。HTTP 只等待原入账，
Main 的生命周期由服务器持有；客户端关闭连接不会终止 Main。App 本地发送的成功回执与
出站事件同事务提交，外部引用为空，内部消息号沿 `social-operation:<id>`。
QQ 已派发消息也按派发时的绑定记录事实，发送途中转移不会将出站事件改记到新 Person。


### 从另一台设备查回执

消息入账、轮次结束、投递确认和工作完成分别取证。原入站能查到即表示已接收。轮次 `turn.state` 可为 `running`、`ended`、`unknown`。服务中断后可能已有确认段而轮次未知，也可能正常结束而没有输出。无 Work 的原轮次不会因查询、重连或同号重放再次执行。相关根工作列在 `works`，临时插话单独显示 `input_disposition`。

`deliveries` 逐项返回计划的 `total` 和 `parts`。每段由从零开始的 `index` 和 `status` 标识，区分 `not_sent`、`uncertain`、`succeeded`、`failed`。已领取但尚无最终回执的段对外统一显示为 `uncertain`，执行中与结果未知的区别保存在原操作上。只有已确认且本人仍有权读的输出提供内部 `event_id` 及所在 `conversation_id`。可从另一入口查看原私聊，ACP 仅限原会话。确认投递不代表用户已读。设备失权或原事件不可见后不得继续显示原详情。

0189 起首次入账在原事件回执中保存请求关联。旧记录可沿已有个人消息完成回执反查，缺少关联时返回 `not_found`。查询不向另一端复制本地队列，也不触发重试。看不到原消息时不猜测请求号。

个人委派与共享资源审批的两个 `/answer` 路径支持以原设备身份 `GET`，查询参数为原回答的 `request_id`。提交与查询的 `settlement` 区分仍在处理（`in_flight`）、原生端已接收该回答（`submitted`）、原问题已失效或另行解决（`resolved`）、失败（`failed`）与结果未知（`unknown`）。收到 HTTP 响应、关闭提醒、问题从列表消失都不足以认定批准。核对状态不再次回答，授权仍按原问题与当前人物执行。

## 原 Work 的个人访问与补充

`GET /home` 列出可见 Work（原 actor 与本人同人，或原私聊归本人），省略 `works=active` 时也含子项和终态。`GET /works/{id}` 返回来源入口、结果投递
位置、状态、revision、目标摘要、等待类型、该 Work 已确认发送的问题／结果、子 Work 数
与原预算。群聊其他消息、工具参数、checkpoint 和 journal 不进入个人投影。接纳方式字段 `admission` 中，私聊及直接群请求在首段业务工具前由程序自己接纳的 Work 为 `host_execution`，
`manage_task` start、SELF、自动化与子 Work 等其余来源为 `null`；该事实在接纳时写入，改写目标不改变它，
没有该记录的历史 Work 仍为 `null`。自动登记和插话接管可以只有执行，存储的目标为空。这时 `goal` 返回触发它的原消息，列表最多 240 字，详情为全文，`goal_source` 为 `request`；原消息不可读时 `goal` 为空字符串、`goal_source` 为 `null`。有业务目标时 `goal_source` 为 `goal`。原消息只供显示，不能据此推断新目标。明确命名保留同一 ID 和接纳方式。等待、失败、控制与审计入口仍然有效。

`GET /delegations?group=active|ended` 按更新时间降序列出本人可见的委派和观察，当前查询最多返回 200 项。`parent_work_id` 关联父项，`delegation` 给出执行者、关系、状态、最近事件和待决请求。`/works/{id}/steps` 的子任务步骤通过 `detail.subtask_id` 指向子项。观察原生请求在原终端回答，委派请求可按 `answer_at` 由 Yuki 或用户回答，无主等待仅允许拒绝。共享资源的 `answer_at=resource_owner` 由机主处理。取消走原 Work 取消接口，结束观察不终止原生进程。

普通发送的每个已确认分段保留在原 Work 的结果中。明确引用插话的临时答复按发送操作归给对应请求，不混入原 Work 的结果，跨激活的再次引用也按原输入查证。插话展示期间未引用的发送仍是原 Work 的结果；Main 看过后没有单独答复这条插话时，它们也作为该请求的结果返回，因为不会再有别的答复。Work 移动后，原窗口的临时答复留在该窗口，普通业务交付沿当前投递位置。

`POST /works/{id}/move {request_id,conversation_id,previous_id}` 只接纳同人有效私聊之间的个人根任务移动。初次 previous_id 为空，之后传最近 move.id。位置用独立的 move.id 比较版本，冲突可按原 UUID 查询。快照和 SSE 的 Work 变化含 move_id，详情中的 `source` 保留原执行来源，`move` 与 `result_delivery` 指示当前位置。SDK 使用 `prepare_move` 准备同一命令。群任务、子项和他人的会话不能作为移动对象。移动保留运行状态和原预算，已受理的投递与点名的其他目标保持原计划。

`POST /works/{id}/inputs {request_id,text,agent_target?}` 接受与原发起者当前为同一 Person 的设备。App 的 `work_input`
事件、原 mailbox 的 ready 正文与 `client.work_input` 原回执在同一短事务写入。
运行中只入队。`waiting_user`、`waiting_external` 或 `suspended` 先取得原 scope 租约，再将同一个 Work 置为 queued。租约繁忙时
返回 unavailable 且不写入。原会话、generation、session、合同与预算继续保留；
输入不通知 App Main。终态返回 precondition_failed 与原状态。

请求 UUID 与普通消息共享所选原 App 空间；改操作、目标 Work 或正文返回 request_conflict。
另一台本人设备重放返回原 event_id／input_id，并复核事件、mailbox 与原请求的对应关系。
WorkSourceGuard 只接纳本 Work mailbox 证明的跨入口事件；仍检查原来源、隐私版本、
原租约与追加事件摘要。App 主会话重建不重建 QQ Work，输入被改写或遗忘则来源失效。

`POST /works/{id}/cancel {request_id,expected_revision}` 沿原 manage_work 执行与保存回执。failed 的 Work
可以取消（放弃恢复，释放协议存储）；completed/cancelled 仍返回 precondition_failed，revision 不符返回 version_conflict。
App 补充不会自动发往群里；群 Work 后续仍可能按任务内容向原群投递结果，投影明确显示
结果位置。快照、SSE、文件与参考 SDK 的合同如下。

## 快照、事件与提示

`GET /home` 在同一读快照返回 main、其他入口 entries、本人 Work 与 snapshot_at。
Work 的来源、预算、子任务数和原投递结果按这批 Work 一起读取；同步中的入口活动也批量投影，不逐项水合辅助资料。
`GET /conversations/{id}/events?after=&before=&limit=` 以内部事件 ID 分页，`limit` 默认 50，接受正整数。
只读当前本人归并集合的原私聊账本，不同原入口各自保留，群记录与无关人物的会话均为 not_found。公开事件包含正文、方向、作者类别、入口、附件引用及获准关联的 `work_ids`，不返回运行提示、路径或网关凭据。

`work_cards` 在同一读快照中按工作 ID 汇总本页已有权限的可见工作。卡片保留原标题、根 ID、状态、等待、提问、委派状态、版本、来源、更新时间和可定位的结果附件。关联次序仍按每个事件的 `work_ids` 和 `work_card_revisions` 确定。明确空对象不再读详情。旧服务缺少摘要时沿原卡片路径读取。摘要不能填入详情缓存，展开、答复及取消仍按原工作和当前授权查询，取消沿原版本检查。事件游标不代表工作状态。已载入多页时可用现有 `limit` 一次复核这个范围，继续按实际游标补全，代次或版本冲突时重新读取。

`GET /activity?conversation_id=` 读取实际进入的本进程执行 span 与诊断类别，
只报告 executing 或 insufficient，不以历史开始记录推断仍在执行；不返回提示与工具参数。
`GET /stream` 是 SSE：登记订阅后先发 sync（各入口游标与活动根 Work 的 revision），随后发送
`conversation`、`work`、`activity`、`character`、`computer` 变化提示；活动 Work 进入终态即离开快照，流随之发出不再含它的 sync。子 Work 和已结束 Work 不在快照内，单独变化时只收到 `refresh`。事实仍须经对应 GET 读取。Last-Event-ID 不作为
持久事实游标。每次重连都重新 sync。流内替换带 `replacement=true`，同批多个集合减少只发一份替换快照。当前人物由 `person_id` 给出，变化后重新核对资料。同轮提示先取并集，再按实际受影响的入口、活动、工作与回执核对。只合并同一凭据、同一批次和相同读取范围的查询。各流保留自己的交付位置。读取时新到的提示留待下一批。新连接的首个 sync 仍各自现读，并成为该共享快照，之后的唤醒不会退回更旧的读数。

同批有新消息和回执变化时也发 `receipts`。其中 `areas` 只列需要复核的范围，可含 `delivery`、`approvals`、`agent-shares`、`computer-access`，不带聊天内容、人物或审批答案。按当前可见对象向原接口取事实。投递变化只复核已打开或未结算的原请求。连接器上下线和目录变更按机主及相关授权通知，人物资料变化同时影响两处候选人列表。重连按 `sync` 重新读取。旧客户端仍可处理已有的通用提示。

服务端允许同一设备并发订阅，不设额外的连接数上限。每条连接独立接收提示。当前执行活动和单独写入的轨迹只唤醒快照中含该会话的订阅。发现新入口期间的活动仍会补读。SQLite 无行变更的写事务不广播。独立模型计量、工作租约、普通对话入场、提示投影和插件私有 KV 的独立写入、删除、过期清理不改变个人视图，只推进维护代次。忘记人物等同时改变身份或权限的写入仍须通知。单独的投递计划与请求收尾按源会话通知 `delivery`。同时更新工作、投递与事件的事务按各自可见性保留所有变化。原请求首次关联工作、投递结果变化时保留源会话的 delivery，替换快照不会触发桌面主进程的重连核对。连接器目录和设备配对码变更沿当前人物订阅通知，兼容旧端的 `refresh.areas` 分别为 `catalog` 与 `me`。无范围的 `refresh` 仍需复核授权、历史关联及子委派等快照以外的资料。仅活动提示且快照未变时不发通用刷新。15 秒静默时发送 keepalive 注释。

工作更新按原执行人及私聊所属人物的当前归并关系查找订阅。首连和替换时分别按执行人、私聊入口查询活动根，两边都能看见的工作只返回一次。0190 为前者增加按原执行人、状态与工作 ID 查找根工作的索引。多笔未指定范围的提交合并时，一张卡片的变化不能代替资料与授权的通用复核。共享预算变化也影响同预算树的可见卡片。真实步骤插入和更新时间能确定新版本时，沿已核对的活动根更新步骤标记。缺少基线、顺序不明或集合移出时回到权威读取。工作详情、子项、历史或预算变化未体现在活动根帧时，发送 `refresh` 的可选范围 `{"scope":"work"}`。刷新工作列表、已显示关联和相关详情，无需因此重取个人资料。单独的回执、目录和配对码仍分别发送。多种变化无法由单一范围表达时沿用通用刷新。旧端对未知 scope 按通用刷新处理，不改变 Client API 最低版本和连接器协议。

连接器的原操作时间线和委派详情单独出现进度时，服务端向机主、原操作执行人和关联工作读者的当前订阅发送 `refresh`，载荷为 `{"scope":"agent-progress"}`。工作读者包括原任务及发起调用任务的执行人和私聊所属人物。授权撤销后的新进度不再通知被撤销方。提示不携带设备、操作或人物 ID。打开的原生操作列表、原操作回执、委派列表、工作详情和步骤需复核。聊天事件页的工作摘要、个人资料和角色状态在该次进度中均未改变。未识别该范围的客户端仍按通用刷新处理。

权限请求、答复、共享面板可见的回执变化、工作结算或同时改变其他资料的写入保留原回执和常规同步。与其他范围合批的进度仍发通用刷新，配对码列表另外沿 `areas` 提示更新。另一项根工作的变化不能代替委派子项、终态或原操作回执的刷新。即使同轮已发送 `work`，这些操作的读者仍收到一次通用刷新。同一提交只唤醒每条订阅一次。人物合并后，原授权双方、操作执行人和原始来源不变，通知按当前归属覆盖新旧设备。共享资源审批由机主决定，普通提问交给委派发起方。即使没有单独的审批解除事件，原共享操作结束也要让机主的待审批列表收敛。请求停止不代表操作已终止。

主库 owner 在根事务确认提交并释放 writer 后同步唤醒进程内订阅，不执行 I/O；
保存点成功将标记并入父事务，回滚只丢弃这部分。最外层写入者确认整笔影响才可缩小范围，未确定的混写保留通用复核。取消若在物理提交后到达，先发布这次已确认的提示，再继续传播取消。
提示队列溢出会结束该订阅，包括被丢弃的是最后一条提示的情况。新连接重新登记与核对，
客户端在重连／回前台时用持久事件 ID 和 Work revision 补读。Bot 停机时先结束提示订阅，让 SSE 正常收尾。普通 HTTP 请求仍可完成，再由应用生命周期关闭数据库。撤销／遗忘使后续读取与流失效。

## 上传与原文件下载

`POST /uploads?request_id=&sha256=&size=&filename=&kind=` 使用原始文件字节作为请求体，
kind 为 file、image、video 或 record。服务器流式写设备／请求暂存文件并计算摘要与长度，
核验后原子发布到媒体内容寻址路径，最后在短事务登记 `client.upload` 原命令回执。
回执同时保存媒体引用的归属与元数据，不新增上传去重表或虚构聊天事件。
成功返回 media_id 与原摘要、长度、类型和期限，之后由 `POST /messages` 的 attachments 引用它，
才实际发送消息。media UUID 和上传指纹以原 App namespace 与原 UUID 生成，人物归并不重算。
同 UUID、原参数的上传 POST 与请求 GET 都读取原回执；临时文件到期或实际 cleanup 后仍返回原结果，
不重读请求体、不重新登记文件。过期资源用于一条新的附件消息时仍返回 not_found。

上传与原聊天媒体共用 24 小时原件缓存，不设单文件、会话或全局经验容量配额；真实磁盘与平台传输失败照实返回。维护清理会在删除前核实际回执引用。
`GET /conversations/{conversation_id}/events/{event_id}/attachments/{attachment_index}` 在原个人事件可见范围内下载原件，返回强 ETag；读取后重新核当前本人／入口／原事件授权及字节摘要。缺失或已经清理的过期原件返回 not_found，不通过重新下载来重置期限。事件 attachment_index 是媒体序号，segment_index 是原消息段序号；ASR 的 segment_index 只与后者关联。表情附件带 `sticker: true`（普通图片不带），客户端据此以表情而非图片附件显示。普通事件投影不为可用性提示扫描或 hash 原文件；客户端实际下载以该 GET 回执为准。

附件和产物下载都先打开实际原件，在数据库事务外分块校验完整摘要。通过授权复核后，从同一文件句柄回到开头，按客户端接收进度分块发送，并返回实际 `Content-Length`。同名路径被替换时继续发送已校验的原件。如果读取中发现原件的大小或修改时间发生变化，立即中止响应，不将变更后的内容混入原版本。发送完毕、失败或连接取消时关闭该句柄。

临时附件下载可返回 `X-Yuki-Expires-At`，值为原件实际回收时间的UTC ISO字符串。它供客户端到点重新查证来源；已接纳原件仍存在且获准读取时可继续打开，不将该时间变成新的授权截止线。稳定artifact没有这个临时TTL。桌面播放器沿已校验的精确缓存版本作本地Range读取，seek不重复下载或hash整件文件；新的打开继续核原来源资格。

已接纳消息的原件通过只读目录映射在共享沙箱 `/inputs/media-cache`，各会话的 Agent 均可按需读取或复制收藏。Main 首次输入仅有附件索引和资料，图片、视频、贴纸及普通文件均不自动展开；语音沿原 ASR 配置独立处理。
账本仅保存 media_id 和元数据，沙箱路径仅在当前运行资料提供；媒体字节及 Base64 不进入公开事件。设备上传、绑定与下载 API 的身份仍沿原合同，不因共享 Agent 环境改为匿名上传或公开下载。

`GET /artifacts/{id}?version=<sha256>` 只读取本人可见出站或本人 Work 结果引用的那个
不可变 artifact 和内容版本。App 本地 Social 投递和 QQ artifact 投递都将真实摘要写入
原出站事件；不因工作文件后来变更而改读新版本。无引用、他人引用、版本不符或来源删除
均为 not_found。账本触发器从原 segments 提取 event／artifact／version 引用；插入、编辑和删除同步维护这份索引，不复制人物或授权。下载只按原 artifact 与版本定点检查原出站及 Work 回执，不扫描无关历史或构建整个 Work 页面。文件读取在数据库写事务外，读取前后复核个人授权。

## Python 参考客户端与 CLI

主包提供 client_sdk.PersonalClient，所有操作经 HTTP；不直接访问服务器数据库、模型或工具。
yuki client 支持 pair、me、home、send、input、cancel、upload、artifact、request、
retry、pending、receipt、watch、link-code、revoke。URL 取 YUKI_CLIENT_URL，设备凭据取
YUKI_CLIENT_TOKEN；配对码取 YUKI_CLIENT_CODE，pair 的首次响应返回设备 token。
凭据不放命令参数或 outbox。--state 选择本地 outbox 文件，文件权限为 0600。
`--entry-binding <内部 App Binding ID>` 或 `YUKI_CLIENT_ENTRY_BINDING` 显式选择原入口；
Python 构造器对应 `entry_binding_id=`。每个入口使用自己的 outbox 文件。

```sh
yuki client --state ./phone.sqlite send '继续这项任务' --draft
yuki client --state ./phone.sqlite retry <原请求UUID>
yuki client --state ./phone.sqlite request <原请求UUID>
yuki client --state ./phone.sqlite input <WorkID> '补充要求'
yuki client --state ./phone.sqlite watch
yuki client --entry-binding <AppBindingID> --state ./other-entry.sqlite home
```

首次提交前持久保存 UUID、目标、规范化正文及附件引用；同号修改正文／操作会拒绝。
outbox 绑定服务器和原 App 来源 Person，并保存实际 Binding／Conversation；不绑定当前 root。
人物归并后当前本人其他设备也可恢复该原入口队列，原 UUID、正文、目标、指纹及 media UUID 不变。
冷启动旧 outbox 依据旧 owner 和服务器返回的原 App 绑定补齐入口；同进程旧 `_me` 也刷新真实入口。
不能证明原入口或凭据属于无关人物／服务器时保留原草稿，不派发或迁移队列。
显式切换入口时使用对应入口的独立 outbox，已有文件不会改绑到另一原 scope。
四态为 draft（本地草稿）、submitted（已提交待确认）、accepted（服务器已接纳）、
result（请求已有真实结束或失败事实）。普通消息按原 turn.ended 收敛；静默结束不要求额外发送，Social 事件独立表示已交付，Work 是否完成仍读取自己的 state。running/unknown 保持 accepted 并保留已确认输出，不因静默或断线推断成功。传输异常保留 submitted，先按原 UUID 查询及核对
操作、目标、payload_hash，再决定同号重试；已接纳的操作不会产生第二次派发资格。

`GET /requests/{request_id}` 在授权后附 payload_hash：SHA-256(canonical JSON [operation, target,
normalized payload])，JSON 按键排序、默认 ASCII 转义、无多余空白。普通消息 operation
为 message、target 为原 App 会话、payload 为 text 与 attachments；上传 target 为原请求来源 Person，
其余命令 target 沿原回执。当前 Person 只负责授权，不参与重算已有请求。
结果事件 ID 只取原 Social 来源和本人可读出站，不从平台消息号重建关联。

单条只读使用 `yuki client receipt <event_id>` 或 SDK 的 `receipt(event_id)`。持续跟踪用 `watch --event-id <event_id>` 或 `watch(event_id=...)`，只在重连、投递变化或原关联工作变化时查该消息，不遍历全部历史或重置本地提交状态。

无参数 watch 每次连接先消费 sync，再用公开 GET／事件 keyset 重建本人全部入口与 Work 快照；
sync、入口、Work、活动及无范围 `refresh` 触发重建。全量 Home 包含子工作，SDK 的普通 watch 也会在 `scope=agent-progress` 时复核它。独立回执和有范围的目录、配对码提示不触发普通 watch。SDK 对照 Home 前后可见工作的触发事件、结果事件与版本，关联有变时即使事件游标相同也重读受影响的入口，实际关联仍以事件页为准。结束、超时或 unavailable 会重连，即使丢的是最终提示也会重新核对。
历史删除或变化会重读投影；身份／权限错误停止并交给调用者处理。上传保留文件摘要，
重传前检查本地原件，下载核对收到字节的原版本摘要。

本地验收使用假模型、假 QQ 与临时服务；生产迁移、真实 QQ／模型和部署另行执行。
ACP 方向 A 的接入见下节；服务器经子任务工具访问用户本机原生 Agent 时，
沿现有个人设备授权与 `/agents/v1/connect`，保留原实例、执行和操作回执。
部署与生命周期见[本机连接器](../operations/local-agent-connector.zh-CN.md)。

App/ACP 无引用回复只在同会话、同人、当前代次恰有一个符合条件的 `waiting_user` 用户根任务时自动匹配。已移动任务不参加这次匹配。多个候选时不按时间选最近的任务。明确补充或跨入口接续用 `POST /works/{id}/inputs`。见[等待处理](../../src/yuki/runtime/work_wait.py)与[答复归属](../../src/yuki/runtime/work_replies.py)。

## ACP 方向 A

`yuki acp`是本地 stdio Agent，使用官方 Python SDK
`agent-client-protocol==0.12.1`、稳定 wire `protocolVersion=1`。它持现有个人设备凭据连接服务器，
不在客户端进程加载 Bot 数据库、模型或服务器工具。凭据沿 `YUKI_CLIENT_TOKEN`，地址沿
`YUKI_CLIENT_URL` 或 `--url`；原请求 Outbox 放在 `--state-dir` 指定的私有目录。

```sh
yuki acp --url https://yuki.example --state-dir ~/.local/state/yuki/acp
```

| API | 真实语义 |
| --- | --- |
| `POST /acp/sessions {request_id}` | 现有设备凭据与原 App 请求空间创建独立 ACP Conversation，返回 session_id、conversation_id、binding_id、generation；同原请求号只读取原创建回执 |
| `GET /acp/sessions/{id}` | 核当前本人、实际 ACP Binding 和该 Conversation，不接受本人 QQ/App 会话冒充 ACP session |
| `X-Yuki-Conversation: <session_id>` | 让已有消息、请求、上传、事件与 SSE 使用指定本人 ACP 会话；与 X-Yuki-Entry 同时提供时须对应同一实际 Binding |
| `POST /acp/sessions/{id}/requests/{request_id}/cancel` | 收拢该原 prompt 的现场执行及精确关联 Work，返回原请求投影和实际取消结果，不取消本人其他会话或所有 Work |

这里的路径均位于 `/client/v1`。`sessionId` 就是服务器的内部 Conversation UUID；每个原 Person
有自己的稳定 ACP Binding，每次 new 只建立一个新 Conversation。私聊唯一性沿 Binding、Presence
和已有 `thread_id`，各 session 的 generation、历史、Work、检查点与模型协议独立。人物归并保留
原入口，设备撤销使后续认证和读取失效，不把设备 token 当作 Person 或全部 Work 的生命周期。

ACP 的命令请求在原回执表使用 `request_conversation_id` 保存 Conversation＋原 UUID 空间；
原 App/旧设备回执保留 NULL scope、原 `request_person_id`、指纹和真实 device actor。
ACP 消息号、Work input source key、上传 UUID 与查询同时携带该真实 scope，不能只改某一层。
Python 参考客户端可用 `entry_conversation_id=` 选择 ACP 会话，每个会话使用独立原 Outbox 文件。

GET 原消息请求仍返回入账与已确认的 Social 结果，另有 `turn.state`（running、ended、unknown）
与真实 `turn.outcome`；由该事件发起的全部独立根在 `works` 返回各自的 `work_id/state/revision/reason/active`。只有唯一根时才同时返回 `work`。暂由其他任务处理的请求可见 `input_disposition`，open 和 sending 期间适配器继续等待，withdrawn 表示该输入已撤回。closed 表示原任务看过并已自行处理，不再有单独的答复。观察通知和借用消息来源的其他调用也不算该消息新建的目标。Main 结束、
Work 完成和消息已发出是不同事实。`work.active` 只反映原 Work 及其后代尚未退出的现场 activation，终态也要等该原执行收拢、读取已准入的尾部发送回执后再结束 ACP prompt。没有现场任务且缺持久结束事实时保持 unknown；入账 ACK、
模型 final、无 activity 或静默时间都不当作完成，不补跑原模型。普通轮结束投影复用原命令回执，
不建第二套任务、请求日志或完成计数器。

适配器 live 只发送本 session 中已确认 Social 出站，原模型 final、思考、提示、工具参数不作为
用户消息。`session/load` 分页回放完整当前可见账本中的用户与确认出站，完成回放后才返回；
它不执行 Main、不重启 Work、不推进 generation。`session/prompt` 等原 turn，必要时继续读原 Work；
等待用户、暂停、失败与 unknown 如实处理。cancel 等后台实际收拢并读完已有确认输出后，
原 prompt 才返回 cancelled；关闭 stdio 或 HTTP 连接不自动发取消命令。

取消按原事件关联的 Work 子树撤权；父 Work 已完成或失败时保留其终态，只取消仍可运行的后代。
现场模型请求按原 activation owner 捕获，不能按当前同名 scope 取消后来接管的新 Work。
已 claim 的 Social 发送继续沿原回执结算；外部精确取消保留 CancelledError，不冒充新消息替换。

首次提交前适配器持久保存原 Yuki UUID；HTTP 确认丢失先查同号，重传仍用原正文和原 UUID。
标准 ACP prompt 没有跨重启业务请求号，JSON-RPC id 只关联一次连接；相同文字的新 RPC 可能是
新意图，不按内容去重。可选 `_meta["yuki.requestId"]` 传回原 UUID，标准客户端不强制使用该扩展。

能力按实际实现声明：本轮支持 initialize、new、load、prompt、cancel，不声明 resume/close；
cwd 是客户端目录资料，不改服务器工作区，也不授予客户端 terminal/设备执行能力。
文本、嵌入文本与 ResourceLink 保原输入含义；图片、音频与嵌入二进制显式不支持，客户端文本文件读取只使用已协商的只读回调。
已确认的文件出站在 live/load 中保留原 artifact ID 与版本，ResourceLink 指向个人 API 实际下载地址，仍需原设备凭据；链接本身不携 token。普通原件使用原 conversation/event/attachment_index 下载接口；无法定位原事件或原件已清理时保留原可见引用并说明不可用，不伪造 URL 或重新下载续期。
Yuki 已退役 MCP，本轮只接受空 `mcpServers`，非空显式返回不支持。当前规范要求 stdio MCP，
因此这是已知互操作限制，不宣称覆盖所有 ACP MUST；不为对接恢复动态工具或新的审批框架。

实施范围与两轮审查直接记录在[原控制面任务书 §10](../history/2026-10/Yuki-控制面重构与多客户端接入任务书-2026-10-14.md#10-455-两轮审查与实施)。


## 控制面重构后的个人入口

App/ACP 与其他 Main 入口共用当前 Main 固定工具合同，执行处核本人来源；保留原 Work 普通回答匹配与显式 Binding 路由，每个 ACP Conversation 独立。按 Binding 读取个人入口遇到多个 Conversation 时返回真实候选，调用者使用已有 conversation_id 明确选择，不任意读取首条。

Person 的管理员资格直接保存于人物，但个人设备正文仍不解析 `/ai admin` 或插件直达命令。管理走[管理 API](admin-api.md)（operator 或获权聊天设备）或受支持的原生平台命令。鉴权不再写设备 last_used_at；GET/事件读取与初始 SSE sync 的调用链为只读，仍即时核当前撤销、人物启停与入口归属。

ACP 只把已确认属于该请求的出站作为 live 输出。取消按原事件创建的根及后代生效，未接管的输入撤回本条，暂时处理这条消息的原任务保留。首次取消的作用集合与撤回事实持久化，重复取消不会扩大范围。原请求结束与 Work 是否完成独立。已知失败重放仍能展示先前已确认输出，沿原 UUID 查证，不重新购买模型请求。


### 可选配对链接与真实参考服务

显式配置 `CLIENT_PUBLIC_URL` 后，私聊 `/ai link`、安装器与 `deploy/pair.sh` 在原一次性 chat 码之外给出 `yuki://pair?server=...&code=...`（同一 `pairing_link` 构造）；未配置时只给裸码，不猜服务器地址，也不给出 `127.0.0.1` 链接。链接只帮助填写已有信息，purpose 与 Person、原执行归属不变。公开地址可包含反向代理前缀；生产 HTTPS/WSS 沿同一入口，不因 Desktop 新开电脑入站端口。

个人 API 的 me、home、events、activity、Work、request、upload、pair 和 link-code 使用真实投影的响应模型；保留现有公开扩展字段，不因类型收敛静默删字段。

`python -m tests.support.desktop_reference_server --root DIR --state-file FILE` 仅为临时隔离测试：装配原 ApplicationContainer、SQLite、App/Work/Social、个人与 connector HTTP 路由，模型出口采用脚本化 provider，不访问付费模型或生产。旧 soul_reference_server 保持原入口。测试 state 中 artifact_id/artifact_version 来自真不可变快照与已成功 Social 发送，授权只属于 fixture 原 Person。`POST /__test/work` 在该隔离 Person 原事件下沿 WorkRepository 接纳、Social 发送问题并转 waiting_user，供真实输入、取消与跨设备回执联调；这些测试控制不进入正式应用。

## 授权他人使用我的 Agent

Agent 目录按当前连接的实例报告显示可选模型。仅在实例可用且上报清单时，机主与当前有效的被授权人可以看到 `models` 名称列表。更新目录时整体替换，断开后清除。清单不提供派发权限，不从历史用量推断。

机主可将自己的 Connector 实例[授权给另一位 Person](../history/2026-12/Yuki-本机Agent按人共享重设计-2026-12-18.md)。授权关联实例和人物，不绑定群、会话或空间。被授权人可在私聊、群、App 或 ACP 的 Work 中委派工作，列出、读取和接续实例上的会话。委派记录、Work 与回执归被授权人，`executor.grant_id` 标明授权来源。设备、实例、设备工具、观察会话（`share_observe_owner_only`）及原生资源审批仍归机主。

[执行范围](../../src/yuki/external_agents/subtasks.py)按每次委派确定。新建会话省略 `scope` 时为完全权限，可以显式收窄。接续时机主与被授权人省略 `scope` 都沿用该会话最近一次 Yuki 输入的范围，无记录时为完全权限。显式提供 `scope` 时机主可另定范围，被授权人只能保持或收窄，[超出原范围](../../src/yuki/external_agents/sharing.py)返回 `session_scope_exceeds`。

- `GET /agent-shares` 返回四组：
  - `published`：本人发出的授权，每项含 `id`、`label`、`driver`、`state`、`instance_id`、`grantee{person_id, name}`、`created_at`、`revoked_at`，以及本人资源上原操作的回执 `operations[]`。
  - `received`：他人授予本人的授权，每项含 `id`、`label`、`driver`、`state`、`provider`（机主名称）、`created_at`、`revoked_at`。
  - `instances`：本人连接器上已配置的实例，每项含 `instance_id`、`label`、`driver`、`device{id, label}`，都可授权。
  - `candidates`：与本人在同一群里被观察到的已启用 Person（`person_id`、`name`，不含本人）。这只是 Desktop 选择器的便利，不是规则。
- `POST /agent-shares`：`{request_id, instance_id, grantee_person_id, label}`。
  - 发布者须是实例所在设备的 Person，否则返回 `not_found`。
  - 被授权人须是已存在且已启用的 Person，否则返回 `not_found`；已合并的 Person 记为其合并目标。
  - 同一 `request_id` 重放返回原授权；换实例或换人重放返回 `idempotency_conflict`。
- 授权状态在每次新效果处按事实重读：`active`、`revoked`、`device_revoked`（设备移除或换了主人）或 `instance_removed`。改名、短暂离线、连接器升级、更换运行环境都不改变状态。
- `POST /agent-shares/{id}/revoke`（`stop` 可选）：立即停止被授权人的新输入；已登记未写出的输入不再派发，回执记 `executed: false`；本授权下的待审批请求以 deny 回答；每个仍在进行的委派向其父 Work 发一次 `external_agent_share_ended` 通知。`stop: true` 或 `POST /agent-shares/{id}/stop` 只是对原操作发原生 cancel，是否停止以原操作回执为准。撤销后到达的结果按原操作结算，正文不转交父 Work，时间线也不再显示撤销后的原生事件（`share_revoked_at`）。撤销后到达的提问只告知父 Work 一次（`withheld: share_revoked`），不转原文、不进入 `waiting_user`；撤销前已在等回答的记录回到 `waiting_external`（`reason=share_revoked`），已撤销记录的 `pending[]` 只留 `resource_owner` 项。多条待审批各用自己的 deny 请求 ID。
- `GET /agent-shares/requests` 只列机主资源上的待审批（`kind=permission`）：授权名、被授权人名称、`tool`、`native_method`、`request`、`options`、`received_at`，不含委派 brief 或被授权人 Work 的其他内容。`POST /agent-shares/requests/{permission_id}/answer` 与个人委派直答共用一次消费的 respond 回执，先答者生效。业务提问（`kind=question`）仍交给发起委派的被授权人 Work。服务器只发失效提示。Desktop 在机主授权页打开时随 `receipts` 中的 `agent-shares` 重读，旧服务沿用 `refresh`。被授权人一侧的卡片 `status_line` 写明在等机主审批。
- 被授权人在 `get_tasks(agents={})` 的 `shared[]` 里看到授权：`agent`（授权 ID）、`shared_name`、`driver`、`provider`、`online`、`state` 与 `allowed: ["delegate", "resume"]`，不含设备。授权 ID 可用作 `start_subtask` 的 `executor.agent`，也可用作 `get_tasks(agents={agent: 授权 ID})` 列出、读取实例上的会话。

## 让别人和我的电脑互传文件

电脑访问是[单独的授权](../../src/yuki/external_agents/computer_sharing.py)，存于 `client_device_grants`，与 [Agent 授权](#授权他人使用我的-agent)互不派生：给了一种不等于给了另一种，撤销一种也不动另一种。`access` 说明开放的能力，目前只有 `receive_files`：对方把文件放进这台电脑的 `Yuki-Received`，也从这个文件夹读取和取回文件，例如那边的 Agent 做好的图片。两个方向是同一项授权，以前给的授权也包含取回；文件夹里的文件不论是谁放的都能取，文件夹以外的都读不到。

- `GET /computer-access` 返回 `published`（本人发出，含 `device{id, label}` 与 `grantee{person_id, name}`）、`received`（他人给本人，含 `provider`，不含设备）、`computers`（本人未移除的连接器设备）和 `candidates`（与 Agent 授权同一份人选）。每项授权含 `id`、`label`、`access`、`state`、`created_at`、`revoked_at`。
- `POST /computer-access`：`{request_id, device_id, grantee_person_id, label, access}`。设备须是本人的连接器设备，被授权人须已存在且启用，否则返回 `not_found`；已合并的 Person 记为其合并目标，不能授权给自己。同一 `request_id` 重放返回原授权，换设备或换人返回 `idempotency_conflict`；同一台电脑给同一人的同一能力已在生效时返回原授权。
- `POST /computer-access/{id}/revoke`：立即生效。正在传的文件停在下一段，已收到的文件不删。
- 状态在每次使用、每一段文件前重读：`active`、`revoked` 或 `device_revoked`（设备移除或换了主人）。
- 被授权人在 `get_tasks(agents={})` 的 `shared_computers[]` 里看到 `device`（授权 ID）、`shared_name`、`provider`、`allowed`、`state`、`online`，以及同一台电脑上授权给自己的 `agents`。机主的设备 ID 不外露。授权 ID 用作 `copy_file` 的 `to_device`，或 `view_file`、`copy_file`、`send` 的 `device`；命令和画面都认作没有这台电脑。

连接器自己决定存放位置：主目录下的 `Yuki-Received/<每次传输一个子文件夹>/<文件名>`，同名文件不互相覆盖，对方只能给文件名。机主在本机关掉「完整访问」后，任何人都放不进来，也读不到。取文件时，路径可以是绝对路径、`~` 开头或相对 `Yuki-Received` 的路径，连接器解开链接后核对它确实在这个文件夹里，否则返回 `outside_received_folder`，不说明外面有没有这个文件。放文件需要连接器 0.10.12，取文件需要 0.10.13；旧连接器返回 `connector_outdated`，不会收到对应的文件命令。
