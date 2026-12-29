# 第三阶段运行时专项 · 从收到消息到下一次真实派发

服务端基线 `333d603a`。跟踪 [#983 私聊首响](https://github.com/YuanYeYouTao/Yuki/issues/983)、[#984 多轮衔接](https://github.com/YuanYeYouTao/Yuki/issues/984)，回归 [#982 首批检查点](https://github.com/YuanYeYouTao/Yuki/issues/982)，将分段证据交给 [#985](https://github.com/YuanYeYouTao/Yuki/issues/985)。本页列出待验证的设计，不宣称已复现线上瓶颈。沿用[共同约束](../../architecture/development-contract.md)、[主循环](../../architecture/main-agent-runtime.md)、[执行过程](../../architecture/execution-trace.md)、[工具与效果](../../architecture/tool-kernel.md)和[模型协议](../../architecture/model-providers.md)。

[第一阶段](Yuki-响应时间第一阶段-2026-12-28.md)已将脚本搜索、读页、发送的衔接区间借连接次数从 32 降为 23。属于旧样本，和单轮线上首响、实际锁等待分别统计。先在本阶段基线重放同一输入，再比较各改动。

## 1. 先写失败场景

下表每行从左到右是要复现的风险、可扩展的既有入口、验收时应留下的证据。优先走真实入口、SQLite、模型适配、工具和 Social，用脚本决定、可控本地 HTTP 和模拟平台固定外部行为。既有用例仅作起点。先补齐未覆盖的失败与中断，再动实现。必须隔离的情况先列全失败分支。没有复现的性能猜测记录对照与适用范围，不为获得变化而改业务。

| 场景 | 输入与对照 | 应核对的结果 |
| --- | --- | --- |
| R01 首派发归因错误 | [普通聊天](../../../tests/integration/test_execution_continuity_e2e.py) 冷启及预热，分别直发、静默、首批业务工具。按 X01 注入入账前等待，分开网关接收和账本取时。切换普通 Work 接纳，加入同群对照 | 原事件、首次模型实际派发、首次同轮投递和 Work 归属逐一对齐。无需 Work 的直发不新建根，静默单列。 |
| R02 背景读引起写队列阻塞 | [真实客户端读取](../../../tests/integration/test_chat_refresh_cost_e2e.py) 并发另一人的详情、事件及权限查询。分别保留空闲连接、占用池、让另一数据库连接持写事务，再启动两笔短写 | 分别标记谁在等待连接、进程内写入资格或 SQLite。保留到达顺序、池占用、前台首派发与后写完成时间。固定请求压力与优化后真实 Desktop 负载各测一次。 |
| R03 取消遗留游标或误丢提交 | [SQLite 取消](../../../tests/integration/test_sqlite_cancel_rollback_e2e.py) 在排队、取连接、BEGIN、语句、冲刷及提交交错取消，另测关闭异常 | 原异常、提交或回滚状态、读快照释放、下一写入及提交提示一致。关闭无法确认则保留原停止接纳行为，未知结果不重试效果。 |
| R04 复用过期身份或来源 | [来源变化](../../../tests/integration/test_chat_refresh_cost_e2e.py) 与[权限](../../../tests/integration/test_work_authority_e2e.py)。准备后、派发前或重试前插入撤回、换代、撤权、账号转交、人物合并、租约过期、跨会话观察失效 | 相同快照的重复读取下降，变化被现有核验捕获。新动作按原来源和当前资格处理，已提交历史、真实归属与已付请求不改写。无关变动不撤销有效来源。 |
| R05 记忆挤占前台或重复购买 | [前后台优先级](../../../tests/integration/test_memory_background_priority_e2e.py) 分别叠加自省在途、Dream 计算与发布、向量建索引及检索，再合并。插入前台请求、限流、重启、遗忘与向量档案变化 | 单列模型名额、HTTP、向量 SQL、后台进度与前台尾延迟。自省未结束周期重启沿原 cycle，前台抢占结束本周期后沿原 run 在后续有效周期接续，已存结果仍可按原回执收尾。见[配置与记忆](phase3-management.md)。Dream 按原边界发布，向量隔离及失效仍生效。不以停后台取得加速。 |
| R06 首批保存误删或重复 | [检查点](../../../tests/integration/test_work_response_checkpoint_e2e.py) 加[混合接纳](../../../tests/integration/test_work_mixed_admission_e2e.py)。首批接纳成功或失败、只读控制后结果键变化、同号跨响应、声明切换 | 原子接纳已保存的同一批不再重复发布。后续变化完整保存，配对、声明版本、原调用键及实际预算一致。 |
| R07 并行打乱真实依赖 | [工具批次](../../../tests/integration/test_tool_batch_failure_settlement_e2e.py) 交错独立读、写、发送、控制和依赖前序 URL 的读页，让只读段超过配置并发量且乱序完成。另测纯控制、全部未声明或超额被拒、重复调用号、普通失败、收尾异常和外层取消 | 只让同批可并行段重叠。按原批次核对准入、等待、拒绝、实际开始、原序配对、已完成项回执、兄弟取消和外层异常。模型决定的下一轮仍等待必要输入。 |
| R08 共用预算超支或多扣 | [插件限额](../../../tests/integration/test_execution_continuity_e2e.py) 测无限、显式有限和零工具，穿插子 Work、复用、拒绝、免扣的 read_result 与实际重试 | 批前余额与 T2 原子准入分列。保留原根累计量，零工具声明和逐项未执行事实正确。免扣不抹去实际执行。 |
| R09 工具效果重做 | [进程中断](../../../tests/integration/test_invocation_process_crash.py) 在意图、准入、效果、原回执、配对及下一请求之间分别退出并冷启。加[领域提交后缺结果](../../../tests/integration/test_domain_receipt_recovery.py)及异步插件撤权 | 仅未派发的原 T1 意图保留继续资格，T2 复核当次来源、授权、租约及预算。用原记录核对未知、迟到和已确认结果，按链、序号和调用键比对模拟外部实调、预算与投递次数。来源仍有效时，已配对未观察的结果能被 Main 看到。 |
| R10 长链重复装配 | [长工具链](../../../tests/integration/test_work_protocol_refs_growth_e2e.py) 加 R06，分别增加公共前缀、私有观察、同批片段与轮数。固定每轮新增量，另做大返回对照 | 分列边界比较、对象编码、清单、引用、协议锁和协议必传字节。对比工具结果、投影、下次请求与冷恢复。不可变原件不被跳过或串到别的根。 |
| R11 协议文件与媒体失配 | [长媒体](../../../tests/integration/test_tool_media_long_loop_e2e.py) 与[协议回收](../../../tests/integration/test_protocol_gc_backlog_e2e.py)。包括旧清单、缺件、损坏、相同图片不同来源、准备后新增输入、取消和并发回收 | 逐项核对文件引用、实际内容、媒体权限与可读性。可恢复缺件按原件重备，损坏不发布，旧引用释放不删在用文件，取消等待实际文件操作退出。 |
| R12 API 重试和备用跳误计 | [多协议备用链](../../../tests/integration/test_model_fallback_chain_e2e.py) 覆盖 Chat、Responses、Anthropic、Gemini。区分派发前拒绝、连接失败、带与不带用量的拒绝、504、断流、私有续接及原生工具。另测模型已派发但响应未持久化后的冷启动 | 主请求、物理尝试、备用跳和重新调度各自计数。显式备用与原协议的重发条件保持不变。结果未知、已产生用量或不允许切换时不另买请求，缺失用量保持未知。 |
| R13 订阅流解析改变原义 | [订阅回放](../../../tests/integration/test_chatgpt_plan_e2e.py) 改变 SSE 分块、事件数、输出长度，覆盖托管搜索后终帧空输出、途中失败、缺终帧、截断调用、取消与额度变化 | 核对原始项顺序、终态分类、工具不误执行、连接释放、订阅用量及请求次数。比较解析时间、峰值内存和整轮交付，首字节不算回复。 |
| R14 公私压缩错位 | [触发选择](../../../tests/integration/test_compact_trigger_choice_e2e.py)、[已付压缩恢复](../../../tests/integration/test_compact_cold_public_ingress.py)。覆盖软触发、硬容量、空摘要、手动压缩、未读结果及失效媒体 | 公共 P 只含逻辑公共历史，执行 E 保留私有尾部。原请求能装下时软触发失败仍能继续，硬容量独立处理。已付摘要不重买，压缩不代替 Main 观察。 |
| R15 多根交替误用旧前缀 | [三根轨迹](../../../tests/integration/test_work_three_root_trace_e2e.py)、[让位与换代](../../../tests/integration/test_work_yield_context_e2e.py)。交错插话、Dream 发布、撤回、更换连接与重启 | 逐根核对公共顺序、私有材料、未决结果和真实观察水位。精确接续保留签名、opaque 原序和配对，合法换链使用当前获准材料，过期前缀不补回。 |
| R16 诊断自身放大或误归因 | [轮次关联](../../../tests/integration/test_turn_invocation_correlation_e2e.py) 复用 R01、R07、R12、R14，比较诊断开关、慢写、队列溢出、整批无工具区间与部分缺样 | 缺样、嵌套、失败和取消分列，校验实际 HTTP 与平台回执。诊断损失不改变执行资格、预算或交付，量出采集本身开销。 |

## 2. 查证位置与删减顺序

### 首派发和后台竞争 · R01–R05

1. 从[聊天准备](../../../src/yuki/services/chat_preparation_timings.py)追到 [Chat 的校验回调](../../../src/yuki/services/chat.py#L1205-L1374)、[投影准备](../../../src/yuki/services/main_agent_turns.py#L193-L276)和[实际派发](../../../src/yuki/services/turn_execution.py#L217-L289)。分别标出第一次来源检查、候选投影读取、派发前复核、发布及人物与代次核对。[来源校验](../../../src/yuki/runtime/work_source_guard.py#L236-L475)已有复用分支，[公共投影](../../../src/yuki/conversation/projections.py#L268-L339)已有增量块。量实际读取行与编码字节，不能用调用次数推断全量扫描。
2. 逐个标明读快照所属会话、依赖版本和必须重新观察的时点。优先让同一边界内的组合读取复用已有 session，目标借用量随必要边界数增长。遇到新输入、授权变化、外部等待或发布时点，保留现有复核与原子提交。普通聊天可无 Work。已有 Work 在派发检查点与候选投影共同发布时保留失败回退，未获派发资格的候选不提前成为公共事实。
3. [数据库](../../../src/yuki/persistence/database.py#L354-L477)先取得写入资格，再取连接并开始事务。先减少客户端多余请求与重复借用，再归因剩余争用。不将等待者提前放入池。读连接不跨模型、网络、文件等待，短写只验证实际依赖并提交。按[模型名额](../../../src/yuki/model_runtime/executor.py#L310-L385)、[自省](../../architecture/self-reflection.md#调度与恢复)、[Dream](../../architecture/memory-v2.md#每晚的-dream)和[向量任务](../../../src/yuki/memory/embedding/worker.py)的实际资源拆账。复用原优先级、原调度和原领取记录，#977 的状态展示另案核对。

### 工具衔接和原件 · R06–R11

1. 逐批对照[首段接纳与保存](../../../src/yuki/services/agent_runner.py#L631-L808)、[余额读取](../../../src/yuki/runtime/work_control.py#L1151-L1171)、[工具准入](../../../src/yuki/services/invocation_service.py#L136-L200)与[配对后增量](../../../src/yuki/services/turn_execution.py#L586-L632)。只有阶段、原执行、请求、未决键、输入进度与发布效果均相同的工作可省。余额预读不代替 T2，派发事实不代替 T3。保留[已有并行段](../../../src/yuki/capabilities/coordinator.py#L193-L274)和原控制顺序，先定位独立读取在何处实际串行。
2. [派发边界选择](../../../src/yuki/services/turn_execution.py#L190-L211)逐项检查片段与输入是否在消息序列中。M 个候选对 N 项做线性查找时至多涉及 M×N 次成员比较，单次相等比较也有成本。先量实际命中位置、比较字节和耗时。若存在放大，优先复用构造序列时已有的选择结果，保持相等但非同一对象、重复内容、压缩替换和媒体过滤的原语义。
3. [WorkJournal.save](../../../src/yuki/runtime/work_journal.py#L379-L541)仍遍历请求。[ProtocolStore](../../../src/yuki/runtime/protocol_store.py#L138-L174)已复用不可变普通条目的摘要与大小，但[清单](../../../src/yuki/runtime/protocol_store.py#L248-L353)逐项处理 model_observations。逐阶段量旧观察的 JSON 编码、哈希、文件属性查证和实际写盘，区分内容去重与准备开销。核对压缩、换链、旧清单恢复时哪些记录仍会改变。对已证实不变的原件优先沿原清单引用复用，不以对象地址、时间戳或哈希单独证明依赖有效。保留未决输入媒体、旧格式读取、文件实际完整性检查和从验证到提交的回收互斥。
4. 若每轮新增 d 字节，初始 H 字节，连续 R 轮反复处理整串会累计约 RH + dR(R+1)/2 字节。按重复处理的本地正文、必须发出的协议载荷、现有清单与核验开销分别画曲线。优先让可复用正文只为初次与新增或失效内容付费，另计每轮固定成本及有效重建。核对是否把编码成本转给冷启、磁盘、锁、内存或 GC。

**R09 领域回执。** 按[原执行与领域关联](../../architecture/tool-kernel.md#执行回执与恢复)让领域已提交、Work 的 T3 原结果缺失。与完整 T3 可读时优先复用原件的路径对照。Social 按父操作及原分段查证，包含文件与附言，一段确认不能覆盖另一段未知。Memory 核对绑定的 mutation 与调用指纹，原生委派的引导、回应、取消和脱离核对原 Work、动作、执行者及请求摘要。只读回投影，不联网补做。插件异步等待期间撤销批准，派发前按现行定义和授权逐项复核，已发结果未知不重放，单项拒绝不扩大到独立调用。

### 模型协议和上下文 · R12–R15

- **R12 模型派发丢响应。** 单独重放[暂存输入](../../../tests/integration/test_lost_response_work_material_e2e.py)与[显式恢复](../../../tests/integration/test_explicit_resume_lost_response_e2e.py)。[冷启读取](../../../src/yuki/runtime/work_journal.py#L238-L268)按 `dispatched` 检查点内的 `metadata.input_ids` 区分已送入请求与后到交办。单有已派发的旧暂存输入、唤醒或完成通知不能补买丢失的响应。明确恢复或真实新业务输入按新链继续，保留原 Work、材料与预算。另验缺输入 ID、协议对象损坏、第二次崩溃、同要求重放及已有响应。证据不足不能从暂存状态推断已派发或授权重购，损坏保留原错误。Yuki 自行取消的请求按原换链合同另验。
- [订阅适配](../../../src/yuki/llm/chatgpt_plan.py#L190-L230)中成功流由 `_check` 收集事件后再由 `_decode` 解析。[共享 HTTP 路径](../../../src/yuki/llm/json_http.py#L269-L360)还负责用量、失败和实际尝试。先量解析与完整传输的占比，再评估能否一次遍历保留完整校验和有序输出。不得见到局部工具片段就提前执行。检查多个账户、API 与订阅各自的请求布局及真实缓存用量，保留显式路由。
- 对照[容量与压缩](../../../src/yuki/services/turn_execution.py#L1047-L1240)、[公共和私有覆盖范围](../../architecture/conversation-compact.md)及[原根接续](../../architecture/main-agent-runtime.md#根工作唤醒与精确恢复)。检查相同输入的容量估算、候选装配和调用序列是否重复，核对实发载荷与完整工具合同。稳定前缀仅在决定、来源、授权、事实与事件顺序等价时复用，不缩短用户历史、改变思考设置或增加压缩请求来改善统计。

## 3. 时间线与可复跑证据 · R16 贯穿全部场景

- 同一原轮次按父子操作关联逻辑 Main、物理尝试与工具，单列搜索子请求、公共和执行压缩、重试及备用跳。仅在存在相应轨迹区间时沿用旧口径，按链、请求序号和原调用 ID 关联最后一次成功物理响应的 `provider_response` 至同批首个 `tool_start`、最后一个 `tool_end` 至下一 Main 的 `provider_start`。另量响应解析、批内空隙及 HTTP 客户端实际 send 边界。`provider_response` 可在解析完成前记录，不能当作逻辑请求结束。对拒绝、复用、无下轮、无投递与取消保留原状态。并发取区间并集并检查关键路径，嵌套明细不叠加。供应商返回、工具结果、平台确认和用户端显示各有时点。
- R07、R16 在回放夹具另记原批次进入和返回、控制分段、逐项拒绝及等待并发名额的起止。[Runner](../../../src/yuki/services/agent_runner.py#L739-L804) 的控制调用和未声明拒绝未走普通工具计时，[协调器](../../../src/yuki/capabilities/coordinator.py#L119-L152) 的溢出拒绝早于工具区间，`tool_start` 又晚于取得信号量。混合批和纯控制批均对照整批起止，避免把等待、控制耗时算作空档，或因没有工具轨迹误判未执行。
- `chat_preparation` 不含后续派发中的投影发布。`provider_start` 早于 HTTP 请求。`model_phases` 的名额等待与持有、`phase_metrics` 的协议锁、journal、观察、输入、余额和结果保存均沿原口径。[写事务桶](../../../src/yuki/persistence/database.py#L384-L463)包含 BEGIN、提交或回滚与清理，不能再叠加子项。累计值无法定位单轮空隙时，仅在回放夹具用单调时钟补齐边界。按前台、后台及诊断分别收集连接借还、SQL 次数与实际步数、BEGIN、提交和清理，配对事件循环就绪到恢复的排队时间。池占用与重新建连单列，健康聚合桶相减不能得到锁等待。
- 建议在 `test-results/phase3/runtime/` 按场景和基线、候选分别输出运行命令、提交、依赖、种子、到达时序和故障注入点，脱敏时间线、规模与分布表、前后回执和预算差异、最慢样本及 JUnit。记录诊断缺失和不可比较项。大样本增加轮次、并发、历史时分别控制其余变量。沿原测试命令运行关联入口，例如 `uv run --frozen --all-extras pytest -q tests/integration/test_work_response_checkpoint_e2e.py`。原有输出在 `test-results/work-response-checkpoint/`，新增矩阵由实施阶段补齐。真实历史只核已有回执，公开产物不留凭据、私聊内容、原请求或未脱敏的协议对象。
