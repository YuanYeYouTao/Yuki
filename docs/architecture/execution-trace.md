# 执行过程查看合同

执行记录用于限期诊断。聊天事件、Work、恢复 journal 与领域回执各管自己的事实，见[架构原语](development-contract.md#架构原语)。诊断缺样或过期不影响任务、授权、预算与已发生的效果，不能据此重放工具、重发消息或事后补写记录。

## 记录与身份

- 主 Agent 普通聊天、自主轮、自动化、插件与子工作复用原 Runner。
- Jev 真实观察与 Host proposal 接纳复用同一有期限的诊断库：保存经过原适配器
  准备的实际 Snapshot、返回的全部概率/无效维度/usage、观察耗时及原接纳结果。
  只记录真正发生的观察或接纳尝试，不按采样 tick 制造空记录；不创建第二个 observer。
  来源沿原 `event:<chat_events.id>` 或 memory ref；无来源提议不伪造聊天事件。
  不记录鉴权头、原 Provider 错误正文或凭据；旧快照不回填为完整判定历史。
- [物理 HTTP 请求](../../src/yuki/llm/json_http.py)的 `provider_start` 记录协议、模型、请求字节数、工具数量及 `tools_sha256`，关联 `turn_start.manifest_revision`。它只能证明请求已准备。首次尝试成功时 `provider_response` 只记状态码、字节数和用量。正常成功轨迹无法还原完整提示、思考或回答。
- 传输异常、上游拒绝、解析失败和重试会另记 `provider_request`（省略 `tools` 数组）。有 HTTP 响应时记录返回的 JSON，可读思考随该正文保存。非 JSON 响应只保留 `non_json_response` 标记与字节数。重试即使成功也按此处理。正文均受脱敏、大小和诊断队列约束。
- 逻辑请求的 `model_phases` 记录路由、状态、用量、工具调用 ID 与名称、阶段耗时，不复制请求或响应正文。turn 起点不复制初始上下文。
- `turn_end.result.has_final_text` 只记录回合结算后是否有非空内部正文，不保存正文内容。这个标记不代表发言意图。实际发送数见 `messages_sent`，投递以真实回执为准。旧记录缺少该字段时，正文情况未知。
- 工具参数和结果只在单项调用记录，不再复制工具批次的整份参数与结果；空的 Provider 成功结束事件不保存。Jev Snapshot 保存一次，观察结果不再携带同一 Snapshot。
- 主 Agent 配对工具结果时，`agent_tool_complete` 记录工具名、`ok`、错误码、`executed` 与 `reused`。Work 控制、未进入工具执行段的拒绝和恢复时直接回读原调用，另以 `tool_disposition` 关联 `call_id`，只记以上字段，不复制参数、结果或错误详情。`call_id` 只在原所属模型请求内定位调用，跨请求可重复。已有普通工具执行段沿用 `tool_start`、`tool_end`。
- `executed` 表示本次实际执行，与新写入的 `model_observations.results[].executed` 同义。只读、免计费和拒绝都不能推导出复用。例如 `get_tasks` 在读前被拒绝时 `executed=false`、`reused=false`，记录 `work_query_not_authorized`。查询执行后未找到可见目标时 `executed=true`、`ok=false`。
- 沿原操作键对账补配时 `executed=false`、`reused=true`。原操作可能没有成功回执，例如首次接纳 Work 前的调用缺少可核验回执时会得到 `execution_outcome_unknown`。旧日志的 `reused` 无法区分这些情况，历史记录不回填。
- 旧工具统计 `tool_invocations`、回合统计 `runtime_turn_observations` 没有现行读者，整链与两张表退役。真实 MemoryToolReceipt、原效果/发送回执、模型用量和关联 ID 保留。
- 加密思考、签名与不透明续跑块
  只留类型/摘要提示，原恢复 journal 保持原样。
- 按内部 turn、Work、activation、execution、chain 与 call ID 关联；源消息使用
  chat_events.id，不用平台 message_id 猜测归属。没有聊天事件的后台工作不伪造事件。
- `model_invocations.runtime_turn_id` 取写入时所在 trace 的 turn ID，与该轮
  `execution_trace_entries.turn_id` 一致；Work 唤醒等没有入站关联、但在 trace 内的轮次同样
  落到实际轮次。不在任何 trace 内的调用才沿已绑定的关联，没有则为空。
  核对逻辑调用时，按同一 `turn_id` 和 `task` 对照 `execution_trace_entries` 的
  `kind='model_phases'` 与 `model_invocations`，物理请求看 `physical_request_count`。
  共享模型执行器取消调用时只在 `model_phases` 标 `outcome=cancelled`，没有
  `model_invocations` 行。独立模型搜索沿用 Bridge 的计量，调用中取消仍记失败行。
- 接收与已发送正文继续查询 chat_events；投递状态继续查询原 Social 持久回执。
  Agent 结束不等于消息送达，工具返回文本不等于外部效果已确认。
- Social 成功投递及事件入账提交之后，可添加 `social_delivery` 诊断；
  `delivered_event_id` 由原成功回执与出站账本校验，保留原 source_event_id。
  本地账本路由在原子写入事件和回执后记录同样的关联，没有远端传输计时。查询或重放不补录。
  远端的 `transport_seconds` 记录该段原始 `operations.send` 调用的单调计时，包含适配器处理和等待回执，
  已计入整轮 `social_transport_seconds`。段间等待和本地结算另计，缺失时不推算。
  OneBot 的 `call_api_seconds` 覆盖调用 `bot.call_api` 到返回的时间，图片另有
  `image_encode_seconds` 记录 `image_file` 的完整耗时，含读取、排队和编码。两者都包含在
  `transport_seconds` 内，不能据此区分网关内部处理和平台网络耗时。可在 `trace` 的送达步骤详情中查看。
  跨会话投递分别保留原轮次和目标事件。关联写入失败不降级成功，不补发，旧记录不回填。

## 内容、生命周期与失败

正文按[诊断编码](../../src/yuki/execution_trace/payload.py)处理后 gzip 保存。记录器复制 payload，
不修改原请求、工具合同、模型参数或续跑状态。
不采集 HTTP 鉴权头或整个网关对象。诊断正文可含敏感业务内容，不能假定任意文本中的密钥都会被自动消除。图片/视频的内联字节和临时传输地址
只留有来源的媒体描述，不增加永久媒体副本；临时媒体仍按原 24 小时合同过期。
显式保存到长期工作区的文件继续使用工作区合同。

默认保留 14 天，单条正文上限 16 MiB（脱敏后、gzip 前的 UTF-8 JSON）；部署配置可调整。期限在写入时写进 `expires_at`，调整只影响之后的新记录。
配置键 execution_trace.retention_days / execution_trace.max_payload_bytes 注册到现有配置目录，
按重启生效模式应用；环境变量使用 EXECUTION_TRACE_RETENTION_DAYS /
EXECUTION_TRACE_MAX_PAYLOAD_BYTES。超过上限保留明确 omitted 元数据，
不静默截断为完整记录。诊断写入失败不重跑已完成效果，不丢弃成功模型响应；
生产模型调用与过程记录复用一个有界、进程内诊断队列。调用端先冻结原
turn、Work、activation、execution、Conversation/事件、发生时间及原 privacy generation，
在原始资源准入检查之后才复制独立的 dict/list/dataclass 快照。语义观察显式交付已知模型的
字段图，预检和复制遍历同一字段，不先完整 model_dump，也不运行自定义 serializer/computed field；
普通 BaseModel 不因此成为通用诊断输入。不可变字符串和 HTTP 返回
bytes 可共享，消费者不持有原 response、session、WorkControl 或 live ContextVar。
空 Context 消费者先完成正文编码与 SQL 准备，原 ID 类型、存在、归属、隐私代次及
Social 回执/出站事件条件直接在 INSERT 中原子核验，删除逐条独立来源 preflight 查询。
不能补填当前 owner、Work 或 privacy generation。发生时的 Work/activation/generation
是历史元数据，不以消费时 lease 仍相同为条件。条件不符只丢该诊断，不恢复业务，
不重试未知诊断提交。

队列最多等待 256 条，共享 32 MiB 原始资源预留，含正在处理的记录。每条按结构、路径和
字符数保守估计独立快照、容器与媒体/不透明字段引用、JSON/string/UTF-8/gzip 临时峰值及输出。
唯一消费者依次编码和提交，全队共用一份 512 KiB 固定编码空间。生产者在复制前用包含这份
空间的完整单条估计核验容量。健康状态的 bytes 包含全部在途记录及一份共享空间，消费者
退出当前提交且队列排空后归零。深度超过 48 或节点超过 65536
直接丢诊断，这不是业务消息上限。队列已满、原始大字符串/媒体、不可压缩或原始巨大但
压缩很小的输入，在 deepcopy/JSON/hash 前拒绝；这类丢样的 payload_bytes/payload_sha256
未知，只通过固定缺口日志和 dropped 计数报告，不冒充完整记录。编码后的 16 MiB 上限
仍保留明确 omitted 元数据。调用端的有界快照 CPU 有成本，writer health 的 snapshot_call
计量它；不能称为零成本。模型返回及 Provider 名额释放不等待可丢来源读取、编码或写锁。

固定慢准备日志位于消费者：encode_call_inclusive 包含线程排队/事件循环恢复，
encode_execution 是成功编码在线程内的执行耗时，prepare 不包含最终 INSERT。
不能相减宣称精确线程队列等待。writer 的 phase_timings 记录
snapshot_call/encode_call_inclusive/encode_execution/diagnostic_write；已删除的
独立 source_validation 阶段不再计量。commit_call 表示完整消费者调用，不能解释为纯 commit。
这些观测不写 SQLite、不带正文、参数或凭据。未进入或未完成的编码不伪造完整执行耗时。
生产装配的模型计量和轨迹都交由同一个诊断写入器提交。单独发起的模型调用先读原隐私代次，
已有父级轨迹时沿用原代次。同步计量路径只在收到会话 ID 时读取并核验原关联。
模型用量统计和过程面板是最终可见的诊断视图，不能作为完整计费或真实效果账本。
轮次结束信息只报告当时已知的缺口；稍后提交失败由诊断日志与生命周期 health 中的
failures 报告，不能将早期的零缺口解释为全部记录已提交。
关闭时先停止生产者，按原两秒政策等待排空。超时日志与健康状态按同一口径计入共享空间。
取消若在提交期间到达，已确认提交且实际插入的记录按成功计数并触发原提交回调，
包括成功切换备用模型后的看门狗通知。隐私或来源条件使插入行数为零时，记原记录失败。
没有提交确认的取消按缺样处理，不重试或唤醒。已经启动的编码线程须 shield/join
到真实完成后才释放引用与资源预留，关闭总耗时可能超过两秒。
取消 await 不等于线程退出；消费者空闲后也不保留上一条 payload。重启不恢复队列。
取消和进程终止继续传播，不保证此时仍能记录/交还结果。业务账本、效果回执和 Work
检查点继续走原同步持久化合同，禁止放入此诊断队列。清理复用现有维护循环，
先由 reader 选择到期 ID，空批不请求 writer；每批最多 500 条，在 writer 中按原 ID 和
当前期限复核删除，批间释放写锁，排空本次到期窗口，不把每批上限变成每小时清理上限。
隐私删除在原删除事务中清空全部可丢弃诊断，并递增诊断删除代次；正在记录的旧轮次
通过原子代次校验，不能把旧提示词或返回重新写回；排队中的模型调用元数据也检查同一代次，
避免重新插入删除前的关联。新轮次正常记录。
代次仅控制诊断的保留，不参与业务权限、Work 状态或恢复。

## 管理查询

管理 API 与 `admin trace <turn|work|event> <id>` 提供原执行轨迹的只读查询。
[查询实现](../../src/yuki/admin/queries.py)分别按 `turn_id`、`work_id` 或 `source_event_id` 精确筛选，排除已过期记录。`event` 使用入站来源的内部 `chat_events.id`，不反查 `delivered_event_id`。核对已发消息时，从原 turn、Work 或来源事件查 `social_delivery` 行的 `delivered_event_id`，再核原出站账本与 Social 回执。
元数据使用 `control.execution.metadata.read`；显式请求正文另需
`control.execution.content.read`。元数据查询不加载 gzip 正文；显式读取正文时按原压缩格式核验大小与摘要。

`after` 是不含自身的原 trace 行 ID，默认 0。`limit` 默认 100，范围 1 至 250。按行 ID 升序返回 `items`，有下一页时 `next_cursor` 指向本页最后一行。不从平台消息号重建内部事件身份。
不公开私有 journal、媒体宿主路径、HTTP 凭据或 Provider 不透明恢复状态。
查询不触发模型、重跑或真实效果，诊断缺失不改变 Work 的持久执行事实。
当前路由、授权与错误语义见[管理 API](admin-api.md)。

缓存以实际 usage 及其覆盖率核验。请求体字节数或工具摘要相同不能证明前缀命中。

## 计时与覆盖范围

普通聊天首次主模型运行前可记录一条 `chat_preparation` 元数据：使用单调时钟统计
固定准备阶段及总耗时，细分阶段归属于其父阶段，不能重复相加。记录继承原内部轮次、
来源事件和隐私代次，不带正文或权限信息，复用现有有界诊断队列；不为每个阶段创建
写事务或新的业务状态。诊断失败不改变准备结果，取消继续传播。该记录只描述处理
开始后的准备，不能冒充入站前等待、Provider 网络时间或 SQLite 独立锁等待。
初次上下文校验的计时不包含 Runner 首次 dispatch 内真正的 projection 发布；
后者位于 turn_start 之后，仍按实际模型/请求与SQL诊断核对。

`/healthz` 的 `sqlite_diagnostics` 保留 SQL 固定分桶，并由 Database owner 直接记录
`writer_admission_wait`、`writer_connection_acquisition`、`writer_transaction`、
`commit`、`rollback` 和 `writer_cleanup`。队列等待发生在 checkout 和 BEGIN IMMEDIATE
之前；connection acquisition 包含 checkout/pre_ping，transaction 包含当前事务的真实执行，
cleanup 包含回滚和关闭。这些阶段不能冒称纯 SQLite 锁等待，也不能相减推算驱动或 pool
内部耗时。诊断写入器自身的 `queue_wait`、`commit_call` 仍只描述诊断队列。旧的 holder、
首次 deferred 写入和持有下界推算已删除。计量只在内存中聚合，不带正文、参数或凭据。

`model_phases` 使用 phase_version=1：logical_call 从共享 execute 入口到结果/异常
准备完成，success/error/cancel 使用同一单调边界；preparation、slot_wait、slot_hold、
response_preparation 是互斥区间。slot_hold 在实际 Provider 名额取得/释放处切换，保留整次
complete 与重试生命周期。nested_seconds 中的 attempt_dispatch_preparation、payload_preparation、
trace_snapshot、transport、响应准备和 retry budget/backoff 是嵌套明细，不与主阶段相加；
HTTP transport 含 httpx 自身连接池/调度，不等于精确网络服务时间。physical_attempt_count
只计实际 HTTP post。配置/容量拒绝可为零，native 工具不确定运输按原单次请求合同处理。
旧记录没有 phase_version/分段时标 unknown，不反推历史分段。

订阅路线的 `nested_seconds.authorization` 累计读取当前凭据、等待和续期所花的时间。
其中 `authorization_refresh` 只累计本次调用自己执行的续期，不能重复相加。
后台提前续期不归属某轮模型调用。前台恰好等它完成时，等待仍计入 `authorization`。
`http_seconds` 按模型 POST 的物理派发顺序记录。每次尝试以内层 HTTP 客户端调用为共同起点，
各时刻单位为秒，均在 `transport` 内。只在同一次尝试内用后一个时刻减前一个，不能相加。

| 字段 | 已观察到的阶段 |
| --- | --- |
| `tcp_start` | 本尝试开始建立 TCP 连接，使用代理时可能是连接代理 |
| `tcp_connected` | TCP 已连接，隧道协商、TLS 或模型请求仍可能失败 |
| `write_start` | 开始写模型请求头。此前可能包含等连接池、建连、代理隧道与 TLS |
| `read_start` | 客户端开始等待响应头。此前可能发生写错误，不证明请求写完或已受理 |
| `headers` | HTTP 客户端已收到响应头 |
| `first_body` | 收到首块非空原始字节。可能只是流式事件注释，不能当作首个生成词或完整调用 |
| `first_output` | 未压缩的订阅事件流中，首个非空增量、完成输出项或携带输出的终帧所在数据块到达。可包含推理或工具参数，仍需核验终帧 |
| `max_body_gap` | 两个相邻非空原始数据块到达的最长间隔。它是时长，只有一块时缺失，不能再与传输时长相加 |
| `body_complete` | HTTP 客户端读完整个响应并返回。空体、拒绝和不完整的协议事件也能完成传输 |

仅使用 HTTP 客户端和传输层已提供的事件。复用连接一般只有 POST 的阶段，没有 TCP 建连事件。
缺失打点本身不能证明复用，比较时要区分旧版记录、外部 trace 与派发前失败。
代理 CONNECT、文件上传、清理和续期不算模型派发。
调用方已占用传输 trace 时保留其原回调。取消、断连、空正文或没有相应钩子时只记实际观察到的字段，
空对象表示没有观察到上述阶段。任何时刻都不授予重试、计费判定或提前执行工具的资格。
独立模型搜索由原搜索工具关联，按 `task=web_search` 单列。它不占用 Main 的模型名额，
以 `provider` 记录该次独立调用，缓存命中不虚构模型调用。它的时间已包含在工具跨度内，
不能再计入 Main 的后续请求。私聊时间线的模型和送达步骤详情按已有权限返回这些计时。
送达仍是单个确认时刻，累计耗时不变。

用途配了[备用链](model-providers.md#显式备用链)时，`model_phases` 另含 `route_hops`：按顺序列出
本次 execute 经过的每一跳 `profile_id`、`outcome`（`success`/`failed_not_accepted`/`failed`/
`skipped_capability`/`skipped_capacity`/`skipped_usage_limit`），失败跳另有 `category`（如 `ConnectError`、`HTTP503`）、
`error_category`（按异常类区分额度耗尽与限流）、上游明确提供的 `retry_after_seconds`
与该跳物理次数。路由字段 `profile_id` 等取最后选中的配置，它可能尚未派发，甚至尚未写入一跳。
时间线把整条链的错误与各跳结果分开，按顺序展示失败、跳过原因和明确的零派发记录。
HTTP 状态与错误类别各取原记录。旧记录只有 HTTP 429 时无法区分额度耗尽与限流。不保存请求正文。

conversation_lock 记录 coordinator 与 conversation 的 request→acquire 单调等待；固定
runtime_lock_timing 日志还报告等待中取消/拒绝。chat_processing 原起点仍在取得锁之后，
不能将入口到处理的全部时差归为会话锁。phase_metrics 按同 turn 记录 F/E、实际
item/byte 和 protocol lock wait/held，来源计数可缺失，不伪造零。
这些累计计数不参与授权、预算、回放或 cache。跨进程 age 继续使用原 UTC/epoch 时间。

入站准备的数值计时暂存在原 RuntimeTurnCorrelation，Main 进入既有 trace 后并入
phase_metrics；普通 observe-only 输入仍不因此创建 trace。inbound_admission、
participation_binding/feedback、wait_matching、attachment_preparation 分别描述原应用阶段，
不覆盖 adapter 在 matcher 前的引用查询。Social 的 preparation、claim、transport、settlement
分开记录，transport 等到平台 ACK，settlement 是 ACK 后原回执提交；客户端显示时刻未知。
tool_admission 计原 T2 接纳，tool_result_persistence 计正常结果原件保存；外层 tool span
仍包含完整调用，不能重复相加，也不能把缺样的异常路径补成零。计时不改变 writer、预算、
来源核验或回执顺序，不含正文和参数。

多轮衔接也复用同一条 `phase_metrics`。计时名称以 `_seconds` 结尾，均为本轮累计值。
`turn_observation` 是观察新增会话输入，`turn_inputs` 是取用工作输入的处理，`tool_budget_read` 是
派发前的余额读取。每次成功保存的检查点按 `journal_response`、`journal_paired` 或 `journal_dispatched`
累计耗时。同一保存另按阶段统计装配清单并核验协议文件的 `journal_preparation`、准备旧引用与媒体的
`journal_preflight`、发布写入的 `journal_publication`。阶段走完才计入，中断或重试可能只记录了前几段。
总计和嵌套分项不能相加。协议锁等待、SQLite 取得连接和事务时间可能已经包含在这些区间内。
`provider_start` 早于 HTTP 派发准备，工具内嵌的模型请求按父操作关联，不能当作主模型下一轮。

## 离线验收

真实 Runner + 隔离 SQLite + 假 Provider/网关验证完整轮次，四种 HTTP 协议验证实际请求。
覆盖工具拒绝/复用/并行、重试、截断、取消、重启、journal 删除后仍可查、媒体过期语义、
权限拒绝、跨会话 cursor、隐私删除与清理。不得用付费模型或真实 QQ 消息完成这些检查。
