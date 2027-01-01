# Yuki canonical runtime

本文描述永久主体与 canonical 运行时合同；运行时只支持 canonical schema，
数据库版本以随包 Alembic head 为准，启动由 `persistence/schema_guard.py` 读取；
当前应用与数据库基线统一见 [README](../../README.md)。
跨模块开发遵循 [共同架构约束](development-contract.md)。

普通启动只核数据库版本、表列及维护真实事实的触发器，不扫描全库业务数据。加速索引由迁移建立并在查询测试中验证，缺少加速索引不阻止正常启动。
全库外键完整性在冻结迁移或显式离线审核中校验；正常连接继续启用 SQLite 外键写约束。

## 永久主体与身份

一个数据库对应一个永久 Yuki。Yuki 的人格、SELF、记忆、设置、插件状态和自动化不属于
某个 QQ 号、网关实现或某条 WebSocket 连接。

核心身份对象如下：

- `Person`：一个永久的人类主体。人物记忆和长期偏好按 Person 保存。
- `Account`：唯一的平台原生账号及昵称等账号资料；未知账号和外部 Bot 也可登记而无 Person。
- `AccountAssignment`：账号的一段归属，只有 person／yuki 两种；每个账号至多一个未结束阶段。
- `IdentityBinding`：Assignment 的 person 类型投影。一个 Person 可以有多个 Binding，也可以没有账号。
- `Space`：永久共享空间；QQ 群只是它的一种外部表现。
- `SpaceBinding`：Space 与外部群号的绑定。
- `Presence`：Assignment 的 yuki 类型投影，保原 Presence UUID，不是第二张归属事实表。
- `CanonicalConversation`：私聊按 IdentityBinding＋Presence＋可选 thread 区分，群聊按 SpaceBinding＋topic 区分。
  同一 Person 的多个入口分别保有历史、generation、检查点与模型 session；Memory 仍归 Person。
  `/ai new` 只推进命令所在会话的 generation。

第三方机器人使用 `external_bot` 作者类型，不创建 Person 或人物记忆。已证明原生账号、
但不能证明历史归属阶段的首次迟到消息使用 `account` 作者，保存内部 Account，不猜 Person。
另有 `person`、`yuki`、`system` 作者；命令、插件和自动化属于 event origin，不是作者类型。

[归属变更](../../src/yuki/identity/canonical_repository.py)使用 active／disabled／ended。暂停保留归属，结束才释放账号；恢复原阶段与
结束后重新登记不同。人↔Yuki、换人和真解绑后再绑创建新阶段，同人重复关联只读返回。
首次从无归属的账号可自动登记；有过阶段的账号不靠重连复活旧 Presence。角色变化不关闭
物理连接，也不改原作者、Conversation、设备 namespace、接入与投递回执。

## 人物归并、账号转移与名称

`persons.merged_into_person_id` 只表示经认证证明属于同一人的归并，直接指向最终人物；
目标没有指针。A→B→C 时原 A/B 都指向 C，重复归并只读返回。Person 可以没有账号。
原 Binding、事件、私聊 Conversation、原 Work/source、已付模型输入与效果回执继续保存原 Person ID；
当前目录、人物资料、获准记忆、管理权及配置查询才解析当前人物，不批改历史。
人物历史入口发现及获准的人物范围读取沿同人关系包含原入口，仍分别读取实际 Conversation；
新挂接账号归当前人物，旧 Binding 的原归属和停用事实不变。
没有第二套人物映射、全库迁移开关、身份缓存或惰性资料搬迁。

已认证 `/ai link` 同人关联调用人物归并；operator `binding transfer` 明确把账号转给另一人，
结束旧 Binding 时段、创建新 Binding，原历史仍归原人。已停用人物、设备、grant 或执行的
撤权事实不会随归并复活；当前人物停用影响其全部入口，来源已停用也不误停目标正常入口。
超级管理员资格持久化于当前 root Person 的 `is_superuser`，不再从 QQ Binding 或环境名单推导。
账号转移不携带资格，账号停用/解绑不删除原人资格；Person 停用保资格并暂停使用。
同人合并不改写任何人物的 `is_superuser`，也不改变来源 enabled：来源当前 root 有资格而目标当前 root 没有时拒绝归并（`superuser_merge_direction`），此时改为把目标并入来源，或先显式授予目标；目标有资格时，并入的来源按最终人物取得当前资格。reader 准备时判定，writer 按两个 root 的原资格指纹复核，变化即重新准备。实际使用同时核原人物与最终人物启用，历史成员的旧 true 不作 fallback。设备凭据不成为 operator 凭据。
原来源的停用可按其内部 Person ID 明确恢复：管理查询分别展示来源和当前人物的启用状态、revision；enable 只恢复该来源及其当前人物，不批量恢复其他成员，也不撤销设备、Binding 或执行自身的停用事实。

人物名称是可空、可修改、允许重名的 `Person.display_name`，不参与身份或授权。
首次非空观察补齐空名，后续账号昵称变化只更新账号与别名；旧数据按最近全局 nickname 回填。
明确改名保旧名为别名；归并保目标主名，目标空时采用来源主名，来源主名入原人物别名。
目录与资料按当前人物读取主名，无账号人物也能读取；未命名显示占位不落库。
账号昵称认 Account，群名片认 Account＋SpaceBinding；同人的多个账号不会互相覆盖名片。
入站识别同平台的 Yuki 账号只读取当前启用的 Presence 所属 Account 的外部账号。私聊观察只重核原 Binding、原人物与当前根。带空间的观察同时核对 Space 和所携带的 SpaceBinding，并更新原人物的会员记录。
Membership 只记录原 Person 在 Space 中的首次、末次观察时间，不再保存账号群名片。
人物别名与事件当时名称保原来源，同人目录命中及共同群按人物去重。

人物资料只观察当前真实事件携带的昵称、群名片和已知标记，在首次入账的同一事务更新
原人物、Account、别名与账号名片。缺失字段不擦除已有资料；明确的空群名片可以清空
当前名片。事件当时名称仍按原消息保存，不用库中的旧名字补写该事件，也不改过去的
公共历史。缺少名称不阻止接纳或回复，人物身份与权限继续使用内部 ID。

本群机器人标记属于已观察的 Account 与 SpaceBinding 组合，保存在 `account_space_profiles`。
名片刷新与标记修订独立。账号换人不搬动标记，人物合并不扩散到其他账号，同一 Space 的不同平台绑定互不影响。
新入站在原绑定上按发送账号核对标记，命中时按 `bot_message` 停止触发。首次补收沿当时接纳状态，
已有传输回执与原事件保留当时事实。群内配对提示、启用与恢复入口也要核对，不能靠提前回复相互触发。
手动标记和平台识别、部署级忽略名单独立。管理入口见[控制面](control-plane-foundation.md#聊天中的管理)。

群名来自普通入站消息或真实平台资料通知，更新原平台的既有 SpaceBinding 与 Space。
普通消息随首次入账观察群名和 last-seen；独立资料通知遇到相同或空群名只读返回。
改名不修改启用设置、路由或聊天历史。独立资料通知不建立聊天事件，
不触发模型，也不要求先远端补齐资料。没有资料时保留已知值，不另设刷新缓存、TTL 或 worker。

当前 Runtime USER 配置保目标有效键，来源独有有效键连原行 ID/版本迁入目标。
Plugin USER 配置按整个对象归属：目标已有对象则保目标；目标无对象才移动来源整组原行，
不拼成双方都未配置过的混合对象。
来源冲突行只保历史，不作 fallback；unset 和再次归并不会使它复活。原配置审计仍可查，
rollback 核对原行与修订，旧审计跨归并只沿实际配置移动审计确认，不凭相同值和版本冒领另一行。
Plugin-global KV 不改键值、版本或原所属。目标已有主动路由优先，未设置时只继承来源已有路由，
不为归并猜一个账号；当前路由 SQL 与派发复核认可同人来源 Binding，原物理发送证明保持原件。

归并先在一致 WAL 读视图准备人物族、配置冲突和审计正文，再进入主库 writer。
writer 复核两个 root、完整相关配置成员、原行版本和旧名别名的缺席状态；只有丢弃行需要核原值，
目标对象中无关字段的更新继续保留。路由在应用前从当前 writer 读取，并结合 Registry 的实际候选重算继承。
准备来源变化时只重备本次数据库操作，保原请求 ID；数据库提交或回滚未知时按原回执查证。
不持 writer 做外部探针、历史渲染或配置 JSON 审计快照。
人物遗忘按完整归并族清退敏感资料，原无正文 Social 回执可保原来源 ID；
已确认发送可结算原成功且 `event_id=None`，不重建正文、人物、会话或重发。

迁移 `0129` 增加归并、人物名称及原 App 请求 scope，并解除 Social 原来源会话的生存依赖；
保原事件、请求 hash、UUID、预算和回执。App 各入口与稳定原请求 namespace 见[个人客户端合同](client-api.md)。

## Conversation 与事件账本

平台适配器先将原始消息投影为正文、附件、按位置保序的 mention 和 reply，再解析 Person、Space、
Presence 与 canonical Conversation。新输入用完整 `ingress_key` 在原接收 Account、协议 chat/topic namespace 和 event_type 下去重，去重先于推进输入版本，重投不抢占回答原事件的轮次；
原账本信封资料存 `origin_key`，真实可引用消息号另存可空 `native_message_id`。内部来源和恢复只认
原 event/operation/outbox/request ID。平台账号、原 Provider 和 Gateway 继续保留作出处，不承担业务所有权。

迁移0155原样改名旧信封列，保原PK/FK、历史receipt及原件字节，只回填可证明的native引用。Memory
既有来源fingerprint仍使用冻结wire键 `platform_message_id`，值取原 `origin_key`；native字段不加入
旧hash编码。历史自动化的冷来源列和不可变authority/actor JSON保留，新活DTO不再携带无用平台来源。

原生 mention 在入账前用已有本地资料解析展示名，正文原位置写为 `@名字`，结构化 segment
保存原位置、名字与已知的 Person/Presence；重复提及不丢失。Main 与 JEV 读取同一份命名
正文，不在各自装配时补查平台或改写名称。唯一例外是 Yuki 自己：`kind=yuki` 的原生提及
与 Yuki 发出的消息在提示中按当前角色名渲染（如 `@Yuki`，提及字段写
`Yuki(显示为Agent)`），原快照与入账正文不变；其他成员、同名成员和普通 `@文字` 照原快照。
角色改名后新渲染的历史使用新名，已冻结片段不重写。引用优先使用原内部事件保存的正文和提及快照，
没有原件时保留引用本身携带的资料，不用今日 Binding 推断过去的对象。新增快照不重渲染
旧冻结历史，不清空公共检查点或更换 epoch。

入账后沿运行时快照和工作来源传递内部 `trigger_event_id` / `source_event_id`，按
`chat_events.id` 定位并核验会话。原生去重、引用、撤回和投递关联可核对平台号，不能用它重建已有内部事件或业务归属。
`canonical_event_id` 是另一种关联标识，不能与整数账本主键混用。

历史 alias 只用于稳定兼容键。多个 alias 可以指向一个 canonical Conversation，当前插件 SDK
读取固化的 primary alias。新入口使用 `conversation:<id>` 作为 primary alias；私聊解析统一经过
Presence 的平台和对方账号所对应的有效绑定，旧 transport alias 只作历史定位。
已有 turn 或读版本直接使用其 Conversation ID。连接重建、Provider 更换或路由接管
不推进 generation；自动化沿原创建会话执行，投递目标不改换创建者的来源。

迁移 0120 保留旧会话及全部事件、Work、回执与检查点 ID，把旧会话归到 primary alias
对应的绑定；不能唯一确定时中止。其他绑定下次入站建立新会话，旧 alias 不搬迁。
Person 隐私遗忘覆盖其所有入口会话。

公共历史由该 Conversation 的已选 compact 检查点和覆盖点后的原消息组成；原始
`chat_events` 始终是证据源。检查点不进入 Memory，也不授予权限。
容量判断沿 Main 的真实完整请求，装配阶段不截短历史或等待独立后台摘要。

插件外部事件保持 `external_event` 独立账本类型，不伪装为 Person 发言。插件的主动触发只是一个
可靠 WakeupRequest：它加载同一 canonical Conversation 下普通聊天使用的完整稳定 snapshot、
compact 检查点、raw history、按需 Memory 工具、Prompt compiler、工具 schema 和模型 profile，事件摘要只作为本轮
最后一条临时 user input，既不落入聊天历史，也不形成插件专属短上下文。Yuki 成功发送的主动消息
仍是普通 outbound `message`，并通过 `caused_by_event_id` 永久指向来源 external event。模型历史与
公共消息渲染保留因果来源标签，平台正文不被改写。
Yuki 的其他出站消息也可以用 `caused_by_event_id` 指向请求它的已入账真人消息（可在另一个 Conversation），
用于跨会话转达的来源标签（见[主 Agent](main-agent-runtime.md)）；插件回复仍只指向本会话的 external event。

ACP 使用共享 Presence 与每个原 Person 的稳定 Binding；每次 `session/new` 在该入口新建独立 thread／Conversation，`sessionId` 就是 Conversation UUID。原 App、QQ、TG 的空 thread 入口保持不变，人物资料与记忆仍归 Person。请求按实际 ACP Conversation＋原 UUID 查证，不按平台消息号重建归属。协议、结束与取消见[个人 API](client-api.md#acp-方向-a)。

## 平台入口与原生适配

会话划分见[永久主体与身份](#永久主体与身份)。各平台接入、适配器能力与升级见[平台适配](platform-adapters.md)。

GatewayProvider 提供连接事实、接入投影和实际原生社交操作。公共 Social 准备内部目标、核授权、claim 原操作并记录回执；各适配器编码文本、提及、引用、文件及协议实际限制。原生引用namespace由既有operations的纯codec
描述，QQ/飞书包含原接收Account，TG引用认真实chat；可信内部reply不再按native号重新解析。无真实
native号保内部reply关系，协议不发送伪引用，撤回返回实际不可用。Provider 的纯发送计划不发送消息，每个实际平台步骤各有原回执。公共层不调用任意 OneBot action，也不按 Telegram/QQ 分叉一套领域服务。

注册Provider声明 `local_ledger` 的入口直接在原短writer中claim、append、结算成功与Work效果；不调用
App send noop，也不写伪平台号。本地通知先冻结媒体为精确artifact/version，在最终SQL时核原attempt
与有效lease，再原子append和标sent。远端沿原 claim 派发并按原回执结算，平台上传、发送等步骤按实际协议处理。真实晚到确认不因
本地新发表的lease规则被抹掉。恢复认原operation/outbox与event FK，不扫描平台列猜成功。

普通群聊超出个人或群的现行额度时保留拒绝原因，不再发出或记录提示消息。私聊、App 和显式命令沿原入口反馈。配对命令在入账前单独核验，见[客户端配对](client-api.md)。

平台接收确认只说明该更新已入账或已明确处理，具体机制见[各平台合同](platform-adapters.md)。普通无 Work 对话在进程中止后不自动重买模型或补发；已接纳的 Work、原工具和未知效果按各自持久执行/回执恢复。不能把 native ACK、事件入账、Work 接纳和平台送达混称完成。

公共会话历史和成员目录只返回已观察账本与内部人物 ID，明确标注 observed。合并转发只在 `read_chat` 以 around 显式读取外层事件时，经原接收连接的 Provider 原生能力读取第一层；原确认事实与独立批准的 QQ SDK 传输扩展保留。跨平台同数字不会继承 QQ 忽略机器人、超管或隐私归属。

## 三类平台收发路由

平台收发使用三类持久路由；这不是根据问题内容选择模型或搜索服务的路由器：

1. Person 主动路由：决定主动私聊通过哪个 IdentityBinding 和 Presence 发送。
2. SpaceBinding ingest 路由：决定一个外部群的唯一入站 Presence，阻止多账号扇出重复处理。
3. Space 主动路由：决定向 canonical Space 主动发送时使用的 SpaceBinding 和 Presence。

路由变化只增加 RouteGeneration。路由暂停时失败关闭；群 ingest 不匹配的事件在策略、账本正文、
Agent 和 Memory 之前丢弃。事件触发的即时回复优先复用本次 ingress 连接，主动发送才读取持久路由。
Person／Space 主动路由的自动选路歧义不写入持久暂停，也不改原入口或 RouteGeneration。
原入口仍可用时保留；原入口离线且有多个替代候选时只报告本次歧义；原入口重连或候选变为
唯一后，沿既有选路规则恢复。无候选保留原入口，实际发送仍核当前连接。群 ingest 路由不变。
已有 `paused` 保留人工暂停和账号转移保护；旧数据未记录暂停原因，升级不根据当前连接健康
批量解封。确认原人物、Binding 归属及 Presence 后，由本人通过现有 proactive-route 的
revision 校验显式选择入口恢复；选择原 Binding 保持原默认平台。未知原因的旧暂停继续保留。
已由接入层验证的群消息（包括 `/ai new`）在写入时复核持久 ingest 路由与 Presence；
处理期间原 WebSocket 断开不撤销已收到的消息，路由暂停或改绑仍拒绝写入。
真实已认证入站连接对应既存、未暂停的同 Presence ingest pin 时，在当前入站会话内只读核验
Binding、Presence、Registry 当前连接代次与能力，无需再次远端查询自身群成员资格。
此结果不授予写权限；账本首次写入仍执行原持久路由围栏。[路由器](../../src/yuki/identity/routing.py)在冷接入、恢复或发现群候选时按需核验实时成员资格，路由变更沿原 CAS。已选定 Presence 或已有有效主动路由的发送核当前连接和发送能力，不逐条探测自身是否在群。

Yuki 主动发起私聊（`proactive_turns`，由看门狗登记，收件人是超管或停住任务的发起人）只读取人物已设置的主动路由：
`resolve_send_for_person` 之前先确认 `person_active_routes` 行存在且未暂停，不为此调用
`cas_takeover_person` 建立路由；Binding＋Presence 经 `conversation_for_binding` 定位该入口已有的
私聊 Conversation（主动路由的设置本身要求它存在）。原 Person ID 是回合的收件人，回合与 Social
回执不随今日账号或路由变化改写；路由缺失或暂停时不发送、不改用其他平台或群。

冷 ingest 恢复只保留短生命周期计划：原 authenticated connection 快照、Presence revision 和
SpaceBinding owner/revision。外层数据库会话结束后才执行成员探针及恢复；准备/探测阶段总计
10 秒 deadline 不包围物理提交。路由写入的新事务核验这些版本及原 route CAS，完成后 fresh
admission 再确认原连接与 pin。探测或 CAS 前取消不安装路由；提交确认未知直接传播，不盲重试
或反向删除可能已提交的路由。数值日志分别报告初读、探测准备、恢复和 fresh recheck，
恢复包含 CAS，不能将其耗时称作纯数据库锁等待。

群开关只有 Space `enabled` 一处。群内 `/ai off` / `/ai on` 是 `/ai admin group current
disable|enable` 的简写，由 `parse_command` 归一到同一管理命令，不新增状态。Space 关闭时，
Processor 在入账前按 `group_disabled` 拒绝该群全部入站：普通消息、@ 与前缀呼叫、`/ai` 命令、
插件直达命令和 `/ai plugin run` 都不入账、不进 Main 或插件，超管也不例外；非超管的
`/ai on` 不回复，同样在入账前拒绝。出站同样核这一开关：
Social 发送（含 Automation 与插件 `messages.send_*`）、插件 `onebot.send_*` 的投递校验、插件通知
与后台回合的目标核验都拒绝已关闭 Space；已提交的回执按原 operation 读取，不重发、不改写。
群内超管的 `/ai on`（`/ai admin group current enable`）使用共同的确定性控制入口，不是绕过 ingest 的聊天事件：原生平台入口
验证真实事件连接与同平台管理员 Binding，恢复服务保留健康接入 pin，否则仅接受唯一通过实时成员
探针的候选。群启用、必要的两张群路由变更、审计和幂等回执在同一个 `BEGIN IMMEDIATE` 中提交；
重验身份、路由 revision 与连接快照，冲突整笔退出。命令及回执不进聊天账本、模型或Memory，不修改 ConversationGeneration。普通消息、插件和其他管理命令仍受原围栏限制。
尚无 SpaceBinding 时，上述超管控制入口也可首次登记：按 Registry 中同平台当前连接的内部
Presence ID 有界读取并在写事务前完成实时成员核验，要求唯一候选就是事件所在账号。writer 重验
原连接、Presence revision 和外部绑定仍不存在，再将新内部 Space/Binding、两条路由、审计和回执
一起提交；竞态或多个候选不创建身份，也不采纳或替换期间新出现的 owner。已有绑定继续按原
内部 Space 恢复；首次登记不创建聊天事件或会话，后续普通消息才走正常入库与会话建立。
原 Context 的同一内部 request 重放先按 principal/request 索引核验原回执及其内部 Space owner、
载荷 hash，再返回已处理；请求 ID 被不同载荷复用则拒绝，不依外部群号重建已登记的 owner。

## Gateway Registry 与 Provider

GatewayConnection 只存在于进程内 Registry。Registry 保存 Provider、Presence、连接句柄、能力、
健康状态和 ConnectionGeneration；连接对象、token、Cookie 和 QQ 登录数据不进入数据库。

ASGI 应用先等待 NoneBot 停止适配器并收拢其连接、断连回调，再关闭 Container 和数据库。
回调中的路由对账在应用仍持有数据库时完成，正常运行期间断连继续执行相同对账。
应用持有的数据库实例锁在这些资源关闭后释放。Telegram、飞书/Lark、QQ 官方 Bot 与 App/ACP
由 Container 的既有反向关闭顺序收拢各自入站任务，随后才释放数据库依赖。

[内置目录](../../src/yuki/gateway/providers/__init__.py)登记 SnowLuma QQ/OneBot v11、QQ 官方 Bot、Telegram、飞书/Lark 和进程内 App/ACP。既有 GatewayProvider、
GatewayConnectionProfile、Catalog、Registry 和 ProviderOneBotAdapter 继续承载可替换网关，
provider 标识仍是通用字符串，不把业务核心改成品牌专用逻辑：

- 不同 QQ 可以通过 SnowLuma 同时在线。
- 同一 OneBot 账号只能有一条活动连接；重复连接在 Adapter 和 Registry 两层拒绝，新连接不会挤掉旧连接。
- 同一 Provider 的重连、迟到断连和重复 socket 仍沿原连接合同处理。
- 更换网关实现保留原 Presence 与业务 owner；连接变化不复制 Conversation、Memory 或历史。
- App 使用迁移 0121 的 Presence 与配对生成的绑定，登记本地连接；它不表示 QQ 已连接。
  连接必须显式选择 provider_id；目录只负责实际适配器，不按正文猜平台。恢复工作者启动前登记 App 连接。
  App 普通消息先提交 canonical 事件，只有首次创建再通知原轮次协调器和 Main；HTTP 返回或
  客户端断开不取消处理。输入文本走个人聊天，平台 `/ai` 控制命令仍在平台入口使用。
  App 出站由原 Social 事务写账本与回执，不调用 OneBot，不伪造外部消息 ID；确认丢失时查原回执。

历史账本的 `ingress_provider` 保留当时真实来源，旧 `napcat` 字段不迁移成 `snowluma`。
读取历史不会重新装配退役 Provider，也不能据此重发或重跑旧效果。

QQ Provider 只承诺 Yuki 使用的 OneBot 核心能力。Provider 私有 action 不进入跨 Provider 合同，
不支持时必须显式失败。

SnowLuma noVNC 与 WebUI 的宿主监听分别由 `SNOWLUMA_NOVNC_BIND_ADDRESS` 和
`SNOWLUMA_WEBUI_BIND_ADDRESS` 控制，默认均为 `127.0.0.1`。设为 `0.0.0.0` 属于显式扩大攻击面，
部署方必须同时提供强密码、防火墙和可信来源限制；OneBot HTTP/WS 与 VNC 原始端口不得公网暴露。

## Memory 与扩展

Memory 使用 canonical owner 分区：SELF 属于永久 Yuki，PERSON 属于 Person，GROUP 属于 Space，
PERSON_GROUP 表示某 Person 在某 Space 中的共同经历。证据保留真实事件来源，读取仍受作用域、
权限和内容能力约束。Presence 或 Provider 变化不会复制或迁移记忆。

偏好、自动化目标、插件状态、Speech 和配置投影均使用 canonical owner；表情原件与标签由共享沙箱文件保存。
定时 Main 保留真实创建主体、原触发场景和 generation；SELF 保自身主体和来源，
Person 按原永久身份与当前同人关系核权限，纯内部工作无需当前账号或发送路由。发送由共同 Social 按明确目标和当前路由处理，
触发群与 Presence 不构成额外的发送目标菜单。路由暂停只控制实际发送，不阻止内部 Main 工作。

Plugin API 当前为 [10.0](../plugin-development/api-10.0-migration.md)，Host 加载同主版本且所需次版本不高于 Host 的插件；已批准 manifest
仍需精确匹配。兼容键仍使用 primary
`conversation_key`，SDK 还可读取可选的 person、space、conversation 和 presence ID。
插件不能伪造管理员、绕过 Capability 或直接选择任意 GatewayConnection。

## 管理入口与客户端接入

原生平台消息与 App/ACP 聊天共用 MessageProcessor、Main 和领域服务。[个人客户端 API](client-api.md)使用聊天设备凭据，提供消息、Work、SSE 与文件访问。个人聊天正文不执行 `/ai admin`。

[管理 API](admin-api.md) 接受 operator 或有效聊天设备凭据，按主体的实际能力授权。原生平台的管理命令与 HTTP 共用[控制面](control-plane-foundation.md)操作、领域服务与原命令回执。请求不能自报主体或凭管理权限以 Person 发言。

## 数据库与安全边界

事务准入、读快照、取消和提交见[SQLite 与诊断](development-contract.md#6-sqlite-与诊断)。
已有身份、Conversation 和别名的入站接纳保持纯读，只有缺失的目标才进入短写并复核不存在条件。
首次消息入账的正文、分词、账号观察和 transient 事件在准入前准备，writer 重绑当前行后，
原 receipt、事件、媒体索引、FTS 和水位一次提交。重复原 receipt 保纯读回放。

人物遗忘保留一整个隐私事务，包含 Work、投影失效、trace 隐私代次、领域删除与脱敏。
清除先在一致 reader 准备人物族、历史 Assignment、私聊、正文脱敏和 FTS 分词。
私聊随人物删除。共享会话保留 generation、起始水位和租约，事件删除或脱敏使旧投影失效。
按原人物、触发事件、实际输入、等待命中、运行来源和明确复制的证据选取 Work。
父任务能保存子任务结果，子任务能继承原指令，因此沿父子关系清退相关树及其原生资源。
同群可见历史不构成任务归属。无关 Work 保留原 ID、预算、回执和等待，接续按当前来源复核旧请求。
删除沿用准备时的同一 SQLite 读快照，按原 writer 队列准入，第一条真实写入将该快照升级成写事务。
并发提交导致 SQLite 拒绝升级时，只有确认回滚的 SQLITE_BUSY_SNAPSHOT 可以重试。
在新的 reader 用相同查询复核有序来源行和资源闭包，相关事实变动才重做准备。
不因同人物的无关昵称更新重新准备。已经关闭的外部资源保原操作和回执，闭包变化不会扩大那次关闭。
取消继续传播，提交或回滚确认未知不授予重放资格。

已获得授权的群内 Work 在写出前核原 Work 是否仍存在。公共来源版本变化时复核实际选取的原文和摘要，
摘要覆盖的事件被删除或脱敏后不能只凭摘要旧文本恢复。分段投递按原事件和摘要覆盖范围撤销尚未派发的部分。
已失效的私有协议前缀只留恢复所需的调用标识和状态，释放其独占对象。新请求按仍获授权的事实装配。
在登记领域副作用时复核原调用是否已失效，清除关联 Social 预备正文和 Work 派发预约内的参数。
保留发送事实、请求哈希与已派发部分所需的确认来源。晚到的真实 ACK 只结算原操作。
插件队列使用 canonical Person 或同 plugin/Space 的原创建者 grant 集合删除。
JSON 候选检查解码后的键和值，脱敏先解析再序列化，数字账号与转义文本保持有效 JSON；
损坏的旧 JSON 导致整个遗忘回滚，不能报告部分遗忘成功。

- 新数据库从无父 revision 的 `0048` canonical baseline 创建表，再依次执行后续迁移至当前 head。
- 历史桥接只接受已经完成 canonical v2 的旧 `0048` 数据库；更早或过渡态数据库失败关闭。
- 运行时没有 v1、dual-write、backfill 或 cutover 分支。
- 历史迁移的对象与限制以各版迁移文件为准。原事件的因果引用、社交操作回执和任务恢复事实必须保留。
- 代码回退必须核验数据库兼容性，保留新写入的消息、文件、预算和回执。恢复旧数据库是
  独立的数据恢复操作，必须停止写入并评估恢复点之后的数据损失，不能作为默认回退步骤。
- `/healthz` 保持公开瘦载荷；管理健康和连接详情只能通过授权后的控制面查询。
- secret 永不回读；日志与错误不输出 token、Cookie、完整外部 ID、消息正文或本地敏感路径。
  NoneBot 为每个平台事件打的一行描述（发送者、群号与全文）在 `configure_logging` 里丢弃，
  任何 `LOG_LEVEL` 都不输出；`nonebot.init` 的 DEBUG「Loaded Config」行（含 OneBot access token
  与 NoneBot 从工作目录 `.env` 读到的全部键）同样丢弃，`configure_logging` 先于 `nonebot.init`
  装好过滤；Compose 给 bot、manager 与 SnowLuma 的 json-file 容器日志设
  10 MB × 5 份轮转。

部署与数据升级分别见 [SnowLuma Provider 部署](../deployment/snowluma.md) 和
[版本与升级](README.md#版本与升级)。

## 后台领取的事务边界

普通记忆批次先在只读会话中准备事件、身份投影与候选，再用短写事务按
任务 id/status/updated_at 条件领取。竞争失败的候选不进入执行；live Memory 在提交时
重新核验事件仍位于当前 generation 水位之后。历史扫描不发生在写事务内。
