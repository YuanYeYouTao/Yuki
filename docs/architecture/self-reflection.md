# Self Reflection 执行与积压治理

Self Reflection 使用 canonical owner、内部事件范围与持久 run ID；不使用平台消息 ID
登记工作。schema 0061 增加 cycle、实际请求账本、源批次重试和恢复检查点。
schema 0067 扩展可信 SELF 工具来源；完整迁移按当前 Alembic 链执行。
真实平台社交效果单独验收，不由请求成功或队列排空推定。
实际线上版本以当前容器镜像与数据库迁移记录为准。

人物和空间分别使用原内部 Person/Space，输入携原 Conversation、事件或执行身份；
App/TG 来源不依赖 QQ Binding。账号换绑、同人合并、改名和新入口不会重写既有 batch 的归属。
原人物流的扫描水位、run、Checkpoint、输入输出、请求预算和 mutation 回执继续使用原 raw Person/Space；
不因同人合并拼接批次或重编已付输出。其它按需 Memory 查询的可见范围和本人权限按 Person 归并集合读取，
source 与 visibility 分别核验；原事件、工具回执及执行身份始终保持原件。

新事件按原 Person/Space 查找已有扫描状态。历史 `conversation_key_hash` 继续连接原 run 与
未完成窗口，不能用今天重算的 hash 判断状态是否存在，也不为修复扫描而重写历史 hash 或回执。

自省只根据本批新事件、实际工具回执、共享核心人格及必要衔接上下文写新的经历，不写事实、偏好或习惯。
不加载已有 SELF facts、旧 Episode 或 pending candidate，也不承担旧事实维护。
长期的习惯、偏好和事实由 Dream 每晚[从这些经历沉淀](memory-v2.md#从经历沉淀)，去重、合并、重组和冲突整理也由 Dream 处理。Main 可按 fact ID 纠正或失效。恢复等操作查[变更合同](memory-change.md#创建与指定事实变更)及对应管理入口。

## 运行设置

超级管理员用 `/ai admin config search self_reflection` 查询全局设置，也可以让 Yuki 通过 `yuki` 工具修改。写入提交后，开关、时段、时区和轮询间隔唤醒调度器，停用时等待通知。首次启用就建立事件水位，不等下一次整点。调整前台空闲等待会唤醒等待中的后台调用。

积压与批量设置在下一次领批时读取。每日调用按自省时区归日，切换时区不改写已经登记的请求。输出预算与超时只影响新的调用。工具回执长度和保留期在新回执写入时读取，旧回执和已付请求的检查点保持原样。

## 结构化生成

`memory_self_reflection` 使用独立模型任务；结构化输出格式由当前绑定的 Profile 决定，
不再强制 JSON Schema，也不在任务中开启文本 JSON 降级。Chat、Responses、Claude、Gemini
复用通用 Provider 格式转换和原有请求预算；见[模型供应商合同](model-providers.md)。

返回值通过 Pydantic、引用、范围、所有权与 mutation 校验。源证据必须来自输入中提供的
真实事件或工具回执；同一条经历选择的多个来源都会保存，不只使用第一条。
引用按该输入的实际事件渲染或证据正文核验，包含已持久化的语音转写；人物名片和 ID 展示不会改写原凭据。
Provider 明确报告输出截断时返回
`output_budget_exhausted`，不凭 token 数达到配置值推断失败，不自动加预算。
类别名称、importance、confidence 与解释文案
不再构成后台价值准入门槛，不要求 subject_basis、retention 或 source_style 分类。

[自省写入](../../src/yuki/memory/self_reflection/service.py)的 Episode 使用当前场景范围，不产生 global 内容。

新输出只有按 `passages` 组织的 `episodes`，后端直接复用 CREATE。指令要求经历里写清是谁说了什么：
长期要求、计划、近况、设备与关系都写进正文，并引用原消息，Dream 靠这些引用沉淀。
`0182` 之前保存的检查点可能带 `proposals`：恢复时不再写入，其经历照常收尾，已提交的部分按原回执处理，不重新请求模型。
[经历目录](memory-v2.md#经历目录)的标题可省略，空白按无标题处理。每条经历按自己引用的首条消息取时间。仅引用工具时用首条所引回执的时间，旧回执缺时间沿原触发事件或主动批次时间处理。
同一段活动只写一条 episode：一局游戏、一次讨论、一次排查、一次闲聊各算一条，中间的回合、插话和阶段不拆开；
本批里互不相干的几段活动才分成几条，只是 `context_events` 里已开始活动的继续且没有新结果或转折时不另写。
不设每批条数上限，也不给自省喂已有经历；跨批次的同一段活动留给 Dream 合并
（[P2.1 任务书](../history/2026-11/Yuki-记忆分层P2.1经历目录精简任务书-2026-11-23.md) §8）。
`yuki memory stats` 的 `self_reflection_by_week` 按周给出已完成聊天批次的每 100 条已处理消息经历数、
一批写 3 条以上与一条未写的批次数，只记录、不设门槛；指令改动的漏记核查用
`scripts/replay_self_reflection_one_episode.py` 在部署环境内离线重放（不写库）。
模型不再选择 operation、旧 fact 引用或候选裁决；没有内容时列表可为空，正常推进本批水位。
`context_events` 仅帮助理解，不进入来源映射；每条新记录仍须引用本批实际展示的事件或工具回执。

## 调度与恢复

只在配置时段或人工 cycle 开始工作；失败批次不再由每五分钟轮询另造 retry cycle。
前台会话活跃时等待持续静默，默认 300 秒；已有 quiet 配置沿主模型运行时生效。
Dream 等后台记忆调用不算前台：不抢占在途自省，也不重新开始静默计时；
它们占用非前台名额，在途期间自省不开始新请求。
等待不持 reader/writer，worker 关闭会取消等待。Provider 被前台抢占后结束本 cycle，
原 run、请求账本、付费检查点与逐项结果保留，后续合法 cycle 继续原批次。
已保存输出的数据库收尾及每项提交前也让前台先行，不把模型静默等待塞进数据库事务。

调度小时沿配置，默认 04/12/20；不要求恰好三个小时。默认每轮 32 批，每批配置
200 事件/16000 字符的输入预算。撤去每 owner 次数封口、低/高水位排空和自然间隔重复
调度。批次按实际渲染的输入计数，单个超过批次字符预算的事件完整进入模型；
不能生成前丢弃尾部事件后再把整批标为完成。

每日请求限额沿 `MEMORY_SELF_REFLECTION_MAX_DAILY_CALLS`（默认 96），在 Provider
准备 payload 并通过调度检查后、真正发送 HTTP 前原子登记。
格式修复和传输重试也计入，成功或失败都收尾实际请求记录。
切换自省时区后，额度和状态按当前时区从本地零点到下次零点之间的实际请求时间计算。
请求保留原始日期和时间，跨夏令时的自然日也按两个零点划分。schema 准备或调度前失败不
扣调用次数。进程重启保留原请求账本，不能重置原 run 的额度。旧版本未登记的 HTTP
重试无法追溯，不以 model invocation 次数冒充物理请求次数。

持久 cycle 防止重复时间槽，同一 cycle 内失败批次不再次领取；失败沿原 run ID、内部
事件范围、已保存输出和 mutation 回执恢复。不再以第三次失败永久隔离，也不添加水位
排空周期。只有新批次按本次事件数和字符预算选取前缀。重试读取原范围，实际模型容量仍由本次请求核对。真实源范围或正文改变仍拒绝重放。连续检查点不会跨过失败空洞，后续成功范围独立
保存。完成提交后释放输入输出快照，失败快照继续保留。逐项 mutation 回执防止重复
写入；只有原完整执行检查点允许恢复 completed。旧版无检查点的已提交批次沿原回执
恢复，不能声称恢复了从未保存的模型输出。

mutation 的正常拒绝、重复与 no_change 是已处理终态；实际数据库、事务、检查点或
未预期代码错误保留失败记录。恢复不重复调用已完成模型，也不重复执行已提交操作。
保存的 ReflectionCheckpoint 先按原引用与来源核验，再完成尚未提交的 mutation；
每日额度只限制新的实际 HTTP 请求，额度耗尽不封住原检查点的纯数据库收尾。
原输出未持久化时不能由请求计数还原。

新 ReflectionCheckpoint 只保存输出、真实 event/tool 映射及完成计数，不重复保存输入 payload、
衔接 context、旧事实或候选列表。历史原件不迁成新输出：原纯 CREATE 与不产生变更的 noop/defer 可沿原位置读取，
已提交项仍先查 `(run_id, result_kind, index)` 回执；未提交的旧候选接受或事实维护不会被解释为 CREATE。
原隔离状态、付费输出、结果索引、来源和累计预算保留，不自动解隔离、重调模型或清空检查点。
保留历史候选表、原证据、状态和 `candidates_staged` 历史结果，不恢复新的生产/裁决入口。
显式人物遗忘仍按实际被擦除来源清退其候选正文；任一候选来源命中即清退该候选及关联证据，
不按今日平台账号或同群范围猜测其他候选归属。
同一遗忘准备快照按原事件、工具、fact/candidate 内部 ID 与原证据选出有关检查点，
只清其敏感 JSON；保原 run、请求计数、状态、预算和已提交结果。旧 payload 的 context 仅沿
程序首 envelope 中的内部事件号查明来源，不从正文、昵称或平台数字推断身份；新格式不保存该副本。
来源擦除或原检查点改变后，迟到的模型输出、提交收尾不能重新写回旧正文。

到期的真实来源不要求先有自身回复或工具回执；模型可以返回空结果，原始事件账本不变。

## SELF 自主执行证据

schema 0067 允许工具回执由内部 `trigger_event_id` 或可信 `initiative_run_id` 单独归属，
0111 取消仅限这两种来源的 CHECK。SELF 的日程自动化使用原 occurrence、版本和 execution，不制造聊天事件或 initiative。[定时唤醒](semantic-participation.md#定时唤醒与无群场景541)则创建 timer initiative，与其他主动轮一样按原 run 的回执水位处理。
自主执行从实际发起来源的 canonical Conversation、Space、Presence 解析来源，
`target_person_id` 不授予任何私人 Memory 权限。执行回执按 run、execution、Provider、
tool 和真实 tool call ID 去重；没有聊天发言也保留实际成功或失败结果，不制造聊天事件。

每个已结束 initiative 有独立 receipt 水位；新窗口按真实已存 excerpt 长度分批选择，首条大回执完整输入，剩余回执留待后续窗口。既定窗口重试读取原范围，不因新字符预算或读取分页重新裁剪。
迟到回执进入该 run 的后续窗口，不受其他 run 进度影响。窗口复用原 SelfReflectionRun、
cycle、每日请求预算、检查点和原 run 恢复机制；管理输出以 receipt 范围显示，不将它们
统计成聊天事件。已领取未完成窗口保护其源回执，完成后仍被 Memory evidence 引用的
回执不会过期删除。未讲话的失败也可以参与判断，但仅能支持真实失败或尝试的经历。
完整持久 evidence 不按输入样本数缩减，当前运行链不再启动 Evidence compaction 删源任务。

回执清理每次先只读发现最多 500 个过期且未引用的候选，空页不取得写锁。
短 DELETE 再核验过期时间、全部 Memory evidence 引用及未完成 initiative reflection 窗口，
选择后新增引用、窗口或延长保留期都会阻止该条删除。回执引用查询使用 0083 的
tool_receipt_id 非空索引；原 receipt、run 和证据仍是唯一事实来源。

主 SELF 入口使用 actorless TurnMemorySession，按真实来源准备当前场景（群，或定时唤醒所在的私聊）与可见 SELF 范围，
需要长期事实时通过 `search_memory` 读取；主SELF的 `save_memory`／`edit_memory` 沿实际原发起来源和
原execution的工具回执写SELF事实，引用按真实摘录查证，不借真人event。
不借最近发言者或目标人的身份准备上下文。纯工具自省经同一 MutationService 验证、
冲突处理和原子回执写入；只能影响有相应证据的 SELF global/当前群范围，私聊场景里是 global/对方 private 范围，
不能写人物或群事实。私聊场景的工具回执与自省批次归该私聊对方的 Person（与其 Memory 分区一致），遗忘该人物时一并清退。
历史 run 证据可保留，不能因此恢复已失效 generation 的执行权限。
显式人物遗忘按整个人物族清退实际私人资料和被擦除来源；主动 run 仅以人物作为 target 时清空目标引用，
不删除其他作者正文、独立群 SELF 经历、原工具证据或原反馈，也不把目标身份当作继续写私人资料的许可。

主生成仍复用同一 MainAgentTurnService、Runner 和固定完整工具声明。资料与 SELF run
位于动态输入中，恢复读取原 journal；不把恢复时新检索到的记忆登记成旧投影已经曝光。
子 Agent 保留原 SELF principal 与 execution ID，回执由原 run 归属，不冒充新的真人事件。
聊天事件水位、自主回执水位和参与控制器反馈序列各有用途，不能相互替代。

可选 `<yuki-state>` 是主 SELF 的内部状态自报，在可见正文发送前剥离；不会生成
聊天记录或充当其他人意图的证据。自省仍依实际事件、工具尝试和回执做判断，不能把
自报或模型说“做过了”当作操作成功证明。

## 管理与健康

超级管理员 `/ai admin memory self-reflection run` 以当前内部事件登记后台 manual cycle，
立即返回 ID、积压和边界；重复事件复用原 cycle。`status [周期编号] [页码]` 只读查询，缺省取最近一次人工周期。
周期报告和预算按结算时保留。查询用当前页失败项及延后项的原 run ID 批量读最近领取、周期和结果，缺记录保留未知。
聊天显示事件范围，自主工具显示回执范围。最早可重试时间只说明等待的时间条件，配置时段、选流和预算各自生效。
查询不修改原报告、不再次发送、不触发请求。
开始和结束报告只有数量、时间、失败类别、事件范围与预算，不包含源正文、reasoning。
最终报告复用 Social 的 prepared/succeeded/uncertain 回执。同一 cycle 的固定调用键不重发；
传输结果未知时标记 unknown，不能声称端到端 exactly-once，也不能猜测失败后重新发送。

公开 `/healthz` 的自省状态只读取当前配置和 worker 的实际运行状态，不查询历史积压。
超级管理员的详细健康区分 actionable、waiting_retry、isolated、recent_not_due、processing。
后者计数可以在同一 owner 不同范围出现；不能把各组会话数相加当作去重会话数。
失败和延后详情合并按 5 项分页，失败项在前。前台抢占和当日额度耗尽只计延后。旧报告只有延后计数时保留计数，不从后续运行反推原批次。其他原始内容不进入报告。`retry <batch_id>` 可由超级管理员
重新接纳隔离批次，保留原 ID、尝试次数和总额度。健康快照按最近 24 小时内周期提供
实际流入/排出速率，观察不足 60 秒时为未知；历史失败不否决当前健康。
配置见 `.env.example`。

## 部署与历史运行证据

升级沿当前迁移链与 Bot 发布流程，保留预算、mutation 和发送回执；回滚不能用旧数据库
覆盖新记忆。本地来源和回执验证不能代替自然社交效果或人工语义准确率。
旧镜像的检查点 reader 必填旧 payload/fact_map/candidate_map，不能直接读取新格式的未完成输出；
代码回退前需核对这段原已付尾部并保留可读当前原件的恢复能力，不能靠重调模型或覆盖数据库回退。

[领取与游标推进](../../src/yuki/memory/self_reflection/repository.py)仅让仍有 live 消息来源的旧 run 占用范围。
完整旧 generation 范围不再阻塞当前消息，原 run、检查点与回执保留。
仍有 live 来源的失败或隔离范围继续约束游标；跨 generation 的源范围变化仍拒绝重放。
2026-10-09 的临时排空、隔离与部署状态见[当日任务记录](../history/2026-10/Yuki-Memory-Provider分工与后台收尾审查任务书-2026-10-09.md)。
