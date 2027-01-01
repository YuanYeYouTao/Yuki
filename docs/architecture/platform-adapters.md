# 平台适配与升级

本页定义平台边界。主体、会话划分和路由归[Canonical runtime](canonical-runtime.md)，消息与工具语义归[工具内核](tool-kernel.md)。

## 同一个领域运行时

QQ（OneBot 与 QQ 官方 Bot）、Telegram、飞书、Lark 和个人客户端共用身份、事件账本、Main、Work、Memory、自动化与插件 Host。后续平台继续实现同一 `GatewayProvider`，加入已有 `GatewayProviderCatalog`；不复制领域服务，不在公共服务里增加平台名称分支。

Provider 提供真实连接资料、入站投影和 `PlatformSocialOperations`。发送计划 `plan_send` 是无 I/O 的协议布局，每一项对应 Social 原操作下的一个实际派发与持久回执。`send` 每次只执行一项；原生长度限制、mentions、引用、文件上传及响应解析由适配器完成。公共 Social 管授权、原来源、预算、claim、事件和回执。媒体接口 `PlatformMediaGateway` 同样只在边界解析平台文件，并返回真实字节及媒体类型。

已由原 Conversation/Presence 或明确主动路由选定的群发送不再预先查询 Bot 自身成员状态；成员查询不能证明实际可发言。Social 复用本次准备的目标和路由，短 writer 核验真实 Binding、Presence、连接与原 claim，平台网络在 writer 外执行，ACK 后原子保存出站事件与成功回执。多候选发现仍按真实成员资料消歧：平台明确答复不在群（OneBot `ActionFailed`、Telegram 400／403）才算非成员，超时、断连等没有答复的探测保持未知并上抛，不据此判路由不健康、不换账号；实际发送失败或结果未知不换账号补发。分条继续按原配置间隔顺序派发；读取 sequence 回执批量获取原操作和账本，保留来源、隐私及部分成功事实。

原生群列表是可选的 `PlatformGroupDirectory` 读取能力。[OneBot](https://github.com/botuniverse/onebot-11/blob/master/api/public.md#get_group_list-获取群列表) 使用当前账号的 `get_group_list`。[飞书](https://open.feishu.cn/document/server-docs/group/chat/list)和 [Lark](https://open.larksuite.com/document/server-docs/group/chat/list) 通过当前应用的 `GET /open-apis/im/v1/chats` 按响应的 `page_token` 取页。其他接入未提供此列表时报告不支持。只有显式的[管理命令](control-plane-foundation.md#聊天中的管理)调用，不借机刷新接纳或发送路由。

OneBot 群从启动名单或原生管理员启用入口首次登记。QQ 官方 Bot 首次收到可接纳群事件时登记启用，Telegram、飞书和 Lark 首次接到可接纳群消息时先确认机器人仍为成员再登记启用。已有绑定沿原开关处理。

OneBot 成员探测只按原始 QQ 群号查询。登记为群名或无法原样表示为正整数群号的历史绑定，成员状态保持未知。连接变化时，批量核对跳过这些群的收发路由，保留原绑定和已有路由，继续检查其他群。单独核对该群时报告地址不可用。

已确认发送的作者直接认原发送 Presence。账号在网络请求期间退役、换人或重新登记为 Yuki，均不改变原 ACK 的作者；重复原回执沿已入账事件读取，不重新推断或修写旧作者。SDK 原生私聊扩展在发送准备时保留原 Binding，确认后不再按账号查今日人物。原生入站只走 CanonicalIngress，读取账本的 Repository 不再提供按 QQ 号码写入的旧接口。

OneBot 的实时推送和历史页有时会为同一消息报告不同的 `sub_type`。适配器只在同一消息种类内声明可对应原回执的类型。CanonicalIngress 和写入事务都按原入口账号、原生会话范围、消息键与这些类型查回执，有精确记录时优先使用。首次入账保留收到的类型、作者和内部事件 ID，再次投递仍核对原正文、发送者、时间和引用。多个非精确回执不能代替唯一原件。其他适配器未声明等价类型时沿用精确匹配。

OneBot 重连绑定实际 Presence 后，已知私聊可立即从原入口查询历史，与全局路由对账并行。群补收在该连接的对账返回或报错后重新读取启用状态及有效接入路由。各目标独立读取和处理，单个目标内按历史页里的发生时间依次回放。实时输入可以先入账，保留实际观测顺序及原始发生时间。重投依赖已有接入回执去重，不靠延时决定先后。

读取失败或缺少可解析的消息列表时，保留原断线窗口，其他目标照常处理。有效空列表算读取成功。失败日志按内部私聊会话或群绑定定位，对 OneBot 拒绝仅记录实际数值 retcode 和错误类别，省去原生账号、正文及平台返回的文案。

群补收只对有候选的历史页取原 Space 的成功开关审计。私聊和群内管理命令、原生恢复与插件启停共用原目标索引，在页内顺序合并。已关闭时段的消息不交给处理器。OneBot 历史只给整数秒时，若这一秒内有明确关闭区间且无更细先后证据，整秒内无法区分的历史消息也会漏收。带小数的发生时间沿原值比较。在线接纳不读这段历史。旧插件记录缺失的群与开关值不能推断。

同一连接在补收中再次上线时，保留已接纳的调用和未结束的路由对账。当前批次完成后沿未结清的断线窗口再查历史，覆盖上次读页后出现的消息。新连接接替旧连接时立即开始自己的补收，旧连接的取消和资源释放由原任务完成。关闭应用时等待所有仍在退出的补收任务。

历史查询可用范围及切换后的核对见[部署交接](../operations/desktop-local-deployment.zh-CN.md#替换-bot-与接续)。连接已建立不证明历史完整，历史中也可能只有媒体索引。

Provider 的 `media(handle)` 从该原生连接提供媒体适配器。附件工具按所选原事件的 `ingress_presence_id` 取原接收连接，不读取工具上下文的当前网关，也不按平台账号数字补归属。已有缓存、公共 URL 和内联资料不要求原连接在线；只有解析原生文件引用才取得原 Presence 的连接，不把旧 file_id 交给另一 Bot。App 上传沿已保存缓存读取，没有远端文件查询能力时返回真实不可用。

新增平台至少覆盖原生入站、接纳后确认、重复/编辑、连接启停、媒体、实际发送/撤回和失败事实。没有某项原生能力时，按真实不可用处理，不伪造 OneBot action 或成功结果。默认模型工具合同固定，目录查询不改变声明，权限在实际执行时核验。

## 身份与入口

业务参数使用内部 Person、Space、Presence、Binding、Conversation、事件与执行 ID。平台账号和消息定位保留在原生传输及历史 provenance。平台数字相同不证明同一人物或授权；只有真正关联的 Person 共享人物事实。

发送正文直接在原位置写 `@名字`，共同准备按目标入口的 Account 昵称与 Account＋SpaceBinding 名片解析，取最长命中后按 Account 去重，不含发送账号自己（Yuki 不按名字原生 @ 自己，私聊因此只剩对方一个候选）。真同名默认选择目标群最近真实发言的账号；目录提供可复制的 `@{account:UUID}` 用于明确指定。未知账号或外部 Bot 无需 Person 也能原生提及，无法解析的原文保留 `@`。QQ（OneBot）只把 `@全体成员` 和整词 `@all` 发成原生 @全体；`@allen`、`@all_hands` 这类只是以 all 开头的文字保持原样。不按人物主名选同人的另一个账号，不在入站时把普通 `@文字` 伪造成原生提及。原事件、重复位置与冻结历史不随此次发送改写。

私聊以 Binding＋Presence＋可选 thread 区分 Conversation，群以 SpaceBinding＋topic 区分 Conversation。同群切换接纳 Presence 不拆群身份。个人客户端同入口的多个设备共享会话。人物关联不合并不同入口的聊天历史。

旧 Conversation、primary alias、generation、Work、已付请求和真实效果回执继续沿原 ID。旧多 Bot 私聊只通过原内部事件和真实旧 alias 证明入口，不能按今天的主动路由重建归属。当前新消息按新入口规则接纳。

## 事件携带的展示资料

QQ 普通消息直接读取 SnowLuma 已附带的 `group_name` 与 `sender.nickname/card`；
Telegram 普通消息直接读取 `chat.title` 和发送者名称。真实文字或媒体照常进入原处理链，
展示字段缺失不发起额外远端资料查询。人物观察与首次入账一起完成，未知值不擦除已有资料，
明确空群名片保持清空语义；Person 独立展示名仍遵守首次补齐与显式改名规则。

QQ `notice/notify` 的 `sub_type=group_name` 使用原注册连接和既有群绑定更新群名。
各原生平台的 `/ai on`（`/ai admin group current enable`）在普通群接纳前调用共同恢复操作，保留实际平台连接、人物资格、成员探针、路由和原回执；停用群和暂停接入均可在原群恢复。恢复命令不进入聊天账本、Main 或 Memory。
Telegram `new_chat_title` 只更新原群资料；这类资料通知不伪装真人空聊天，不进入聊天账本、
JEV、Main、Work 或等待输入。资料更新不启用群、不转移绑定或改变路由。
原事件与已冻结历史的名称保持不变；没有接收到的资料保持未知，不在回复路径补查。

原生提及保留原句位置、重复次数及目标。QQ 从原 `at` segment 捕获目标，Telegram 从
`mention` / `text_mention` 捕获实体，按 UTF-16 偏移定位正文或 caption；普通 `@文字`
不生成原生提及。入账前用本次携带名称和既有本地资料生成 `@名字` 与内部身份快照，
不等待平台补查。未知名字照常接纳，不把其他成员统一写成“成员”，也不把引用中的提及
当成本条消息对 Yuki 的提及。历史和 JEV 直接消费原快照，不增加接话门禁。

## 空输入与处理状态

Telegram 没有可投影的当前正文或受支持附件时静默忽略；已有正文或媒体的引用仍保留原关系，单独的原生 reply 字段不构成当前新发言。群迁移仍沿原专用分支处理，确认更新不产生固定空输入回复。共用 Processor 对完全没有正文、附件、Bot 提及、引用内容或引用 ID 的输入，在模型固定、入账、通知当前轮和 Work/JEV 接纳之前返回，不打断正在执行的工作。QQ 的纯附件、只提及 Bot 和真实引用继续走原路径；引用解析后仍没有可处理内容时静默结束，不把旧消息自动当成新问题。媒体格式与历史投影继续遵守[媒体合同](chat-media-workspace.md)。

正在输入属于临时平台状态。`GatewayProvider.activity(handle, target)` 返回可选 `PlatformActivity`，由原 Registry/Catalog 透传；适配器提供刷新间隔、`start` 和 `stop`。原连接能力声明用 `typing_private`、`typing_group` 表达支持范围；已知 Presence 时先从内存 Registry 判断，不支持便跳过提示的路由查询和平台请求。支持或尚无 Presence 时仍用原 Conversation、Presence 和内部 source event 解析实际连接与目标。该能力仅描述连接的原生 UI 动作，不改变固定模型工具声明或提示词。QQ 当前只在私聊使用 SnowLuma 的 `set_input_status`，开始为 `event_type=1`，最后退出后由后台清理发送 `0`；QQ 群和 App 没有此原生动作时返回无实现。Main 开始和结束都不等待这些平台请求；状态服务保留清理任务，相邻同入口的提示只在后台等待原停止请求完成或超时后再开始。

Telegram 使用 `sendChatAction(action=typing)`，保真实 chat 与 topic，每 4 秒刷新；Main 退出后请求停止续期，在途 UI 请求与停止仅由后台收尾，不虚构停止 API。Telegram 的状态最多保留 5 秒，Bot 发消息时也会清除，见[原生 API](https://core.telegram.org/bots/api#sendchataction)。提示失败只记诊断并结束该提示，不改变 Main 结果或发送回执；可见状态不能证明模型成功、消息已发送或工作已完成。

生命周期与刷新参考 Memoh 本地快照 `7e40b52ec46d076c17d93e578f5fc18f88742f97` 的[适配接口](https://github.com/felinics/Memoh/blob/7e40b52ec46d076c17d93e578f5fc18f88742f97/internal/channel/adapter.go#L38-L60)、[运行时状态生命周期](https://github.com/felinics/Memoh/blob/7e40b52ec46d076c17d93e578f5fc18f88742f97/internal/channel/processing_status.go#L31-L121)和[Telegram 刷新实现](https://github.com/felinics/Memoh/blob/7e40b52ec46d076c17d93e578f5fc18f88742f97/internal/channel/adapters/telegram/telegram.go#L2428-L2484)。Yuki 的接线归属与生命周期见[主 Agent 合同](main-agent-runtime.md)。

## 公共工具

`send` 共用参数表达文字、图片、文件、真实提及和内部事件引用。平台计划可以拆为数项；部分成功分别保留，结果未知不自动重发。图片在所有平台都单独成一条（`separate_image`，Social 与插件通知共用）：文字先照常分条，引用和 @ 只在第一条，图片随后单独派发并各有回执；只有图片时仍为一条。App 文件及说明原子交付；QQ 上传与附言分别确认；Telegram 文件按实际文本和 caption 限制生成原生派发，图片不再带 caption。

`read_chat` 读取当前获准的已入账永久账本，不受 `/ai new` 上下文起点或 App/ACP 来源门槛限制。不带 target 与筛选时读当前 Conversation，带筛选未给 target 时检索所有获准入口；Person/Space/Binding 对应多个入口时直接合查，around 按内部事件 ID 定位原 Conversation。结果给可读会话名的 sources 目录，跨会话时逐条带 conversation_id，不拼接自动上下文。`target.operation_id` 可读取原发送的真实出站会话和原回执锚点，但不能冒领其他来源的回执。`get_members` 返回已观察的成员账号，不代表完整平台名册。查询不隐式请求远端历史或刷新平台群名单；只有 around 锚点自身带合并转发时，沿其原接收连接的 `read_forward` 原生操作读取第一层（QQ/SnowLuma 的 `get_forward_msg`，其他 Provider 不声明 `forward_read`，见[工具内核](tool-kernel.md#合并转发读取)）。

原生互动由当前连接的 `interactions` 提供。SnowLuma 的 send_poke 支持群和私聊，set_msg_emoji_like 只支持能定位原始序号的群消息。Telegram 设置当前账号在目标消息上的表情。飞书和 Lark 按所属应用添加表情回应。其他连接保持实际可用范围。服务端确认只证明平台接受，没返回消息 ID 的动作不创建平台消息号。详见[工具内核](tool-kernel.md)。

QQ 的 notify/poke 群通知从 user_id 取发起人，私聊区分对端 user_id 和发起人 sender_id。自发回流不再发起对话。每次没有平台序号的到达分配内部收件键，同秒两次不合并。事件保留原生目标、说明、后缀和可用的图片链接，正文、引用和提及保持为空。

默认模型的任意 OneBot action 和远端/raw 历史入口已退役。独立批准的 QQ SDK 传输扩展保留明确的 QQ 边界，不能替代通用发送出口。历史已执行工具和回执继续可读。

新 call 每次读取当前数据并核当前权限；同参不复用另一 call 的业务结果。纯向量、不可变媒体和原 call 的持久回执继续复用。内部 Work、子任务和自动化不要求在线网关或相同连接代数；真实平台操作才取得当前连接。

## Telegram 首期接入

Bot Token 只保存在平台凭据文档（见下节），由 Yuki Desktop「设置 → 平台」、`yuki setup` 或管理 API 写入。源码使用 long polling，支持普通 Bot 私聊、群及 topic、文字和常见媒体、引用、命令与原执行来源。QQ-only 可不配置此项；App/TG-only 不需要虚填 QQ 管理员或 SnowLuma 凭据。

Telegram API 与平台文件下载共用同一原生 HTTP 客户端，沿标准 `HTTP_PROXY`、`HTTPS_PROXY`、`ALL_PROXY`、`NO_PROXY` 和 CA 环境配置；修改后重新创建 Bot 容器。无需 Telegram 专属代理开关，代理失败不自动改成直连，详见[代理配置](../operations/http-proxy.zh-CN.md)。

平台更新确认表示事件已按原入口入账或明确忽略，不表示 Main 或平台发送已经完成。原更新重投返回原事件；编辑更新原事件，不再次启动 Main 或重发。原生群迁移保留真实 SpaceBinding/Space。已接纳 Work 沿原 journal 和回执恢复；普通无 Work 聊天遇进程中断，不自动重新购买模型请求或重发。Channel、Business 和 inline 不伪装成普通用户会话。

Bot 必须具备实际群权限及所需可见性。未收到的消息不属于已观察历史。Token、下载凭据和平台 file_id 留在 Telegram 边界，不进入模型工具结果；跨平台传文件沿工作区快照/字节重新准备。

### 固定工具的 Telegram 适配范围

TG 与 QQ 共用部署冻结的 [Main 工具合同](tool-kernel.md)，不按当前平台动态增删声明。

| 工具 | Telegram 路径与范围 |
| --- | --- |
| `send` | 原生文字、图片和文件；真实提及、内部事件引用、topic 与文件 caption 由适配器转换，图片单独派发，每次派发保原回执。 |
| `recall_message` | 内部出站事件定位原发送 Presence，再执行 `deleteMessage`，当前主动账号不能替代原账号。 |
| `read_chat` | 授权内部事件账本；已观察范围，不查询 Telegram 服务器完整历史。 |
| `find_contacts` / `get_members` | 内部人物、群与已观察成员目录；不冒充 TG 完整成员列表。 |
| `view_file` / `copy_file`（聊天附件来源） | 原事件附件与真实接收账号；命中缓存可离线使用，原生文件未缓存时才经原账号 `getFile` 下载字节。 |
| 记忆、终端、工作区、搜索、任务、子 Agent 与自动化 | 共用领域服务、内部执行和来源，不复制 TG 专属工具；仍需各功能正常配置与真实权限。 |

原生协议离线回归不等于已有真实 TG 账号收发验收；Token、实际网络、群权限与自然运行分别核对。

## 飞书与 Lark 接入

企业自建应用机器人使用原生长连接接收事件，HTTP OpenAPI 执行收发和媒体操作，无需公网回调。App ID 与 App Secret 保存在平台凭据文档，须成对保存。平台键 `feishu` 使用 `https://open.feishu.cn`，`lark` 使用 `https://open.larksuite.com`，按对应平台保存账号与连接。部署步骤和权限见[飞书与 Lark](../operations/feishu.zh-CN.md)。

入站正文、原生提及、引用、附件和话题投影到共同 `InboundMessage`，经同一 Processor 和 canonical 入账。平台确认等待入账或明确忽略，不等待模型回答。重投读取原事件，不重新启动 Main；当前只订阅 `im.message.receive_v1`，未接入官方消息编辑推送，不承诺自动更新已观察历史。人物关联沿原 AccountAssignment，应用范围的原生 ID 不直接充当跨平台 Person ID。

文字、图片和文件继续由 `send` 交付；原生布局和引用由 Provider 转换，消息派发与部分结果保留原 Social 回执。text 消息里只有共同解析出的原生提及写成 `<at user_id=…>`；正文自带的 `<at …>`、`</at>` 把开头的 `<` 写成 `&lt;`，不能借复述文字 @ 所有人或任意 open_id。其他 `<`、`>`、`&` 原样发送。飞书客户端对 `&lt;` 的显示尚无真实账号验收。普通图片与已有图库配图继续使用共同媒体路径。飞书原生贴纸保留类型与平台标识，普通资源接口无法取得其字节，因此不进入入站表情自动收藏。卡片交互、文档、日历、表格和群管理不在本轮聊天入口范围内。

私聊、群和话题沿原入口分别保存历史。话题的共同 `thread_id` 保存原 root 消息 ID（`om_...`），供原生 reply endpoint 使用；平台话题 ID（`omt_...`）、root 和 parent 原值保留在 `feishu_thread` segment，不将 `omt_...` 当作消息 ID 调用 reply。普通引用不另建话题。

群普通消息的可见性取决于应用权限：仅有群 @ 权限时只会接到 @ 消息；自然参与需 `im:message.group_msg` 及管理员批准，接入层不另加 `requireMention` 过滤。飞书/Lark 使用同一份固定平台工具合同；不提供原生输入状态时，Activity 返回无实现。

各原生平台的命令读取共用 `parse_message_command`，允许在开头真实提及 Yuki 后书写 `/ai` 命令或配置前缀。只在后续确为命令/前缀时跳过这些 Bot 提及；普通文字、普通 `@名字` 和其他成员提及保持原语义。此投影不改入站消息、提及位置或账本正文，停用群的恢复命令也沿同一读取方式。

## 平台凭据与热启停

Telegram、飞书、Lark 与 QQ 官方 Bot 的凭据唯一来源是 `PLATFORMS_FILE`（默认
`webui-config/platforms.toml`，Compose 中为 `/app/webui-config/platforms.toml`）及同目录 0600 的
`platforms.secrets.json`。文档按平台键各一段，只含 `enabled` 与非密设置（飞书/Lark 的 `app_id`，
QQ 官方 Bot 的 `app_id`、`sandbox`）；`bot_token`、`app_secret` 只在 secrets 文件，键名为
`<平台>_<字段>` 大写。两个文件共用一个 bundle revision，写入复用模型配置的原子替换。
`.env` 中旧的 `TELEGRAM_BOT_TOKEN`、`FEISHU_*` 不再读取，升级由 `yuki setup platforms-migrate`
一次迁移（见[管理 API](admin-api.md#聊天平台凭据)）。QQ（SnowLuma/OneBot）仍由 `.env` 与 Compose 配置。

`PlatformGateways` 是常驻的平台持有者，只注册一个 lifecycle 项，按平台键持有工厂
`Callable[[PlatformConfig], PlatformGateway]`；网关提供 `preflight/start/close/health`。启动时按文档
构造并启动已启用的平台。保存时先用新凭据构造新实例并 `preflight`（Telegram `getMe`，飞书/Lark 取
tenant token 并读机器人身份），失败则关闭新实例、不写文件、不动旧实例；通过后写文件，关闭旧实例
（断开 Registry）再启动新实例，原地替换 `gateway_health_sources` 的健康源。停用只关闭。同账号换
凭据先断开旧连接，不产生 Registry 冲突，也不同时轮询。Telegram、飞书、Lark 与 QQ 官方 Bot 均已注册工厂
（QQ 官方 Bot 的 `preflight` 以新凭据换 token 并读取 `/gateway`）。[热切换](../../src/yuki/gateway/platforms.py)先写文件再交接实例，交接失败时须分开查证配置版本与实际网关健康。新增平台除[注册 Provider](../../src/yuki/gateway/providers/__init__.py)外，需要热切换时还要接入[容器工厂](../../src/yuki/container.py)、平台配置和[管理接口](admin-api.md#聊天平台凭据)。

## QQ 官方 Bot 接入

平台键 `qq_official`，与 OneBot 的 `qq` 是两个独立 Provider。实现按 Gateway Provider 合同重写，平台事实参考 [SuInk/Diana](https://github.com/SuInk/Diana)（HEAD `0ba8eda`，已获其作者许可参考）的 `model/assistant/qq_official*.go`；接入步骤见[QQ 官方 Bot 接入](../operations/qq-official-bot.zh-CN.md)。本次没有真实开放平台收发验收，离线协议回归不代替真实账号验证。

连接与鉴权：`QQOfficialClient(app_id, app_secret, sandbox=...)` 以 `POST https://bots.qq.com/app/getAppAccessToken` 换 token，按 `expires_in` 缓存；HTTP 401 或网关关闭码 4004 只作废被拒的那个 token，被拒的写请求不自动重放。只用 WebSocket 网关（`GET /gateway`），不需要公网回调。API 为 `https://api.bot.qq.com`，沙箱只换成 `https://sandbox.api.sgroup.qq.com`。IDENTIFY 的 intents 为群与单聊（`1<<25`）、群成员（`1<<24`）与 INTERACTION（`1<<26`），不订阅频道；网关以 4013/4014 拒绝时依次去掉群成员、INTERACTION 后重连，消息 intent 不去掉。有 session 时 RESUME 并带最后 sequence，OP 9 清 session 后重新 IDENTIFY，OP 7 按原 session 重连；两个心跳间隔内收不到任何帧即判定半开并重连，重连退避从 1 秒倍增到 30 秒。凭据由平台配置在构造时传入，代码不读环境变量；`verify_qq_official_credentials` 用新凭据换 token 并读取网关作为保存前预检。

身份：`group_openid` 是 Space 的外部 ID；同一 Bot 内 `member_openid` 与 `user_openid` 相同，作为同一个 Account。平台不给 QQ 号，openid 与 OneBot 账号不互相推断或合并，人物关联沿 `/ai link` 显式完成。Bot 自己的 Presence 外部 ID 取网关 READY 的 `user.id`。群里收到平台推送的事件即证明 Bot 在群内，成员探针只据此回答 Bot 自身；平台不提供群名，Space 名称保持未知。

入站：处理 `C2C_MESSAGE_CREATE`、`GROUP_AT_MESSAGE_CREATE` 与群主开启「获取群内全部消息」后的 `GROUP_MESSAGE_CREATE`。`GROUP_AT_MESSAGE_CREATE` 本身就是点名；全量消息逐条按 `mentions[].is_you` 判定，正文里的 `<@id>` 标记投影为原生提及，表情标签按其 `ext` 名称显示。全量模式下 Yuki 自己发言的回推按已登记出站平台消息 ID 识别并直接忽略（该消息已作为出站事件入账），不按正文猜测；`author.bot` 为真的其他 Bot 消息按共用 Bot 消息规则不触发回复。引用消息（`message_type=103`）的被引用正文与附件取自事件内 `msg_elements`，`message_scene.ext` 的 `ref_msg_idx` 经持久对照换回平台消息 ID 后由共同入口关联原事件；对照不到时只保留引用内容。附件带平台下载地址，由共用媒体路径读取。WebSocket 事件没有逐条确认，入账失败只记日志。

出站被动回复：Social 把本次回复的内部来源事件 ID 随 `TransportTarget.source_event_id` 交给适配器，适配器只在该事件由同一 Presence 收到时取其平台消息 ID 作为 `msg_id`；同一 `msg_id` 的 `msg_seq` 取该 `msg_id` 已有出站投递记录的最大值加一，重启不从 1 重来。不预判窗口与次数，以平台错误码为事实：40034128 记为 `QQOfficialReplyLimit`、40034105/40034102 记为 `QQOfficialProactiveRefused`，都是确定失败回执且不重试；40054005 换下一个 `msg_seq` 只重发一次。没有来源事件的投递（定时任务、SELF 主动消息、无来源的 Work 结果）：群挂在同群最新一条入站消息的 `msg_id` 上，没有入站消息时记 `QQOfficialNoDeliveryPath`，从不发送不带 `msg_id` 的群消息；单聊先带 `is_wakeup`，平台回 40034122/40034123 时按普通主动消息再发一次，仍被拒如实失败。超出窗口的旧来源事件同样以平台拒绝为准，不改投私聊或其他平台。

布局与媒体：无提及的文字以 `msg_type 0` 发送；群内提及只能写在 Markdown（`msg_type 2`）的 `<qqbot-at-user id="member_openid" />` 中，单聊提及保持正文文字；`@全体成员` 不可用。引用回复把目标平台消息 ID 换成持久对照里的 `REFIDX_` 填入 `message_reference`，对照不到时不带引用照常发送。图片（`file_type 1`）与其他文件（`file_type 4`）分片上传换 `file_info` 后以 `msg_type 7` 发送；文字与媒体拆成两项分别回执，上传失败即确定未发送。撤回调用原平台消息的 DELETE。

持久对照：迁移 `0157` 新增 `qq_official_messages`，按 Presence 与平台消息 ID 保存入站 `msg_idx`、出站 `ext_info.ref_idx`、出站所用的 `msg_id`/`msg_seq` 与入站时间。它只服务于平台引用、被动回复序号、自发回推识别和无窗口投递的入站锚点，不承载身份或业务归属。

当前不支持私聊 `stream_messages` 流式交付、Markdown 模板、按钮、`INTERACTION_CREATE`（若启用按钮须先 `PUT /interactions/{id}` 应答）、语音与视频的原生发送类型、正在输入、合并转发读取与频道。这些能力不声明，按真实不可用处理。

## 从已有数据升级

多平台接入相关历史迁移包括 `0122` 会话入口、`0123` Memory 操作身份、`0124` 通知 Conversation、`0126` 监控目标、`0127` Rebuild 原 canonical 目标与 `0128` 通知原媒体 handle。保留既有库、挂载和配置，运行真实随包迁移；不能 `stamp` 跳过，也不能覆盖旧库来回退代码。

当前 [Plugin API 10.0](../plugin-development/api-10.0-migration.md) 已移除群聊评分接口，Main 合同随固定声明生成新 revision。插件的 Person/Space 参数使用内部 ID，通知可明确原 Conversation；同名参数旧的裸平台号语义不能静默沿用，身份升级见 [API 4.0 迁移](../plugin-development/api-4.0-migration.md)，旧表情 facade 退役见 [API 5.0 迁移](../plugin-development/api-5.0-migration.md)。原位置提及快照见 [API 6.0 迁移](../plugin-development/api-6.0-migration.md)，独立 Session 无效参数退役见 [API 7.0 迁移](../plugin-development/api-7.0-migration.md)，历史查询可选扩展见 [API 7.1 迁移](../plugin-development/api-7.1-migration.md)。旧 frozen 请求、checkpoint、通知 source、outbox 和回执不改写成新调用。迁移 0141 一次替换双归属表，保原 UUID 和原 Work；使用退役工具合同的私有链只读封存，在现有新链边界以当前合同继续，不保旧执行器。

监控旧状态只按真实历史 grant 迁移。来源未知、存在歧义或目标合并冲突时，完整保留源 JSON 并报告具体升级问题，不能创建空状态覆盖它，也不能用今天的同数字账号猜 owner。监控迁移保原游标、源指纹、正文、notification/source_event ID、状态和已接受投递，不能重新抓取或重发代替恢复。

养鲲与 GitHub Monitor 分别在独立 [Yuki-Kun-Game](https://github.com/Institute-of-Agent-Life/Yuki-Kun-Game) 和 [Yuki-GitHub-Monitor](https://github.com/Institute-of-Agent-Life/Yuki-GitHub-Monitor) 仓库维护；主仓库不再附带这两个插件的代码、测试与专用工具。插件 ID 不随仓库转移更名，原配置、KV、授权与回执保留；插件数据升级由各自仓库维护。

本地验证与实际平台、付费模型、合并、Release、上线分别记录。离线 payload 和缓存字段回归不证明真实缓存命中率；usage 缺字段时保持未知。实施与当前验证见[实施记录](../history/2026-10/Yuki-299与多平台解耦实施记录-2026-10-16.md)。

多平台解耦历史验收另见[复审记录](../history/2026-10/Yuki-299与多平台解耦复审记录-2026-10-16.md)。
