# 持久工作者与共享预算

[start_subtask](../../src/yuki/runtime/subagent_tools.py) 返回 Work ID。先区分执行者和关系，再看该 Work 的状态。

| 请求 | 归属 | 谁推进 |
| --- | --- | --- |
| 省略 executor | 当前 Work 的子项，需要当前任务 | SubagentScheduler 使用独立租约运行 Main |
| `executor={agent,device?,model?,model_scope?}`，delegate 或 takeover | 当前 Work 的子项。接手须指定 session | 原生 Agent 执行，Host 按原运行和回执结算 |
| `relationship=observe`，指定 executor 和 session | 独立的根记录，不要求当前任务 | 只观察已有原生会话，不运行工作者 Main，不取得控制权 |

同一目标可有多个子项。`get_tasks(parent=…)` 列活跃直属子项，`status=all` 包括终态。每个获准子项带最近一次公开汇报及最新活动。查详情用 `get_tasks(id=…)`，默认三条发言，更早的按 `more_messages` 续读。独立翻发言用 `view="messages"` 和顶层 `next_cursor`，普通步骤仍用原游标。

[Yuki 工作者](../../src/yuki/runtime/worker_progress.py)只有已交给直接父项的 `message_task` 消息和提问才是公开发言。按本地同源工作树核权，核原收件人、发送者与子项 ID，已消费的汇报仍可读。最新活动来自最近的该类发言或步骤，概览不展开步骤正文。父项指令、私有笔记和结果通知不作发言。结果仍按原合同读取。外部执行者按[委派进展查询](main-agent-runtime.md#外部-agent-委派)读取各自的事件。
父项依赖结果时用 `wait(for=[{"run": id}])`，组合条件见[等待合同](main-agent-runtime.md#等待条件与唤醒)。
委派和观察将执行者资料保存在 `runtime_subagents.executor_json`。原生控制和唤醒见[主 Agent](main-agent-runtime.md#外部-agent-委派)。

Yuki 工作者复用 Main 的固定声明、核心 system 和执行后端。不同入口沿原来源核权。
`goal`、`context`、`acceptance`、`files` 组成工作简报，不授予身份或权限。`cwd` 是外部会话资料。
pending 沿原 run_id 等待，不重做已提交调用。

用户要求继续聊天不表示取消后台工作。主 Yuki 发言使用 `send`；
模型侧没有单独的回答动作。Agent 提交结束决定后，原 writer 等待仍需执行的本地工作者与必须等到退出的 sandbox 运行。未归档的工作者处于 queued 或 running、所在子树没有显式暂停时，即使并发名额已满、仍在重试延迟中或旧租约过期，也保留执行责任。独立等待、已暂停的子树和仅观察的记录保留自身状态，不否决父目标完成。子项已交回而模型还没看过的结果会撤回完成决定，先请模型看一轮，见[结束决定与结算](main-agent-runtime.md#结束决定与结算)；工作者已结束、结果还没写进父项邮箱时，完成先等这份结果。工作者结束、进入独立等待、子树暂停或取消时，同一 writer 重新排队延后完成的祖先，不依赖该状态是否另有通知。fail/cancel 直接复用指定子树撤权，无需先逐一取消后代或等待远端全部确认。

只有 Database 确认未提交的 SQLite BUSY，才在同 activation 持有原响应时重备原纯数据库
发布，沿原租约与取消退出；已 durable response/paired 按原 ID 恢复，未持久且进程退出的响应
不承诺找回或自动重购。commit 未知、LOCKED 和其他存储错误如实退出。
子任务状态和调用次数不是修改结果；仅列目录、读文件、
计算摘要不能报告已删除、清理比例或释放空间。回复效果记录沿内部事件 ID 关联，身份查询在首次写入前完成。

子任务通知只读取当前状态实际消费的原 JSON 结果叶或原因叶，在 writer 外解析、编码父输入。
JSON 叶文本保布尔、数值、null 与缺失的区别，继续沿原 `str(result or '')` 生成摘要。
同一 Database writer 核对原租约、revision、状态、实际消费叶、原因和父子关系；未消费的协议
字段变化不要求重读整份 checkpoint。结果摘要、通知水位和父 Work 输入一起提交。归档仍先准备
真实资源闭包，在 writer 中检查新增后代、request 与 peer 来源；外部 close 不在写事务中等待。

## 暂停、继续与取消

`manage_task(action=pause)` 作用于当前目标，也可以用 `id` 指定有权管理的一项。显式暂停记为
`suspended`、`operator_paused`。Yuki 收回该子树的工作者租约，调度选取和取租时都看显式暂停的祖先。
其他目标照常运行。已有等待、输入、计量和操作回执保留，期间到达的结果和命中信号仍可入账。
父项恢复后，其余独立暂停的子项仍然暂停。预算、容量或其他原因造成的 `suspended` 保留各自原有语义。

外部委派和观察可以单独暂停。协议 5 的在途原生回合保留，Yuki 承诺暂停自己的自主推进。
原生运行可能继续、提问或完成，最终回执仍按原操作结算。在途委派暂停后，单独用 `resume`
恢复决策处理，返回当时未答的问题，原回合不会收到另一份相同提示。附明确的新要求时使用原会话的追加能力。
观察恢复仍是观察。明确取消执行或交还关系分别用 `cancel`、`release`。

## 外部委派的选型与用量

用户明确选型时，`start_subtask` 的 `executor` 可给 `model`。例如
`{"agent":"实例 ID","model":"opus"}` 只指定这一委派的主会话（`model_scope=main`）。
用户要求所有内部子代理也使用该模型时给 `model_scope=all`。两个范围分别要求实例声明
`model`、`model_all`。当前 Claude 支持前者，所有驱动均未承诺后者。旧连接器没有声明时
拒绝显式选型，省略选型仍按原路径执行。观察不接受选型。

请求随原委派的 `executor_json` 保存。启动、queue 和 resume 均带这份选择，steer 只追加到
原回合。连接器视实际 SDK 进程决定能否接受。对同一调用重放时读原回执，避免向今天的实例
重新派发。具体能力见[连接器](../operations/local-agent-connector.zh-CN.md)。

`get_tasks(id=委派)` 读进展，`view="timeline"` 展开委派来源 Person 获准查看的原始操作和事件。被授权人创建的记录归被授权人，机主的资源审批与 Work 读取权分开，见[共享实例](client-api.md#授权他人使用我的-agent)。

- `card.models` 的 `requested` 和 `scope` 来自委派，`accepted` 来自驱动回执。
  `main` 和 `children` 分别列出整条记录的主会话和内部子代理实报过的模型。缺失为
  `unknown`，即使驱动接受了别名也不据此填实际模型。
- `timeline.operations` 给出每笔输入的原操作和执行 ID、选型及接收情况。
  `timeline.events` 保留按事件归属的 `payload.assistant`，含原生实报的模型、请求 ID、
  用量及子项的 `parent_tool_use_id`。能关联原生任务时另有 `task_id`。
  `reported_usage`、`model_usage`、`total_cost_usd` 是驱动随操作报告的原始汇总，
  `native_task.usage` 是子项快照。两者覆盖范围可能重叠，分别读原值。
- `card.request_usage.known` 只计有请求 ID 的 assistant 事件，按原操作与原生请求 ID
  取各 token 字段在 journal 顺序中的最后一份数据，分别加总输入、输出、缓存写入与读取。
  相同内容的独立请求各计一次，拆块和重放只计一次，任务快照、原生汇总不再相加。
  未报告的字段省略，全部缺失为 `unknown`。`reported_requests` 计已识别的请求，
  `requests_without_usage` 计其中未报告这些用量的请求，`unidentified_frames` 计没有
  请求 ID 的帧数。驱动没报告的调用数量未知，不能据此推断整笔账单。

`get_tasks(id=根任务, native_usage=true)` 在 `native_usage` 按上述口径给出本人可见的
原生委派小计。归属认每笔操作派发时保存的 `delegation_root_id`，后续委派换父不迁移历史
用量。迟到事件在下次读取时可见，不唤醒父项、不改变本轮结果或等待条件。
可复跑[协议回放](../../tests/integration/test_delegation_models_e2e.py)和
[Claude SDK 联调](../../tests/integration/test_claude_model_selection_e2e.py)，
产物在 `test-results/delegation-models/`。

## 外部委派的运行、控制和交还

`message_task(id, text)` 默认 queue。`mode=steer` 要求能明确追加到指定在途回合。
[Claude 驱动](../../packages/yuki-agent-connector/src/yuki_agent_connector/drivers/claude.py)的 queue 由 CLI 决定落到当前或新回合，不支持精确 steer。
[Codex](../../packages/yuki-agent-connector/src/yuki_agent_connector/drivers/codex.py) 按原 turn 发送。
[ACP](../../packages/yuki-agent-connector/src/yuki_agent_connector/drivers/acp.py) 需协商 steering 扩展，不能把 queue 当默认后备。
外部 `start_subtask` 返回原父项与当前实例声明的 `capabilities`。模型用 `get_tasks(id)` 查看 `parent`、`card.executor.capabilities` 和 `card.can_resume`，按声明、会话归属和真实状态区分排队、改向与接续。接续提示与派发共用原委派的模型和执行范围核验。没有实时声明时不推断能力，观察关系不获得控制权。连接变更、权限撤销或原轮结束后，执行处按当前事实处理，不自动换动作。登记操作不证明原生已接收、模型已观察或后台工作已结束。

共享委派的 `card.executor.shared` 为真，`agent` 沿用授权 ID，`label` 取授权名称。首次派发和委派卡均不向借用方列出机主专用的 `rate_limits`。按授权浏览会话仍返回 `agent` 和 `shared_name`，不提供机主实例 ID、设备 ID 或实例私有名称。本人实例和额度查询仍按本人原授权读取。

运行中补充的 `message_task` 返回这次操作的 `operation_id`，尚未收到回执时标 `submitted`。同一委派时间线的 `operations` 按原操作读取 `pending`、`admitted`、`executed`、`disposition` 和结构化的 `native_error`，缺失的事实保持缺失。定向操作的 `target_operation_id` 是指定目标。只有原生侧确认合入时才有 `merged_into_execution`，使用与原回合相同的内部执行引用。追加操作结束不代表原回合已完成，额度到点复查也不会自动接续或改派。

同一会话有实际持有者时，新建和恢复旧委派核对同一持有事实。新的观察不会取得控制权。
原生进程自行发起的后续回合沿原操作取得自己的运行和回执。已交还或被其他委派接管的旧进程
迟报事件时只保留事实。提问按原操作、原生连接及请求号区分，回复按实际 `permission_id` 选择。
只有当前持有者可处理其会话上尚无所属操作的等待，答复限于拒绝。观察者仍在原生终端处理。

迁移 0175 给每笔由子任务工具登记的原生操作保存发起 Work（若有）与原 Host 调用键。
执行记录保留登记时的父项和预算根，控制命令指明它作用的原操作。跨父接回以新的运行继续。
原调用查证读取它登记的所有回执，控制失败归发起者，先前操作的迟到失败不能打断新父项的等待。
发起者仍在等本人回答指定问题时，迟到的委派控制拒绝记入发起者的收件箱，保留未答的问题等待。
外部运行提出权限或问题时，父项明确等其他运行的组合等待继续保留，卡片仍在原邮箱。原委派在登记批次内或所等具体运行的请求可中断未命中的等待，答复沿原操作处理，不能据此判定运行完成。已命中的批次不会被同一委派下一轮的请求打断。
时间线 `operations` 按原操作给出可查的 `run_id`、`parent_work_id` 和未知结果的原因。接续产生新的操作，晚到事实仍指向原操作，不能覆盖后来一轮。合并或拆分接手时用 `get_tasks(parent=…, status="all")` 查回所有原子项，再按各自的 `result_ref` 和时间线核对原要求、实际结果与可见产物。后来一项成功不代表全部交付。
已有旧记录只按能证明的原调用查询，不按今日的父项补写历史。设备自主事件没有虚构的 Host 调用。

等待时给委派 ID，登记当时尚待完成的运行，或保留登记时已经结束的状态。给具体 run ID 时，
按原运行记录的归属验证。委派又开始新一轮时，已登记的等待仍按原批次处理。
有待父项决定的问题时，无论用委派还是该次运行登记等待，都先给出实际问题和回答入口。

交还在派发第一笔 `detach` 之前，按读取到的版本固定本次目标集合，包括空集合。
丢失工具返回可查每笔操作和未登记的目标，查证本身不发命令。原调用重入沿原集合核实，
后加入的运行不在其中。迟到的旧 `detach` 不取得会话控制，也不为后来持有者的请求触发自动拒绝。
原生交还不取消用户的原生任务，观察的 `release` 或 `cancel` 仅停止观察。

查询 `get_tasks(parent=…)` 时，已发布且当前仍获准读取的直属子结果随列表返回 `result_ref`，其中给出该结果实际发布时的修订和按 ID 读取的参数；子项又开始新一轮且未出新结果时不列，这一轮被父项交还（release）后也不列。这个修订只标识结果，不是管理操作的版本。列表不搬运全文。Yuki 工作者读本地获准的工作树，外部会话的时间线与问题按原委派来源与权限核验。目录可见性本身不开放原生详情。

委派失败时，[原生卡片](../../src/yuki/external_agents/cards.py)的 `native_error` 保留本次回执报告的错误标识，包括连接器的 `code`、Codex 的 `codexErrorInfo` 类型或 Claude 的 `subtype`。带参数的类型只取标签。没有结构化标识时省略，超出卡片展示预算时在 `truncated` 中标明。提示正文和诊断详情留在原生记录里，不从文案推算恢复时间。父项收到的结果和单项摘要复用同一张卡。按父项列举时，随当前获准结果提供同一份 `native_error`，不把时间线里最近一条错误当作当前结果。共享撤回后才到的结果仍按原操作结算，不转交错误标识。见[失败回执回放](../../tests/integration/test_delegation_failure_facts_e2e.py)。

以上边界由 [暂停与恢复回环](../../tests/integration/test_work_pause_e2e.py)
和[委派归属回环](../../tests/integration/test_delegation_ownership_e2e.py)覆盖。
两组均可用 `YUKI_DELEGATION_ARTIFACT_DIR` 指定证据目录，使用本地 SQLite、实际控制入口和协议 5 测试设备。

### 自身故障不收回委派

Yuki 重启或请求丢失使父 Work 失败时，没有人决定停掉已经交给别的电脑的活。委派记录保持原状态继续跑，不发停止指令；
故障前没读到的和之后才到的子任务结果都留在父 Work 的邮箱里，不会自行唤醒它。有人恢复它后，这些结果随下一次唤醒交付，
委派也能在原会话接着做。Yuki 自己的子任务仍随失败停下，不再为没人接收的结果请求模型。模型明确 `fail`、有人取消，
或放弃已失败的 Work，才停止整棵子树。见[子任务事实用例](../../tests/integration/test_subtask_facts_e2e.py)。

### 终止后的外部执行清理

取消先结束 Yuki 这边的记录，停止指令随后才到那台电脑，已经开始的步骤可能照常做完。原生那一轮还没结清时，
取消的工具结果和给父 Work 的通知都带 `stop`：`confirmed=false`、说明，以及最后看到仍在运行的步骤 `running`（标题和输入，
只有 ACP Agent 会在步骤结束前上报）；记录卡片写“已要求停止，那台电脑还没确认停下”，等原生终态到了才写“已结束”。
见[取消回执用例](../../tests/integration/test_cancel_receipt_e2e.py)。

Work 已终止或来源已换代，仍在等待的原生执行由维护扫描按原操作请求取消。设备离线时不登记，
写出前因连接或授权变化明确未发出的控制可以在新连接上再试。已经受理或写出后没有回执时，
保留原控制，等协议 5 重传回执或原执行报终态。断线重连、服务重启以及同名实例上线均不证明原执行可控。

扫描读取原操作最近一笔可能写出的自动清理（含升级前记录），写出前的拒绝不覆盖此前的未决回执。
登记和派发前均核原 run 仍在等待、未解除，执行和队列目标仍一致。取消明确未执行后，当目录新报持有该操作的
SDK owner、原操作补齐运行中的执行或队列 ID，或原操作在拒绝后重新报告正在运行、排队，才再请求取消。
控制来源记录当时目录持有的原操作，重复目录和内部子任务的进度不触发重试。没有可发控制的操作
在数据库和设备目录都没有新提交期间不再重查（`commit_hints.generation`，仅内存），空闲时一次扫描只有一条查询。只有真实终态结清
原 run，清理不再发送 prompt，也不重开已结束的父任务。

[清理回环](../../tests/integration/test_external_retire_e2e.py) 使用真实 SQLite、TLS WebSocket 和协议 5 测试设备。
各阶段的原操作、run、实际命令、控制与回执见 `test-results/external-retire/*.json`。

本人电脑上的命令随 Work 结束时发 `cancel` 或 `close`。设备明确回答 `run_not_found` 或
`process_owner_lost`，只结清本次清理。原进程的结果仍未知，保留原操作和清理回执，停止循环取件。
设备离线或查询遭拒不能证明进程已退出。迟到的真实终态沿原 ID 记账，不唤醒已结束的 Work。
旧版合成的取消仅按当时保存的原始拒绝证据复核，不能覆盖真实退出结果。由[取消归属回环](../../tests/integration/test_subagent_cancel_ownership.py)覆盖。

## 工具与授权

工作者使用 Main 的固定工具合同，完整 schema 和工具顺序保持一致。原生或外部联网能力
沿当前部署与 Profile 的实际声明，不在 worker 路径额外裁剪。工具执行按 child Work 保存
原 invocation、调用键、结果和来源，与 Main 共用原执行后端。

`view_file` 读取获准工作文件、聊天附件或不可变 artifact，图片及视频帧交原工作者模型，
不另调视觉 Provider。媒体读取最多 20 MiB，主请求仍计入根预算；更大视频可先通过
终端提取帧或生成较小文件。来源和版本规则见[聊天媒体](chat-media-workspace.md)。

工作者可沿真实来源与授权使用统一 Social 发送、撤回、写长期记忆、修改 short_state、管理
自动化和使用已批准插件。Person、SELF、automation 与插件来源分别核验自己的 actor、
目标、能力批准和权限。固定 Main 合同不再声明 raw OneBot 管理入口；独立批准的插件 QQ 扩展只在真实 QQ 传输边界执行。
主、子 Agent 在同一会话交错发言时，正文与回执仍归各自原执行，已确认发送不重复交付。
子任务的最终正文和 `manage_task(action=finish, result=...)` 是回给父任务的内部结果，不会自动发到聊天平台。
父任务按原目标整合成果与交付；需要对外交付时仍显式调用 `send`，已由子任务确认送达的结果不重复发送。

后台执行沿原内部 Conversation、Person/Space、Presence、event/run 和 Work 租约核验。
断开连接、同 Presence 重连或活动发送路由变化不终止纯内部执行；真正发送时才解析、核验
当次平台连接。群入口保原 SpaceBinding 与 topic；平台群地址迁移不改变原业务来源。
迁移前私聊曾由两个 QQ Bot 共用 Conversation 的真实旧执行，只能用原内部事件、原
Presence 与旧持久 alias 证明其入口；新的私聊按 Binding + Presence 分开，不借旧 alias 合并。

子 Agent 用自己的 Work 作为嵌套子任务的父节点。`message_task` 指定 id 时联系
自己的子任务；省略时联系自己的父任务（`ask=true` 表示提问并等待回答，`reply_to` 填所回答问题的 message_id）。实际提问保存后，只有父任务仍非终态时才接纳等待并返回 `status: "waiting_parent"`；父已经终态时仍保存问题，不暂停子任务或复活父任务。同一原批次中剩余获准的通信、派生、保存和交付继续收拢。子孙通信和管理核验
真实方向与树关系。只读 Work 目录使用 Main 的同一范围，目录信息不授予修改或取消权限。
工作者默认跟随 Main 模型；Provider/合同变化沿原合法边界恢复，不暗换协议。

工作者也可用 `wait(for=[…])` 等待时间、当前会话、获准插件事件或自己的 run；信号仍投递到原 child Work，由现有调度器恢复，不另建任务。

## 生命周期

`YukiRuntime` 与所有会话共用主 Runner，拥有 `SubagentScheduler` 的启停。
调度器负责有界候选与容量；`SubagentExecution` 显式取得工作者需要的能力，
负责来源恢复、Memory session、Main 合同绑定与原结果回传。它不访问整个应用定位器。
child 使用自己的 lease，在取得执行权后复用 root 的激活监督、续租、恢复和释放骨架；
关闭 runtime 收拢执行时仍保留原 child/root ID、预算、回执与未知效果。

0057 引入工作者资料、独立租约、根预算和媒体表。0105 将原关系迁入共同 Work.parent_work_id，工作者表不再混用 root_id。预算根按祖先关系读取，普通派生目标与工作者共用原树查询和管理。
父子通信复用持久输入日志：消息 ID、关联问题、消费状态一起保存，重复通知不重复消费。
工作者向仍可接续的父任务提问，原批次收拢后进入 `waiting_parent`（存储状态为 `waiting_user`）；等待命令时进入 `waiting_external`，均释放执行名额。真实子问题属于父任务业务输入，可经原输入与 writer 接续尚未结算的结束决定或等待，既有 active wait 不遮住问题。
普通进度和完成通知仍按辅助输入保存，只有完成结算把未读的子项结果当作业务输入；唤醒规则只有一处（`wake_unwaited`，`deliver_notices` 与外部执行回调共用）：新存入的通知把没有 active wait 的 `waiting_external` 父任务入队，同一 source key 已存的重复通知不唤醒任何 Work，已有等待则沿原条件和 `any` / `all` 语义处理。通知本身不撤销已接纳的决定、不复活终态，也不解除独立的 `suspended` 原因。结果保存、入队、模型观察和用户送达分别核对，除未读的子项结果外，入队不承诺再次请求模型。父任务回答或命令回执到达后续接原历史。
已接纳的提问等待复用原 `accepted_control` 和调用键持久保存，后来的真实提问按原控制顺序接续子任务，不因分段或崩溃丢掉等待决定、重发问题。终态父返回 `waiting_parent=false` 不撤销子任务原完成决定；父的独立 `suspended` 原因也不自动解除，问题保留供显式 resume 消费。
暂停或等待父项的 Yuki 工作者可直接恢复。未归档的 completed 工作者接续新要求时用
`manage_task(action=resume,id=…,text=…)`。沿原 ID、来源和累计预算继续，不重开已结束祖先。
已暂停的原生委派恢复决策与结束后向原生会话发起新回合是不同操作，详见[终态与恢复资格](main-agent-runtime.md#终态与恢复资格)。
普通前台没有当前 Work 或正在处理另一项 Work 时，查询、读取结果、取消、补充或恢复原有子节点均按原内部 ID 与本地来源授权解析目标，无需先接纳新 Work。列表按原来源列出实际可管理的子节点，工作者仍限于自己的后代；共享目录中的安全元数据不授予恢复或追加指令权限。新派生仍登记真实当前父节点，不借旧目标管理创建空父任务；没有当前 Work 时先按[首次业务工具的规则](main-agent-runtime.md)登记当前执行。

工作者租约不占聊天会话锁；取消和会话 generation 变化使旧租约失效，迟到结果不得交付。
恢复时读取原执行回执，未知执行结果先查询原 run_id，不能重跑。
根任务未结束或仍为 failed（可 resume）时保留整棵树，与没有子任务的 failed 根一致；根 completed 或 cancelled（含放弃恢复的 failed → cancelled）满七天后，终态子任务按真实引用归档，整棵树归档时根的 journal、效果、输入、媒体与 protocol refs 一并释放；仍暂停或等待的后代保留恢复资料，不能因父任务结束顺带归档。
归档 ID 明确返回已归档，不自动创建替代 Agent。

子任务完成不强制附加正文；原目标资料与效果、产物交付查询保留，业务结束沿原决定提交。activation 结算后，父输入与完成回执只读取已提交 Work 行（completed 读 `sync_result`，failed 读原因），通知前崩溃由 maintain 按 notified_revision 收拢同一结果；管理端 cancel/fail 在写父通知的同一 writer 推进 notified_revision 与结果摘要，maintain 不再重发该版本。完成回执保存结果摘要，不再次复制完整 Work checkpoint。仅单项 `result` 查询按原
child Work ID、父子归属和通知 revision 读取对应 checkpoint；恢复后的新版本不冒充
旧结果。状态与列表查询不加载大笔记，旧已归档结果中已有的快照仍保留。

遗漏通知维护按原 Work ID、revision 读取 16 条候选页，先在 writer 外准备实际结果，再在
同一短 writer 内核原 child 已无活动执行租约、未归档、当前 Work/Canonical 来源和结果版本，
原子发布并清理已结束的 owner；纯通知不创建 execution lease，也不推进 fence 或取消代次。
真正的执行收尾继续核其原 owner、fence、取消代次和 SQL 时刻期限。实际消费依赖变化时释放
writer 后只重读当前仍合法的候选；其他页继续扫描，没有总通知数上限。忙碌或过时代际的节点只读退出。
父输入仍用原 child/revision 唯一键；七天归档只选根已 completed／cancelled 满七天的树，
仍沿原 16 条页及真实资源引用收拢，不改变执行器容量与并发策略。

默认全局两个工作者；子任务按现有调度器排队，不设固定入队或每根任务数量拒绝。
目录按内部 ID 分页，
执行收拢读取真实所属执行，不能以目录页面代替执行事实，也不要求全部子目标成功。
模型并发为一时沿现有模型调度串行接纳。
主、子任务激活不设每段模型请求或业务工具限额，也不按段保存后重新排队。
新根任务及其全部子任务共用累计计量，默认模型和业务工具累计限额为 null（无限），
定时到期发生若接纳 Work，其原工作树沿同一累计计量规则，不每段重置计数。
显式有限预算仍原子执行，不额外扣除固定 8/8 的收尾预留。
0087 保存的旧工作预算继续按原根 Work 计量；旧定时第二账本只保留存档事实，不再叠加扣费或执行限额。
不能把部署升级当作模型充值，也不能用旧镜像覆盖新写入的执行与预算事实。
失败请求、总结和含媒体的模型请求计费；等待、重启和恢复不重置预算。
预算耗尽仍可保存回执、维护租约和取消，不要求额外预算。

## 提示词与缓存

固定提示词、完整工具顺序/schema 和 Provider 设置在资料包之前。
工作者的固定提示词包含与主 Agent 相同的 Memory 使用规则，新的记忆查询回执不重复附带该规则。
普通聊天表达、任务进展反馈与公开资料查证沿同一固定合同；已有 child Work 无需再次 start。子任务用 `message_task(ask=true, text=问题)` 沿父子通信向父任务提问，并按原回执决定是否等待。
工作者按 Main 的方式准备当前运行资料；既有私有协议不被新 short_state 或目录改写。
Yuki 子 Work 的普通唤醒沿私有检查点追加。已配对根 Work 的普通唤醒使用当前公共历史开新链。
两条路径都按原合同处理未结清调用、合同变化与压缩，见[恢复条件](main-agent-runtime.md#根工作唤醒与精确恢复)。
图片按内容哈希单独保存，恢复时还原原始协议内容，不能因内联图片丢掉整条链。

恢复检查点保存协议 manifest；原协议项、图片、模型观察和压缩前链分别
存放为不可变文件对象，按原 Work 持有引用，shared hash 在最后拥有者释放后才可清理。
当前 journal 不再持有的协议对象（换链或压缩完成后的旧链、已替换的 metadata/pending）
在下一次保存按引用差额释放；压缩前链只在压缩未完成时随 manifest 持有。
对象单件默认 64 MiB，总登记容量默认 2 GiB，写新文件保留 64 MiB 空闲磁盘。
[追加保存的 continuation](main-agent-runtime.md#根工作唤醒与精确恢复) 每段一个对象，
重启后沿用仍与原件一致的文件，后缀作为一件新对象按同一政策核对。总量仍按实际登记容量计算。
启动配置为 `WORK_PROTOCOL_OBJECT_MAX_BYTES`、`WORK_PROTOCOL_TOTAL_MAX_BYTES`、
`WORK_PROTOCOL_DISK_RESERVE_BYTES`；
对应 `storage.protocol_object_max_bytes`、`storage.protocol_total_max_bytes`、
`storage.protocol_disk_reserve_bytes` 只允许全局热覆盖，在下一次检查点准备批次读取同一快照。
降低限额保留已有对象、读取与引用复用，只拒绝超限的新对象发布；调整政策后可原位重试。
计量属于资源约束，容量不足暂停并保留
最后可用检查点，不能因磁盘配额触发语义压缩。活动 Work 的旧输入媒体引用保留到归档或隐私删除，
不能由较早的 save 准备快照删除并发新输入。completed／cancelled、终态归档及 canonical 隐私清理释放对应引用；已不可续跑的 Work（cancelled、非工作者 completed、已归档工作者）在迟到回执或在途保存时不再新增 `runtime_protocol_refs`，新落盘对象仅登记为无引用对象交由既有 GC 回收，且不阻断迟到回执落账；
failed 仍可 resume，保留引用；cancel 即放弃恢复，同样释放。范围外的 failed 工作者与委派记录可由当前超管在本人私聊放弃，写入同管理端的 `manage_work`（见[主 Agent](main-agent-runtime.md)）。GC 每次直接按索引选出最旧的一页未引用对象（不翻读仍被引用的行，
也不在内存保存扫描位置，重启后照常命中），标记 deleting，再在 SQLite writer 外删除文件并收尾；
中断可续清。调度器在某次清理确有回收时下一 tick 继续，回收为零或失败后回到 600 秒周期。

人物遗忘时，共享会话里保留的 Work 仍可能持有已失效的已付请求。按原请求记录的可见事件、追加事件及摘要覆盖范围核对删除来源。
命中的 journal 退役旧请求正文和续接材料，仅保留 `source_changed` 恢复所需的原链、调用与输入标识、序号及中断状态。
接续核对已记录的执行结果，并按当前获准事实装配。独立媒体回执与其他 Work 仍持有的协议对象保留，
失去最后一个引用的对象进入现有 GC 删除队列，文件清理在事务提交后进行。

完整请求超过真实容量时走 Main 的 compact_current，保留初始材料、原回执与新旧链关联；最近一次执行检查点仍归该 child Work。
缓存由 Provider 决定；续跑持久化不代表 Provider 缓存永久有效。

插件后台 child 沿原 Job 及持久后代关系恢复，不把后台工作伪造成真人消息。
SDK child 使用原 plugin_invocation 来源，并核当前 live Host 的批准版本、允许工具、Memory
范围和上下文读取合同；插件退出、批准变化或权限失效不授予新执行。SELF 和定时来源
保留原主体、run 与执行来源，网关按真实 Presence 解析，不能伪造 automation_id。


## 配置、验证与回退

超级管理员可以用 `config set agent.subagents_enabled false` 暂停接纳新子任务，用 `config set agent.subagent_concurrency 4` 调整并发。两项都是全局设置，重启后生效。

`SUBAGENTS_ENABLED` 默认打开，仅控制 [SubagentRepository.start](../../src/yuki/runtime/subagent_repository.py) 对新 Yuki 工作者的接纳。
关闭后原调用重放仍返回原 child ID，已接纳任务继续执行。外部委派、接手与观察走 [start_external](../../src/yuki/external_agents/subtasks.py)，
独立核对真实人物、设备与原生实例，不经该开关。
`AGENT_MAX_MODEL_REQUESTS`、`AGENT_MAX_TOOL_CALLS` 及热配置 `agent.max_model_requests`、
`agent.max_tool_calls` 已删除；部署时从环境中移除，残留值被忽略。
主、子任务窗口由所选模型 Profile 的容量合同统一提供，不保留子任务独有的默认窗口。
`SUBAGENT_CONCURRENCY` 由调度器控制后台激活并发，收尾 reconcile 租约不占执行名额。
同一 SQLite 数据库只允许一个活动 Application；仓储仍核验每个工作者的原执行租约和 generation。
模型池仍保留前台名额；关闭调度器取消并等待
所有活跃 worker 收拢，错误由各次激活返回，不存放在共享执行器的当前状态。

定向协议测试直接比较 Chat Completions、DeepSeek Responses 和 OpenAI Responses 的
真实序列化 `messages/input`、完整工具和原生工具声明，而非只比较哈希。
覆盖长执行、父子交流、媒体恢复、预算竞争、取消、回执修复和七天归档。
真实缓存审计应使用隔离数据库与选定 Provider 的实际 API，不启动第二个生产 Bot，不发送 QQ 消息。
生产网关、RSS、Manager 和持久环境必须在更新 Bot 后复核。

部署前停止 Bot 并做一致性数据库及配置备份，使用目标镜像执行 `yuki init-db`，
升级至随包 Alembic head 后更新 Bot；0057 是工作者表的历史引入版本，不是当前升级终点。
回退先关闭新派生并收拢任务，保留当前数据库、工作文件、执行回执和预算。
恢复镜像必须兼容当前存储合同，不能用旧数据库覆盖上线后的写入；迁移 downgrade
也不等于旧代码兼容承诺。按目标版本查[升级入口](README.md#版本与升级)。

命令清理按索引查询 waiting 且 run_id 已知的执行。对明确声明随任务关闭却丢失启动回执的命令，另按原 request_id 查回运行，已结束的只存回执，未确认的不重发启动。失败或取消时沿原 run ID 取消。正常完成时，仅对本 Work 明确指定 `on_finish=close` 的命令按原 ID 关闭，含本人电脑上的命令。保留的终端可以继续运行，不阻止子任务提交原结果或父任务收尾。显式等待仍由原回执兑现。Client 保存真实终态或已取得清理结束的明确回执后，下一轮不再选中该命令。工作者可看子树事实，自己的租约只核销自己的调用。
