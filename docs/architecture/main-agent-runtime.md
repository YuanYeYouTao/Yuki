# 主 Agent 执行与恢复合同

从行为定位实现。可直接查 [请求与插话](#直接请求与插话归属)、[锁与抢占](#会话锁与抢占)、[等待](#等待条件与唤醒)、[根工作恢复](#根工作唤醒与精确恢复)、[外部委派](#外部-agent-委派)和[终态](#终态与恢复资格)。跨模块语义见[共同约束](development-contract.md#架构原语)。

## 执行与来源

普通聊天、主动群聊、自动化、插件通知自主轮和 SDK 的 Yuki 生成使用
`MainAgentTurnService`、`AgentRunner` 和 `MainAgentBackend`。自动化不再拥有第二套
模型工具后端、名称映射或参数转换。独立 agent_sessions 与辅助模型不属于主合同，持久子 Agent 复用 Main 的完整工具合同。
应用装配采用同一个 `YukiRuntime`，持有共享的主 TurnService、Runner、固定工具合同及
Work/子任务调度器生命周期。Chat、SELF、定时和插件主调用使用这个实例；定时与SELF
通过共同的真实来源入口装配本轮材料，再调用共享 TurnService、Runner 与固定合同。
Runtime 不持有单一当前 Conversation；每次调用仍显式传递其原来源、权限、场景和执行 ID。
插件注册完成后冻结主工具清单，再启动 Runtime 的恢复调度器和插件后台主调用。
Chat 在构造时持有该固定合同及实际 short_state、参与反馈和响应观察依赖；Workspace、媒体、
Sandbox、Social 与 Emoji 依真实依赖顺序构造，不依赖启动后的 None 槽回填。
Participation 接收实际领域服务与 bound method，各领域事务和生命周期仍归原 owner。
语义自主提议和定时唤醒以正式 SELF 来源进入这条执行链，
真实 QQ 小范围社交效果验收仍需单独记录。

`MAX_INPUT_CHARACTERS` 只计算本次新发的正文，直接入口、群聊合并和原 Work 补充共用这一口径。引用沿原来源加入上下文，完整请求仍受模型实际容量约束。

完全缺少正文、当前附件、Bot 提及及引用内容或引用 ID 的平台输入在 Processor 入口静默返回，不固定模型、不入账、不通知当前轮，也不接纳 Work 或启动 JEV。正常纯媒体、只提及 Bot 和真实引用仍按原来源处理；准备后没有可处理内容时只清理本次未就绪输入，不发送固定的“请输入内容”提示，不撤销原 Work。真实语音或视觉失败继续保留已有错误事实。

普通消息触发 Main 前不再补查昵称、群名片或群名。资料使用原事件携带的字段与既有内部目录，
缺名仍按原 Person、Conversation 和内部事件接纳、装配与回复。真实资料通知只更新资料，
不成为新的 Main 激活。该更新不增加工具、提示词或运行资料，不改固定声明及公共历史前缀。

真人输入从接纳、准备到工具和交付都处在共享模型执行器的前台活动范围；用户来源的持久
Main 恢复同样登记活动。SELF 自省沿原 best-effort 后台名额退让，等当前活动结束并经过配置的
安静间隔后再准备下一批。工具间隙仍属于原前台轮次，不会被误判为空闲；取消会释放活动范围。

`MainAgentTurnService._run_prepared` 在实际 Main runner 活跃期间，通过 `ProcessingStatusService` 后台维护原 Conversation/Presence 的原生正在输入状态。已知 Presence 的连接不支持对应私聊或群提示时，内存 Registry 直接跳过该 UI 动作，不查询路由或群成员；其余沿原路由、Registry 和内部 source event 取得适配器。同一入口重叠执行共用临时引用计数，最后退出请求停止续期，在途 UI 请求与原生停止仅由后台收尾，不等待路由、刷新或停止 API 才交回 Main 结果。服务继续持有并收拢 UI task；相邻同入口的新提示在后台等原停止请求完成或超时后再开始，模型不等该顺序。等待中的 Work 不维持提示。应用关闭先由 Runtime 收拢执行，再关闭状态服务并等待剩余 UI task。后台提示失败只写诊断，不裁决模型、工具或交付结果；该状态不入账、不建立回执或预算，不改变固定工具声明、静态提示词或缓存前缀。平台实际范围见[平台适配](platform-adapters.md#空输入与处理状态)。

所有主入口使用同一静态工具政策，部署内固定完整工具清单直接可达。工作者使用同一声明，具体
执行、pending 等待与授权遵守 [Tool Kernel 合同](tool-kernel.md)。

模型侧每项业务只有一个公开名称和参数合同。冻结清单只来自主工具注册表，不追加 DSL
或插件的自动化别名。声明变更在合法新链应用。
续跑仍保留执行记录、预算和已提交回执，不改写旧 Provider 请求或重跑已有操作。

运行状态用 `state_scope=current_activation` 区分本轮激活与持久 Work 生命周期。
`no_active_work` 只表示本轮没有激活的 Work，不表示过去未接纳工作或工具失败。
没有当前 Work 时，`recent_work` 保留本人（或同一 SELF 场景）在当前 Conversation 与 generation 最近有目标的 Work 的真实 ID、状态和目标短线索。用户消息和本人定时发生互相可见，插件、委托与执行边界来源仍分开。
读取按当前同人关系展开原人物 ID，逐个查其实际存在的来源范围（包括旧的空来源）。每个范围先核对本代、其余权限范围与子任务可见性，再按更新时间、原 ID 降序取首项，最后合并。SELF 与缺失人物仍按原字段匹配。两次选择共用一个读取快照。
若最新执行没有目标，另列 `recent_execution`，含其原 ID 和状态。没有目标的执行用 `request` 附上触发它的原消息摘录，让新的一轮看得出它在办哪件事；原文只在原会话或本人私聊里给。前者可以缺席。只给最新执行附 `recent_steps`，最多
8 条原回执事实（tool、ok/pending/uncertain、status、run_id、error_code、artifacts、
delivered），不含调用参数原文。这用于识别已有工作与已发生的效果，避免重复创建或重做；
三项执行计数、完整步骤和创建者等详情使用既有查询工具按需读取，授权不变。
有当前 Work 时保留其完整目标，不附 `recent_work`。
当前执行的 `goal=""` 表示尚无目标。没有激活时不填当前 ID 和目标。
`get_tasks` 普通目录在分页前排除已完成或取消的无目标根。未命名的失败、等待和委派仍可查找。按 ID、个人接口和执行审计保留真实记录。
`recent_work` 的目标摘录最多 160 字符；`goal_complete=false` 明确表示摘录不完整，不能代替原目标。

运行资料另列「进行中的其他工作」（[other_works.py](../../src/yuki/runtime/other_works.py)，#930）：本会话当前
generation 所有未结束的根 Work，新一轮和被唤醒的 Work 都有，不含自己和子任务，子任务不收到这份列表。
每个 Work 一行，依次是完整编号、来源、状态或在等什么（UTC+8）、在做什么、可续接：

- 「看得到」不等于「能续接」。只有按现有规则此刻真能 `resume` 的才写「可续接」，权限仍在执行处核验。
- 「在做什么」在私聊里先取该 Work 笔记的第一条 `next_steps`，没有才用触发它的原消息，因为私聊里所有 Work 都服务
  同一个人（与 `handling` 同一口径）。笔记的隐私代次变化后不显示。群聊只用原消息，不显示别人 Work 的笔记和目标，
  也不引用插件通知的原文，因为公共历史里没有它。自主轮和插件的目标是固定模板，不使用。
- 原消息按公共历史的同一条件显示，离开历史后只剩来源和状态。换行和分隔符会被替换，不能伪造一行或一列。
- 插件自己发起的调用（`plugin_invocation`）结果交回插件，只列它自己来源范围内的 Work。
- 新的在前，最多 16 行，超过时说明用 `get_tasks` 查看。没有其他工作时整段省略。

它只在当次激活的运行资料里，不写公共历史，也不改变运行资料之前的任何内容；不拦截、合并或取消任何 Work。
每次激活固定一次查询，走 `ix_runtime_work_open_scope`，与历史 Work 数量无关。
续接目标或等待内容不清楚时，用 `get_tasks(id=…)` 查完整 goal、wait 和 revision。目录、时间和来源等摘要
不授予私有步骤读取。原 actor、Conversation、generation 和执行树范围
获准时，直接读取原 effects 的最近一页、真实结果及原 note；`limit/cursor` 续读更早
记录（新到旧），不聚合完整 journal，也不另存进度摘要。只读控制（`READ_ONLY_CONTROLS`，
即 `get_tasks` 自身）的步骤只列名称与状态、不内嵌其 result：它只是同一批步骤的早先视图，
内嵌会让每次查询逐层转义套入上一份结果。整份结果与其他工具一样受结果预算约束，超长时
给有界预览、`artifact_handle` 与 `read_more`。范围不符时明确
`progress_available=false`，不把缺失步骤当作没有行动。`observed_at` 是查询时间，步骤的
created_at/updated_at 是原回执时间，生命周期和计数本身不能证明业务已做完。
后端身份、权限和恢复事实仍保持完整。
`recent_work` 和步骤的自动注入按原 actor、Conversation、generation 及执行来源核验可见范围，
不因为查询工具能读全局目录就自动注入其他会话的工作。
不注入完整 journal 和工具正文；同会话的其他工作只有上面那一行。既有请求链只追加当前视图，不重写历史状态。

当前场景只用简短的群聊/私聊说明，不预取称呼全集或关系评分。常驻记忆段可以含称呼类事实，并带 `fact:ID`。短期记录只展示当前有内容的 slot/text，写入只需要 slot/text，返回本次槽位结果；清空和到期仍沿原存储语义处理。插件资料保留实际来源。

`Settings` 从唯一 `SOUL_FILE` 读取用户人格原件，名称取当前 `character_profile` 的已提交资料。
[PromptComposer](../../src/yuki/services/prompt_composer.py) 将最小角色身份、SOUL、[prompting.contracts.CORE_CONTRACT](../../src/yuki/prompting/contracts.py) 和 Memory grounding
合成稳定系统段。SOUL 是自由 Markdown，精确展开 `{{name}}`，空正文只省略人格段。
性格、关系、喜好、动作/旁白偏好和虚构语气示例归 SOUL；工具、统一发送、Work、回执与
自主触发语义归程序规则。Main、SELF、自动化与子 Agent 复用相同入口。
名称、SOUL 与 Dream 已发布的常驻记忆和经历目录随新链装配，不改写已付请求。已配对根 Work 正常唤醒时重组，未结清调用、
Provider 暂停重放与子 Work 的精确恢复沿原链。改名不使未知派发可重购。见[恢复条件](#根工作唤醒与精确恢复)。
工具说明使用中性角色称谓，不因改名重建 manifest；历史只认原事件名称快照，不用当前角色名补造旧名。
桌面与 CLI 共用单 SOUL 读写/重载合同，详见[SOUL 管理与升级](../operations/soul-deployment-20261022.md)。
Main 的系统约束、
插件资料、外部事件、聊天历史、附件、网页结果和 compact 检查点不再附加概括性“不可信”
提醒；原事件类型、来源、内部身份及 `<runtime_context>` 的程序资料标签仍按原载体保留。
工具执行继续由后端核验真实授权，已有付费请求、工具声明和冻结历史不追溯改写。

当前时间与历史显示统一默认 UTC+8，个人与 SELF 时区偏好、读取/设置工具和存储已退出。每次准备运行资料（`<runtime_context>`）都带 `current_time`，如 `2026-11-07 21:30:05 星期六 (UTC+8)`，取准备该资料时的系统时钟，不保存首份或最后展示值。每次激活（用户消息、Work 等待唤醒后的恢复、自动化到期、SELF）的首个新请求都准备一次；同一激活后续请求只在程序追加新的运行资料（如参与资料）时随之刷新，工具往返和 HTTP 重试保留已提交原件，不改写旧请求的时间。`time_get_current` 工具已删除：长 Work 等待唤醒后的新激活会重新给出 current_time；同一激活中途需要精确时间时可用 `run_command` 运行 `date`。精确恢复原已付请求时不另加新资料。
明确指定的安排时区仍属于任务本身，真实时间按 UTC 保存；原付费请求中的时间原件不重写。
本轮运行资料取准备时的当前值，排在当前触发正文前。已配对根 Work 正常唤醒时，现场排在可复用的工作材料、未读轮次和动态回执之后。运行资料以 `<runtime_context>` / `</runtime_context>` 包裹，固定系统约束说明其中是程序提供的本轮系统运行资料、不是任何人的发言，并保留前后双换行，触发正文紧随该块，其后还可追加本轮附件等材料。标签只说明资料来源，消息角色仍为 user。资料包含本轮 Work 状态、可见工作线索，以及原入场或 Work 场景绑定的局部参与反馈；为空无标签。它不进入公共 FrozenFragments、自动 dynamic_snapshot、观察或摘要，不再保存首份、变化差量、移除流水和最后展示值。一个 Conversation 的公共投影只冻结事件的纯渲染：一条事件的文字只由它自身的不可变事实与渲染设置（角色显示名、时区）决定——回复只写 `回复:#T`（账本外引用写 `回复:账本外消息`，平台给的引用文本入库时存为该事件的快照，`read_chat` 返回），主动轮原因与 `转达:` 只写原因事件 ID，不读当前名称或别的事件正文。触发消息同样按纯形态冻结；本轮资料（引用正文、带缓存状态的 `[本轮附件索引]`、仅附件／仅 @ 的占位、语音转写提示与未识别说明）只作为 `current_inputs` 尾部，以插话格式 `#{id}>…` 接在触发之后的同一条消息里，不冻结。渲染设置变化是显式重建原因 `renderer_settings`。当前说话人、入口和个人偏好不建立另一份公共历史（[任务书](../history/2026-12/Yuki-事件呈现纯函数化任务书-2026-12-05.md)）。

公共投影按原会话顺序只在末尾增长。同一激活后续请求的观察边界只把本激活未见过的事件补入自己的链；它越过的、本激活已知但尚未发布的事件（主要是自己发出的行）不回到链上，而是在下一次补入新事件时按原顺序先发布，分组与角色同下一次 Main 渲染；其后没有新事件的照旧留给下一次 Main。此前这些行被越过后成为空洞，之后发布的插话（如 Work 连发期间另一位成员的发言）排到它们前面（#901）。

Provider 会话元数据沿真实 canonical conversation、generation 和已有 Work ID 传递。未接纳 Work 的主请求使用 main 分支，接纳后沿原 Work 分支；公共及私有 compact 继承原请求的身份。通用结构化请求与原生搜索辅助请求在已有 Work 控制器时沿原租约传递身份；独立结构化请求可透传已知元数据，没有明确来源时保持空值。该元数据只进入 HTTP header，正文和固定工具合同保持原有装配。
普通私聊和群聊、这两类消息 Work 的唤醒（续跑、wait 到期、子任务结果）以及 Yuki 主动发起的私聊，在首份 `runtime_context` 末尾用 `reply_hint` 区分历史记录和当前发言：最终正文对方一个字都看不到，模型决定发言时用 `send.text` 发送原话，也可保持安静。提醒文字只在 `services/reply_hint.py` 一处维护；Work 唤醒的请求同时带私有工作材料，首句改为说明聊天记录是已送达的消息、工作材料和回执只有模型看得到，其后与普通聊天相同。提醒只属于本次激活，不进入公共历史，也不追加到工具续轮、精确恢复、子任务，以及 SELF、定时和插件入口。
普通主轮不默认注入完整 participation 状态、管理权限证明、最近投递包装及空视觉观察。
定时新激活在同一运行资料块说明原创建者、原 Conversation/平台、automation/run、真实创建时间、
scheduled_for，与同块 `current_time` 一起明确当前目标已经到期，不把原相对时间从现在重新起算。
资料在首个合法新请求准备时冻结，工具往返和 HTTP 重试不重复追加或回写旧请求；原恢复 transcript
沿原初始化跳过合同接续。它不包含第二份完整目标，也不进入公共历史或固定系统前缀。
执行仍核验当前身份和授权；真实媒体、附件错误、聊天时间线及发送回执保留在原入口。
当前 Work 状态沿原私有有序输入尾部接入。工具往返与恢复保原签名、调用/回执配对和初始请求，不将新运行块插回已经增长的轨迹前面。
有 Work 和无 Work 的 Main 均在本来需要的下一次正常请求前，经 `AgentToolBackend.participation_context(runtime)` 读取相关参与事实：`participation` 下的原讨论和对象、自身意愿、语义判断及原来源顺序。只投影已有 SelfReport、UnitSemanticReview 和未释放的相关 Boundary，不复制概率、队列、人物列表或新建第三份刹车状态。反馈沿原有序输入尾部追加；已付请求、冻结前缀和初始运行块不改写。原生 pause 或 opaque 精确续接不能插入时，留待下个合法业务请求。反馈不进入业务 mailbox，不单独唤醒 Main 或购买确认请求，也不否决发送、已接纳输入或原任务；后端收起尚未选择的普通机会，本体结合当前交流决定是否继续闲聊。
文件、终端、完整自动化目录均使用已有工具按需查询；长期记忆除[常驻记忆段](memory-v2.md#常驻记忆段)外也按需查询。

主 Agent 的 `get_tasks(id=...)` 按原内部 Work ID 只读查询全局安全目录，
与安排目录读取一致，不按创建者、当前会话或 generation 过滤；
不给 `id` 时有界分页列出同一目录，`status` 默认 `active`，
查已完成、失败或取消的工作用 `done`，同时看活动与终态用 `all`。时间以带 +08:00 的 ISO 字符串展示。
`limit` 默认 8、允许 1–50，`cursor` 用于续页，不把这个简表宣称为完整任务存档。
全局投影只提供安全任务元数据和创建者标识，不提供 journal、工具正文或跨会话聊天内容。
子 Agent 使用 Main 的固定完整工具合同，其 `get_tasks` 查看自身及实际后代的安全事实；指定节点
管理也限于该子树，原祖先和兄弟不因此开放。`parent` 可分页查询直接子目标。默认列表只列活动根。
可独立验收或停止的目标分别登记，同一成果可以含多个原生或外部子项。
只有沿原来源有权读取进度时，`get_tasks(id)` 首屏才提供已完成根存在的内部结束文本
`completion_text`，沿用工具结果预算。子项继续读原结果。结束文本不能证明文件仍可用、版本正确或已送达。
进度中的 `note` 与自动装配的 `context_note` 按同一规则核对会话、generation、主体（含同人归并）、
read_scope 和隐私代次。当前读取者无权访问笔记时，仍可查看获准的步骤、用量和等待。原调用参数和回执保持不变。
笔记的 `refs` 按原样保存，只供模型自己回看，不核对是否存在，也不授予读取权限（#931）。只有 `artifact:` 例外：保存时按当前读取身份核对，有权读取且未过期的产物随笔记保留，其余不保留，笔记照常保存。保存笔记时记录入口绑定的读取身份。工作者和插件 Main 从当前已认证来源取得读取身份。无法确定身份时笔记不可读。
顶层隐私代次必须匹配当前代次。旧笔记可能只存了顶层代次，嵌套访问记录中有代次时也必须匹配。
接续已有成果时，用 `get_tasks(status=done)` 找已结束的根。有直接子项的列表行给出
`children` 参数，用其 `parent` 和 `status=all` 查询原子项，包括已结束项。按原委派 ID
和新的明确要求续跑，沿用原会话及已有的归属规则。原生回合停止仅证明该轮结束，
后台活动仍看实际事件。没有新要求时，用 `wait(for=[{"run": id}])` 等它的下一份结果或其他真实信号，或按约定复查。
两个查询不要求先接纳 Work，不获取执行租约，不追加输入、恢复工作或发放预算。
进度、用途、结束时间和已有结果的追问先查询原 Work，不因此另行 `start`。
终态查询不会复活旧任务；真实独立新请求仍可接纳新 Work。
持久状态是查询时刻的生命周期证据，具体执行与交付仍由原回执证明；
查询不扩大修改权限、不授予原未知调用的重派资格，也不把口头承诺当作已执行事实。

当前群的 active 自动化目录不再预取进每轮主 Agent 上下文。明确涉及自动化的当前请求由
`get_schedules` 按需核实；读取目录不授予修改权限。普通聊天、SELF
自主轮、插件唤醒和定时 Agent 不因群里存在定时任务而自动收到定时清单；
正在执行或等待的 Work 见上文「进行中的其他工作」。

定时使用固定主 Agent 工具声明，TaskSpec 不选择工具名单。执行时依据原永久创建者或
SELF 及当前真实授权核验；创建时的 USER 身份不永久封顶。每次模型请求和效果执行复核
原来源、所有者、租约及会话 generation；当前授权被撤销时停止旧授权执行。原 Work
可明确沿原 ID 继续，插件安装批准仍按原事实核验。

人物管理和目录读取使用当前归并后的 Person，原 Work/source、事件作者、委托快照、journal、
工具调用键与根预算保持原件。账号转移、停用或没有可选的人类平台账号，不单独阻止已接纳的
内部计算；新平台效果在派发处核实际目标、Presence、Binding和当前真实授权。原人物或当前根人物
显式禁用、Work取消、generation失效及批准撤销仍生效。人物合并或改名不取消在途模型请求，
不重买已付响应，也不修改旧工具配对或冻结前缀；新请求开始前复核真实人物授权。

`ToolActor` 传递真实主体和执行来源。聊天保留内部事件 ID，定时任务保留原 run/execution ID；
不能生成假的 InboundMessage、QQ 消息或提及来通过校验。定时来源仍为 scheduled_automation。
历史、记忆的主动补查使用同一读取授权；长期记忆只自动携带 Dream 发布的常驻记忆段和经历目录。新写入的事实可立即按需查询，当前消息不附记忆增量。常驻记忆段的可见范围比读取授权更窄：不含私聊来源的他人事实。记忆写入仍需真实证据，
定时任务通过 evidence_event_id 引用创建者在当前会话的原始事件，不把任务指令伪装成人类发言。

一轮有对应的人，就按这个人当前的权限执行；没有，就只管 Yuki 自己的工作（#920）：

| 这一轮 | 执行时按谁的权限 |
| --- | --- |
| 真人消息 | 说话的人 |
| 私聊里的插件通知、SELF 唤醒和 SELF 自己定的日程 | 私聊对方 |
| 群里的插件通知、SELF 唤醒和 SELF 自己定的日程 | 没有人：可以等待、查自己的任务、记笔记，不用任何人的设备和授权 |

对应的人在接纳 Work 时写入来源的 `actor_person_id`，续跑、重启恢复和子任务沿用同一个人，并按当前事实复核：
私聊仍属于这个人、账号没有转给别人、本人没有停用，通知还要求原投递授权有效。是否超级管理员在每次执行时重新查询。
通知的 Job 另存 `source_person_id`（建立投递授权的超级管理员），它不用于执行权限。来源里没有人的旧 Work 照常续跑，仍按没有人处理。
通知正文不是对方说过的话，不能作为其记忆证据；通知回合的 `send` 仍只能发给原授权的收件人。
对方在 SELF 回合进行时说的话是自己的请求，开自己的一轮，不并入 SELF 的工作。私聊里的 SELF 可以管理对方的日程。
这个人只用于执行时核权，不写进提示，各类回合共用同一段请求前缀。没有对应的人的等待、笔记和工具结果归 SELF。

SELF 使用数据库内唯一的 `PrincipalRef(self, self)`，产生的记忆、经历和日程归它自己。私聊里的唤醒和日程由
`ToolActor.person_id` 带上私聊对方，只决定执行权限，日程的创建者仍显示为 SELF。自主入口的
`ToolActor` / `TurnAuthority` 使用可信 `initiative_run_id`；SELF 定时入口使用真实
`automation_run_id` 与 `scheduled_automation`，沿同一时间扫描、唯一到期发生和共同 Main 工具合同执行。`SelfInitiativeTrigger` 固定原 Conversation、
generation、Presence 与传输目标：群里的唤醒带 Space 和群，私聊里的唤醒（定时唤醒，#541）没有 Space，目标是该私聊的对方账号。
SELF 不必属于任何群；群里醒来只是恰好在某个群里醒。群成员和资料来源都不授予其私人权限。
本人电脑、编码 Agent 目录与委派按真人 Person 授权。来源的 `actor_person_id` 为空时，
`get_tasks(agents=…)`、带 executor 的 `start_subtask` 返回该调用自己的失败
`external_agent_person_source_required`，本人设备上的文件与终端返回 `local_device_person_source_required`，
都不使整个 Work 失败，也不扩大到主人的设备。
`ConversationTurnSnapshot` 使用原 event、initiative run 或 automation run 三者之一；无事件工作不得借
最近真人消息补锚点。SELF主入口除常驻记忆段外按需读取当前场景可见的SELF Memory：群里是当前群及该群可见范围，
私聊里是 global 与可见人物为对方的 private；主动SELF写入沿原initiative和原执行的真实工具回执，不借真人事件，
默认可见范围是当前场景（群里为本群，私聊里为对方），私聊场景的工具回执归该私聊对方的 Person 所有（`0168`）。
每次模型请求、工具执行和发送准备仍复核原 run 与场景权限。SELF 自动化保留原
Conversation、Presence 和群绑定或私聊入口（在私聊里创建的安排没有 Space，到期后省略 target 的发送仍回原私聊）；
每次新到期发生使用该会话的当前 generation，
已接纳 Work 则保留原发生代次。SELF 的社交调用沿共同目标选择、资料授权和发送回执处理，不设来源专属四动作、当前群或提及名单；
私聊场景里省略 target 的 `send` 发给该私聊的对方。
固定工具声明不随主体改动，执行处拒绝不获准的能力；详见 [语义参与接入](semantic-participation.md)。

模型侧只用 `send` 发送可见内容：省略 target 时发到当前群或私聊，显式 target 可指定
其他人或群，后端选择私聊或群聊路由。表情、附件和引用由同一工具的参数表达；提及直接在正文原位置写 `@名字`，同名默认选当前会话最近实际发言的账号，均无记录时按 Account ID 稳定选择，指定账号时复制 `@{account:UUID}`；语音合成与发送已退出；
真实网关发送和持久回执组成普通工具结果，`uncertain` 不自动重试。一次循环可按实际需要多次发送，也可
完全不发送；模型最终正文交回原调用方，不会自动作为平台聊天消息发送。
发往触发会话以外的消息是**转达**：由真人消息直接触发的执行（`trigger_event_id`）把消息发进另一个 Conversation 时，
出站事件的 `caused_by_event_id` 记下这条请求事件（#289）；SELF、定时与没有入站请求的续跑不带来源。
[公共渲染](../../src/yuki/event_prompt.py)只显示 `转达:#请求事件ID`，不拼入来源会话、委托人姓名或请求正文。
需要时模型按事件 ID 用 `read_chat` 的 around 回查，读取仍按[聊天记录读取](chat-history.md)的现行授权。
请求者被遗忘时这一列清空，消息本身保留、标签消失。`report_progress` 和本轮最终回复
效果队列不再是模型可调用合同。工作完成可以安静结束，不需要人为制造发送回执。
固定媒体提示将表情作为聊天语气，按当前话题和任务需要选读附件；讨论图片本身时仍可具体查看与说明。
自然配图通过 `send.sticker.goal` 表达情绪或含义，正文先发、后台选图；纯表情可省略 `text`，不要求模型等图或逐张复述标签。
有前台文字（包括只写 `@名字`）时，提及和引用随前台原位发送一次，后台只追加图片。配图意图与首个正文发送 claim 在同一短事务保存原来源，并关联原文本回执；
后台沿原分段计划等待文字派发结束，失败或未知同样保留原配图意图，不要求正文全部成功。
正文前不单独补查配图来源，正文后不另开接纳写事务；来源查询与必要复核复用原 claim。
重启或工具重入继续原意图与回执，不重发正文，也不借今日 generation 重建旧配图来源。
分段发送在关闭时中断，或启动时发现已开始的原计划仍有未派发步骤时，只在原父回执记录派发停止；
已发送、未知和未发送子回执保持原事实。没有真实撤权时，原配图继续独立恢复。
固定系统合同的【发言】指导日常说清当前值得回应的一层后收住；确认或话头转移可以自然结束。【发送】要求可见回复调用 `send` 并把原话放入 `text`，同一次调用内换行分条，说完或无需回应时直接结束、不再调用 `send`，最终正文不自动送达。不设条数、统一字数上限或后端发送配额。空 `send`（无 text、file、sticker，或 text 清理后为空）在执行前拒绝，不建回执、不触达平台；拒绝说明本次未发送，并指出已说完时直接结束，不催促补内容（#886）。是否交付只看真实可见消息与原回执，不把非空内部正文推断为发言，也不按空调用或工具错误次数计算漏发。
交互任务有实质进展、阻塞或待决定问题时及时简短说明，完成后交付结果；同一任务的操作结果可合并反馈，静默执行约定仍然适用。
没有新进展不刷屏，已送达的结果和附言不重复发送。
Main、JEV 和插件读取同一事件原位提及快照（显示名、Account、原 Assignment 和位置），不从后来的账号归属或历史末条猜测对象。目录按目标入口的实际账号返回；精确 Account 引用直接批查该平台账号，普通文字不查提及目录。
固定前缀和工具描述变更只影响新请求，已付协议保留原件。
模型的无工具 final 在普通聊天、SELF 和自动化入口都是内部终止信号，不触发未发送纠正轮。
结束范围覆盖原 Work 时经共同 complete 入口接纳决定，由原 writer 收拢所属执行和晚到业务输入；没有
Work 时返回内部结果。自动化沿原 Work 终态收尾，完成不强制发送；发送是否发生由原回执证明，内部 final 不证明 QQ 已回复。参数、权限或预算拒绝不伪造发送尝试，未知发送不盲目重试。
共享执行提示明确要求：当前真人委托的写操作按真实回执简短反馈，相关结果可随任务进展或交付合并说明。
实际发给当前会话仍调用 `send`；未确认不宣称成功，已送达的
同一结果不重复反馈。明确安静执行、自主 SELF、定时任务和后台维护不因此额外发消息。
这是 Agent 的执行指导，不新增关键词判断、强制代发或恢复循环；合成回放验证提示装配、
工具回执顺序和显式发送边界，不证明真实模型在任意场景都遵守提示。
恢复读取沿原 effect 到领域回执：Memory 认绑定 mutation 的原 outcome，原生控制认原 Work、
action、actor 下的 operation；不以当前 fact 可见性、设备在线或是否有 run 重判已确认效果。
已保存的完整 T3 结果优先；缺结果时恢复出的模型结果与效果证据使用同一事实，保留
`executed`、`mutation_committed`、pending/uncertain。steer/respond 被接纳不是任务完成，
cancel/detach 按原动作语义解释。Main 与 worker 复用这条读取链，原预算和身份不重置。

记忆写入不创建独占轮、单次写配额或特殊发送权限。每次操作仍核对原 actor、授权、
输入来源、预算和效果回执；发送继续经 Social 权限、路由与投递合同。记忆写和发送可在同批按原调用顺序执行，真实结果逐条返回。原未知调用不重新派发，后续独立调用不因历史未知被整体拒绝。
`NO_REPLY` 是合法内部沉默，`return_to_caller` 不制造真人收尾通知。作为 `send`
正文的完整 `NO_REPLY` 仍在发送和回执前拒绝；子 Agent 可沿真实来源与授权发送，内部结果与实际发送回执分别记录。

工具执行、pending、retryable 和 committed 判据只来自类型化执行事实或原持久回执，
不从模型可见展示文本反推。新 call 每次核当前授权并读取当前事实，不以另一 call 的同参
业务结果代替执行。原 call 与旧 readonly alias 沿自己的持久回执恢复，保原展示与执行事实；
纯 query-vector、不可变内容及 Provider 的真实缓存各沿原合同。恢复不增加新执行或重置预算。旧格式只在一次升级中归一；原回执和已付快照保留原件，新执行不保留旧参数解析器。来源标题和摘要等展示材料不作为执行权威。
单次 `send` 的纯文本复用原回复分条规则（换行、结构与字数上限），
逐条持久化发送回执；模型主动多次调用仍是独立的发送。部分发送未知时停止后续
分条，重入只读取已有回执，不盲目重发。文字、原位提及、引用与媒体先形成共同内容，再由适配器纯 `plan_send` 布局成实际派发。
`send` 是显式会话交付，不要求先登记工作；它仍被视为真实副作用，
目标权限、路由、mutation 围栏和投递回执均在执行处核验。普通写操作沿原领域授权和回执执行，不强制先接纳 Work。社交工具不再对发消息或戳一戳施加额外的每目标/全局分钟频率上限。
已接纳 Work 也不额外施加发送次数或 16 条/60 秒窗口；投递意图只负责身份、内容冲突和
回执防重放，不是频率配额。已有明确未派发的 blocked 意图可按原身份恢复；accepted、
dispatching 和 unknown 不因此获得重发资格。平台实际拒绝仍按真实结果处理。
原 Presence 的实时连接在发送前断开时，原 Work 可按持久检查点短暂重试；
明确暂停、路由歧义和已进入 dispatching/unknown 的发送不因此获得重发资格。
共同内容、原路由和物理 parts 在首次接纳时一次冻结，父子回执沿同一原计划保存；重试不按新昵称、今日归属、运行参数或当前适配器重新布局。每个物理派发仍单独 claim/ACK；确认失败与结果未知分别报告，不把发送前拒绝误报为未知。
模型提供给 `send` 的文本在分条、回执准备、媒体生成、网关发送和账本写入之前统一净化；
内部历史事件前缀不会进入新的可见消息。既有 QQ 消息、原始账本、公共检查点和记忆不追溯改写。
可选 `<yuki-state>` 控制尾段同样在发送与最终正文净化时移除，格式错误不额外重试模型。
填写说明只在本轮运行配置开启 `conversation.semantic_participation_enabled` 时装配，关闭时尾段也不进入自报；
净化与开关无关（见[语义参与宿主](semantic-participation.md#配置与验证方式)）。
主 SELF 自报按实际 run、请求序号和响应 ID 保存；它不是别人行为的证据，也不允许工作者代报。
普通主轮的稀疏自报使用原真人入场冻结的讨论/对象及激活、请求顺序；不为保存意愿创建
Work 或假 initiative。`join/stay/quiet` 不必逐轮填写，没报不清空；quiet 只收起本单元自身
意愿，不解释成用户全群停止、取消已有任务或拒绝后续新问题。旧响应不得按较晚到达时间覆盖新意愿。派生保存失败不改变
已确认发送，不重跑模型、不重发或退还预算。
已有真人焦点的 Jev 请求可附带合法局部 engage 与 SELF 整体意愿，分别限定单元与 scope，作为 Yuki 自身意愿解释，
不等同真人停止、邀请或授权，也不为补状态增加 Main 或 Jev 请求。较新 quiet 清理已经覆盖的旧续聊复核待办，保留原在途观察与后到的新邀请。
请求取出时冻结状态，在途更新不改写原请求或拒绝旧结果。
普通快接沿原 admission 归属，后台稀疏复核不作为同步接纳门槛；不借同一 activation 的其他来源自证关系，自身 stay 或晚到发送不推翻较新的语义纠正。
移除控制尾段后，普通轮的空正文及内部 `NO_REPLY` 都按原沉默通路结束，不补答、不外发。
真实发送效果保持原 Space/person 投递目标，讨论关联只使用原持久入场/source；来源失效或
绑定缺失就保持未知，不能从后来当前话题补造。查询和反馈沿原主执行链，不增加逐轮审核模型。

定时定义只要求完整 goal 和 trigger，name 是可选显示标签。具体收件人、渠道、内容和通知约定
属于同一完整 goal，不另设 constraints、delivery、固定 version 或 task 级 timezone。
after/interval 认相对秒数，once 必须包含 UTC offset，daily/weekly 的有效时区固化在 trigger 中。
固定文字提醒也作为完整要求到点激活同一个 Main；没有静态直送、Compiler、专属能力
注册表、steps、模板、save_as 或外层步骤解释器。原目标 Conversation、scope、generation
及 run ID 构成本次真实来源，不生成真人 Inbound。群和私聊都复用共同历史准备；不再有
scene/include_memories/history_limit/context_profile 读取预设或 creator_private 旁路。
长期记忆除常驻记忆段外沿共同检索工具按需读取；定时任务的常驻记忆段按它所在的会话渲染。

已有 claim_due → 唯一到期槽 create_run → 共同 Main → 原回执/finish_run 安排链保持。
到期扫描按 `(next_run_at, id)` 用 SQL keyset 读取 128 条候选页，每页在原 writer 核验、
领取并提交后即逐项交给现有并发执行器，不先累积整轮定义或等待前页执行结束。
竞争使某页没有成功领取项时仍扫描下一页；租约起点认实际取得 writer 后的时间。
所在 Conversation 的 Work 租约仍有效时不领取（`acquire` 本就会拒绝），这次发生保持到期，
租约结束后的下一轮扫描再领取，不在等待期间每轮领取又释放。
到点首次激活使用原版本保存的 hash；同一次发生重扫或重启不购买第二份模型/工具执行，
不同日期保留不同 run、私有执行身份和效果。时间扫描只负责安排，WorkScheduler 负责
实际 Work 的等待和恢复，暂停或取消未来安排不停止已经接纳的 Work。暂停期间最后一次发生
成功即 completed，resume 不重跑；预检受阻（blocked）的发生未执行，不计入 max_runs。

定时入口不强制 Host accept，也不为工具、沙箱或环境增加先登记 Work 的门槛。
真正需要持久工作时由 Main 用 `manage_task(action=start)` 接纳；已接纳工作按原 Work ID、私有
检查点、真实预算和效果回执接续。模型最终文字只作内部结束，QQ 可见内容必须显式发送。
首次到期正文是接纳版本的完整 goal，不再给模型一份自动化配置 JSON。
已有 Work 的当前目标认 Work.goal，复用当前运行状态投影；原安排以 version/run 引用溯源，
不再插入第二份原 goal。源 Conversation 保留上下文和真实授权，实际投递统一使用 send 的真实
target/binding，省略 target 仍是当前源会话；明确指定其他人的入口时使用已查明的稳定目标。
内部任务和提醒共用同一 Main，不裁剪工具、不强制发送，也不禁止合法安排独立后续事项。

### 结束决定与结算

普通用户消息没有当前 Work 时，模型可用 `send(end_turn=true)` 明确本轮到此结束。
意图随原调用保留，发送服务只收到实际消息参数。执行证据在整次投递已确认成功时才投影结束标记。
[主循环](../../src/yuki/services/turn_execution.py)按原顺序执行、配对并记录结果，整批调用均带标记时
直接以空内部结果退出，保留本次模型计量和原生结果。省略、进度、混合批次、部分送达或未知均沿原循环。
公开历史只取原已确认事件。已接纳 Work 的推进仍由任务控制决定，临时回复不能完成原任务。
如已知要等待的运行，可在同一响应先汇报再登记等待。需要问题回执时仍先取得该事件。

`manage_task(action=finish)` 可附内部 `result`。主任务和工作者在 `checkpoint_json.accepted_control` 记录
本次决定，finish 对应 complete。等待决定与原绑定同事务保存，根任务的单项消息观察和指定问题均记为
need_input，其他组合记为 wait。状态含义见[等待条件与唤醒](#等待条件与唤醒)。普通结束、
wait 与交接只登记决定，同一份原响应中仍获准的调用按原顺序收拢；不要求模型把控制放在最后，也不因普通结束提案裁剪工具。原批次和配对保存后，本次 activation 沿共同出口结束，不再请求后续模型。结算 writer 仅复核真实新授权输入、模型还没看过的子项结果及必须等待的所属执行，等待期间保留结束决定（`waiting_external/work_owned_execution_pending`）。未归档的本地工作者仍在排队、延迟重试或运行时，即使暂时拿不到租约，所属父项也要等它。显式暂停的子树、单独等待信号的工作者以及仅观察的记录不占这个条件。所属命令结束、工作者离开可执行状态或管理者暂停、取消子树时，同一 writer 重新排队需要结算的祖先。终态子项还有结果未发布时继续等到发布。真正提交 completed 时才把 result 原子转存为 `sync_result`。结束决定早于还没看过的子项结果，因此提交 completed 前若有这样的结果，就撤回决定，带着结果再请求模型一轮，看过后仍结束则照常提交。只有子项自己交回的 completed、failed 或 cancelled 算结果；等待、暂停、父项自己的取消和命令完成通知都不算，已由另一个 Work 续接的子项归续接方。caller 与子任务通知只读已提交行。fail/cancel 的 `text` 和 note 是可选资料，不作为结束审批。
独立命令可在同批逐项受理，各自用 `wait_for_result=false` 省去受理后的首次等待。依赖结果的操作仍按各自的原运行回执决定。该选项与任务结束策略独立。

命令在首次登记时确定 Work 完成是否依赖进程退出，Yuki 环境和本人电脑相同。普通命令默认等退出，`tty=true` 默认保留交互终端。`run_command(on_finish=wait|keep|close)` 可显式选择。keep 和 close 在原运行的 `progress_json.terminal_on_finish` 留下选择，所属 Work 与祖先收尾时不再等这项退出。close 由原命令对账在所属 Work 已提交 completed 后执行，keep 仍能按原 ID 读写。终端仍归原 Work，显式 `wait`、未决定完成时的交接、原生委派与无标记旧执行沿原规则。选择只留在 Bot，不发给 Manager 或 Connector；本人电脑离线时，close 在它重新连上后送达。晚到的真实终态只更新原调用步骤，不改已交付结果或重开 Work。

合法无工具 final（包括空正文）按[插话归属](#直接请求与插话归属)确定结束范围。属于原请求时沿用 finish 的结算路径。正文供内部结果，QQ 仍须显式发送。旧 unknown、暂停子目标、产物标签与其他辅助通知不否决业务完成，查询仍保存实际失败和未知事实。
原 wait 绑定仍 active 时，普通结算保留其 accepted_control；无新业务或匹配信号的辅助
激活沿原等待收拢，不重购模型或改原截止时间。原 wait 在结算前兑现时，writer 认同一
wait ID 的 delivered/expired 及尚待处理的原 signal，将 Work 续回 queued，避免用旧等待
覆盖已经到达的信号。合法新输入仍可退休原决定；显式新 wait 在同一事务中取消原 active
绑定并登记新绑定，保旧取消事实，同 call key 不续期，已兑现的旧 wait 不复活。
主任务需要本人补充或别人答复时，先用 `send` 交付问题，再用 `wait` 的 `question_event_id` 指定已送达问题的内部事件 ID。
`wait(for=[{"message": true}])` 用于观察会话下一条消息。子任务用 `message_task(ask=true, text=问题)` 通过父子通信提问并等待父任务回答（状态 waiting_parent），无需再单独提问。
恢复先读 accepted_control，配齐原调用后由同一 writer 收尾，没有未读的子项结果就不再购买模型确认完成；没有持久响应的丢进程请求不自动重购，明确的恢复要求才沿新链继续。真实输入和目标修改沿原边界接续。
准备上下文时按当前 Work 选择原协议。没有 Work 时跳过恢复合同计算，单独核对部署合同仍可按原声明计算。
已有 Work 在首项调用前保存完整响应与待配对清单，即使首项是 `get_tasks`。新 Work 在接纳时一并发布这份清单，纯查询不创建 Work。控制调用依次观察 revision，业务分段和中断恢复沿用原清单，配齐后再推进检查点。
已有 Work 的控制调用使用原 InvocationService 的 T1/T2/T3 保存调用与回执，不扣业务工具预算。原响应中明确未派发的尾部沿原调用键接续；已派发未知调用、旧未执行终结回执不因升级取得重派资格。合同变更在合法新链应用，旧已付请求、公共历史和固定前缀原件保持不变。

Work.state 的写入由 `runtime/work_repository.py` 的 `move_work` 构造（例外见本节末），
`rg -n "move_work\(" src` 列出这些 writer。每次写入都把 revision 加一并更新 updated；各 writer 保留自己的租约、CAS 和
允许离开的状态等条件。持本次 activation 租约的结算走 `commit_state`，它把一组结算规则放在
同一次写入里：晚到业务输入推迟终结、未读的子项结果和所属执行推迟完成、等待兑现续回 queued、accepted_control
清理与 sync_result 转存、failed/cancelled 撤销所属执行、子 Work 结束后通知父 Work。其他 writer
不持该租约，按各自的事实写入，不套用这组规则：

- 管理：`manage_work`、子树撤权 `stop_owned_execution`，以及插件后台 Job 结束时关闭原 Work。撤权只跟随取消和明确的 fail；运行时异常造成的失败见[自身故障不收回委派](persistent-subagents.md#自身故障不收回委派)。
- 唤醒：辅助通知（`deliver_notices`）与外部执行回调共用 `wake_unwaited`，把没有 active wait 的
  `waiting_external` Work 入队。等待兑现、原生请求、输入准备与丢弃、`resettle_deferred`、
  父子业务消息和显式 resume 各有入口。
- 原生执行者：委派与观察记录按原生事实确定性结算（`Delegations`、接续回合、`manage_external`）。

只改 checkpoint、计数、parent、归档清空或只改 reason 的写入直接用 `update(work)`，不推进 revision。
不经 `move_work` 写 state 的例外：工作者取得租约（`SubagentRepository.acquire`）时置 running
或按过时 generation 取消，这两处不推进 revision。

0110 一次升级将有真实高层要求的旧定义发布为干净 Main 任务，固定提醒原文和目标完整
保留。不能恢复真实目标的多步骤、插件或模板定义停止未来安排并作为原件存档。
原 run/version/raw/hash、私有检查点、历史步骤审计和已发生回执不变；旧 Main/Work
沿原来源接续，未完成的外层 DSL 不再解释。原 hash 直接读取保存值，不由新 schema 重算。
旧 cursor 与第二预算表仅为私有历史记录，不再写入或参与新执行。

Social 回执来源键保留旧键；较长的完整内部身份沿共同 SHA256 映射。写入、查找和
回执核对使用同一映射，不截断原执行 ID，不以另一项 Schedule 的来源合并私有执行。

自动化意图和自然语言时间由主 Agent 根据真实请求与上下文解释；歧义由 Agent 澄清。
后端不使用关键词或正则判断是否应创建任务、不重新解析原话中的时间，也不按成功措辞拦截正文。
后端继续校验结构化 trigger、时区、当前主体权限、目标来源及幂等；Agent 以持久化回执和真实 ID 报告结果。
`get_schedules` 不给 `id` 时提供不按当前发言人过滤的全局安全简表，列出全部生命周期状态，
并返回创建者的稳定身份。未命名任务用中性 ID 标签，不从私有 goal 生成标题。
`get_schedules(id=…)` 与 `history=true` 按原创建者或当前超管资格返回完整定义、原版本和发生结果。
同一授权规则的拒绝按实际请求说明：读取详情或历史被拒时只说明完整定义与运行记录不开放、摘要仍可读，
不称为修改，也不带出定义或结果；修改被拒时说明未改动任何安排（#885）。
读取目录不授予私有正文读取或修改权限，
更新、暂停、恢复、取消、立即运行和执行历史按真实 actor 授权：普通用户只能管理自己的任务，
超级管理员可以管理全部任务。管理员更新不改变 canonical 创建者，后续执行仍按原创建者的当前权限
重新核验，不能借一次管理操作永久提升任务权限。当前群自动化目录不再常驻注入；需要时按需调用原工具核实。

### Yuki 主动发起的私聊（看门狗）

`TurnOrigin.PROACTIVE_PRIVATE` 是 Yuki 自己开口的私聊来源，由只读看门狗登记
（[任务书](../history/2026-11/Yuki-看门狗与主动私聊任务书-2026-11-20.md)），分两种：`watchdog` 把全部问题告诉超管，
`own_tasks` 把本人发起、因运行时异常停住的任务告诉本人。`ProactivePrivateTurns`
（`services/proactive_turns.py`）对一条 `proactive_turns` 回合：复核收件人仍有资格（前者须是超管，后者须仍启用），只用该人物
已设置的 `person_active_routes`（不自动建立路由；缺失、暂停或连接不可用时回合保持 pending、
不调模型），经 `conversation_for_binding` 找到该入口的私聊会话，在会话空闲时
（`background_turn` 取得令牌并持会话锁；忙则下次再试）调用共同的 `generate_origin_turn`。
主体是 SELF（`proactive_turn_id` 锚定，无 group、无借用的人物或事件），`ConversationTurnSnapshot`
以 `proactive_turn_id` 为第四种锚点。真人输入使主动轮的会话令牌过期。下一次请求模型、调用工具或发起发送前，主动轮让出会话。已经受理的发送仍按这个主动轮的 Social 回执结算。来源资料只经
`activation_context` 进入本轮 `<runtime_context>`，不建账本事件、不进公共历史；资料末尾带与普通聊天相同的
`reply_hint`，看门狗的本轮指令也写明用 `send` 告诉对方，每次尝试（含重试）的首个请求都带。Yuki 用 `send`
发出的消息是普通出站事件，`origin='proactive_private'`，历史渲染标为“主动消息｜Yuki 主动发起”。

只汇报：这个来源不绑定 WorkControl（`MainAgentTurnService.run` 对它不走持久调用接纳），
所以 `get_tasks/manage_task/start_subtask/message_task/wait` 都返回 `work_control_unavailable`；
Host 自动接纳只对 `user_message`。目录工具在 `MainAgentBackend.execute_call` 按实际参数的
风险判断，除 `send` 外凡非只读调用一律 `report_only_source`、不执行；`send` 不能带 `target`（`permission_denied`），只发当前私聊，每次模型请求与发送前核回合仍在运行、会话人物仍属收件人人物族且收件人仍有资格。给超管的事实投影只含内部 ID、状态、原因／类别代码（自由文本记 `other`）、计数与时间，原生请求只给工具名。
`own_tasks` 的资料 `stopped_tasks` 在回合开始时从原 Work 读取，只有本人任务的目标或原话、停下的时间、在哪个聊天里、能否接着做，不给编号、代码和其他问题；
这一轮以 SELF 身份运行，读取范围不限于对方能看的内容，所以执行时只放行 `send`（`ToolRuntime.send_only`）。工具声明与系统提示不变。
管理动作只在主人随后的普通轮里以主人自己的授权执行。本回合不建 Work、不写协议检查点，
因此在协议存储满时仍能发出消息。失败回合由调用方在一个检查周期后重试一次；进程丢失时按
Social 回执结算。正常收尾和进程恢复都按每次 `send` 的原计划、父子段和回执分别记录完整、部分、未知或失败。独立完整成功的发送可证明已经告知。只有部分送达或仍有未知时保留 `unknown` 和各段证据，禁止整批重发。没有实际投递或全部拒绝的，按失败处理。路由解析只认路由设置的 Presence，失效时不改用同一 Binding 的其他 Presence。遗忘人物时一并删除其 `proactive_turns` 与 `watchdog_issues`。主动回合不写工具回执（Memory 证据只认触发事件、SELF initiative 或 SELF 定时执行三种来源，与没有触发事件的人物轮次相同）。

## 所有者与恢复

| 来源 | 恢复所有者 | 交付所有者 |
| --- | --- | --- |
| 用户消息 | WorkScheduler 选择，WorkResumer 恢复原 work/generation | Agent 显式 `send` |
| SELF 自主群聊（semantic） | Host 接纳记录 → WorkScheduler 选择、WorkResumer 恢复原 initiative/work/generation | Agent 显式 `send`；允许 `NO_REPLY` |
| 定时 Main 发生 | AutomationWorker 保存唯一 run；实际 Work/派生目标由 WorkScheduler 交给共同 Main 入口 | Agent 显式 `send`，原 Social 回执不重发 |
| 插件通知自主轮 | PluginBackgroundTurnWorker 保留原 job/event；尚存 Work 由 WorkScheduler 交回原 Host 入口 | Agent 显式 `send`；插件自己的通知 outbox 独立 |
| 真实 actor/source 的 SDK 主调用 | Host 持有正在运行的协程，后续由 WorkScheduler 选择并交回插件 Host 恢复；无消息来源保原 run/执行编号 | 原调用方查询结果 |
| 子 Agent | SubagentScheduler 选择，SubagentExecution 恢复原父子关系 | 父 Agent 根据真实子结果决定交付 |

调度器负责有界选择、时钟维护和循环生命周期；来源重建、权限复核、工具后端与发送
编排归应用服务。`WorkResumer` 通过显式依赖取得原来源和 Host 回调，不接收整个容器。
WorkScheduler 的监督任务拥有候选恢复循环和独立时间维护循环；后者每 2 秒调用
`deliver_due()`，是单进程唯一的 Work 时间驱动。候选恢复等待多段模型请求时，时间维护
仍能按原 Work 登记到期信号并入队。扫描异常记录 `wait_error_category` 后重试；任一循环
意外终止会记录错误并收拢另一循环，health 的 `running`、`wait_running` 显示停止状态。
关停取消监督任务并等待两个所属循环结束；二次关闭取消不打断正在进行的收拢，再释放
它们使用的依赖。
Host 同步主调用的持久接纳由 `DurableInvocations` 管理，沿原 invocation boundary 查询和
接纳 Work 后进入已准备的执行路径，不递归调用主入口，也不重置原身份、历史和预算。
接纳直接调用 `WorkControl.admit_goal`，不经 `manage_task` 工具；接纳失败按原异常抛出。
根 Work 激活按显式执行 ID，或按原来源键和触发事件索引取候选，只接纳同会话、同代次、开放、非子任务且来源范围相符的记录。原键优先，已交接者不隐式抢回原任务，交接目标不唯一时不猜测。前台准备时的角色与候选提示共用一次只读快照，取得租约后重新选取，派发与执行时按现行授权核验。

根 Work、自动化和子任务共用 `bind_work_activation` 的 ContextVar、续租、计量、恢复和
释放边界；来源核验和所属执行的结算仍使用各自原有合同。
整理来源能完整容纳时直接沿原完整来源处理；真实超容量才分页，分页让出执行机会，避免饿死心跳和消息处理。
父激活取消保留原取消原因。合法新 owner 接管失租激活时按原 journal 阶段恢复，不把 Deferred 协调包装当作业务失败；已派发却丢失响应仍不可自动重购。
`ActiveWorkBindings` 仅登记当前活跃的进程内控制器，供跨任务输入定位原 Work；
退出时按同一控制器身份移除。它不是授权来源，持久租约、generation 与原来源仍是执行围栏。
已经接纳的持久Work不再由临时聊天coordinator版本拒绝；普通群观察不使合法恢复失效。
来源、generation、原租约与取消事实继续沿原执行核验，同一ConversationEffectGate仍处理效果与重置。
尚未接纳Work的普通前台保留原聊天版本取消。

SDK 回调等待约 5 秒可返回 `work_id/state/pending`；等待不是模型正文。
`agent.result(work_id)` 不依赖已经退出的 ContextVar，但核对插件所有权、批准版本、权限和 generation。
等待原因随结果返回；`agent.resume(work_id, text, request_id=...)` 将补充资料追加到原工作。
相同 request_id 重放幂等，不同内容冲突；不新建 work，不重置历史或预算。
接纳前超时取消准备，接纳后回调退出不取消 Host 工作。`return_to_caller` 的原同步结果
保留供调用方读取，不按七天期限回收；查询不重新执行模型或工具。
插件停止时取消进程内任务，保留已接纳工作和回执；失效授权不得继续执行或自行发送。
SDK 主调用使用 Host 原 actor/source，不要求真人事件；SELF 保自身主体和原 run，定时来源保原到期执行。
相同来源及参数读取原 Work 和保存结果；不同实际来源的独立调用隔离原协议上下文。
SDK 先沿原 durable 来源取得实际 Work 租约，再准备上下文和请求；新根激活在会话锁空闲时持锁覆盖整次激活，同 Conversation 会话锁或执行租约已占用时立即报告 `conversation_activation_busy`，不排队等待（调用方可能正是持锁的 Main）。
不同真实来源和 Conversation 的独立调用是独立根，不声称继承另一根的预算，也不重置原 Work。
嵌套的独立 agent_sessions 保留自己的提示词和完整历史，不按固定 120000 字符截取历史或
24000 字符截取结果；每次模型尝试仍计入发起工作的预算，完整请求沿原 Runner/执行器容量
核验。初始输入没有可容纳的合法切点时仍报告真实容量错误。

### 根工作唤醒与精确恢复

[WorkSession.restore](../../src/yuki/runtime/work_session.py) 从原 journal 核对执行身份、预算、调用和回执；未决协议保持原签名和配对。
已配对的根 Work 在原响应的调用都按原回执配对后，正常唤醒由 `rebase_business` 开新链。原生 continuation 的存在不影响选择。子 Work、未结清调用与 Provider 暂停重放继续走各自的精确恢复路径。合同切换和失去原请求的恢复按原规则重建。

**同一公共历史可以服务多条私有路径。** 闲聊使用当前会话的完整获准公共组合。根 Work 用本次公共组合和当前获准的私有事实生成请求。静态部分相同，公共消息保持原序。Host 可以在相邻公共消息之间放入该根的稳定材料。触发消息和本轮追加输入仍在最后。

- 现有私有 journal 中的 `progress.wake_layout` 只记录上次各稳定块在公共消息之间的位置和公共消息数，块数不超过已结算窗口加三。每次重组先从当前可见事实重新生成全部内容，再沿该根上次请求的稳定块逐项比对：公共消息由 `select` 按下标顺序比对；工作材料、检查点和笔记按种类比对全文；回执按 `effect_key` 找到当前行，再比对含 `updated` 的整行。逐项相同的最长前缀保持原次序，第一处不同之后全部按下述规则重排。满窗挤出最旧回执后，旧回执块逐项相同的开头几行仍属这个前缀：截短的块留在原位并计入沿用部分，比对到此为止。旧消息只用于比较，不能补回当前缺失的内容，内容摘要也不承担事实身份。没有可匹配的旧头时，完整公共历史在前。
- 例如，A 的上次请求以公共 H、工作材料 A、回执 a 开始。B 独立续跑，随后发生短闲聊 X。回到 A 可排列为 H、A、a、X、新回执 b。再来闲聊 Y，可继续追加 Y 和回执 c，保留 X 原位。若新公共部分更长、私有材料已变或两者估值相同，优先共享完整公共头，私有块按没有旧前缀时的规则重排，不保留旧的相对次序。各次唤醒只用该根的位置记录，无需读 B 的私有材料。详见[选择方法和对照](../history/2026-12/Yuki-多Work唤醒上下文装配任务书-2026-12-17.md)。
- 私有材料按有效期分块：`work_current_material` 带 `work_id`、原要求和说明；`work_checkpoint.task_material` 紧随其后；笔记放在已结算回执之后的 `work_judgment.context_note`。原始请求已在公共历史里时，`original_request` 为空。笔记按当前读取权限投影为 `context_note` 或 null。可见时 `context_note.saved_at` 取该版实际写入时间，精确到秒，`task_material.execution_checkpoint_input_prepared_at` 取私有整理输入的准备时间。没有时间来源的旧数据不补值。二者反映当时的判断，实际回执和后续更正仍独立可见。引用可定位关联对象，原文或当时版本可能已不可取。
- 本项和后代的最近 32 条执行回执与全部未决回执在同一 SQLite 读快照中取并集，按 `effect_key` 去重，总数可超过 32。每条回执带该行的 `created`（登记执行的时间）和 `updated`（最后一次更新的时间），与 `saved_at` 同一格式，只取 effects 行的实际值，不用窗口排名或模型首见次序代替。已结算项分在一个或多个 `work_receipts` 块中，排列先后不表示时间：沿用上次仍逐项相同的前缀，其余按 `updated`、`effect_key` 从新到旧排列，`updated` 最新的两条放在其后，较早的在前。各块合起来恰为当前已结算窗口，不增不减。窗口之外的详情仍按 `get_tasks`、`run_id` 和权限另查。
- 稳定部分之后保留必要媒体与 `work_unobserved_tool_round`。允许沿用原观察时，后者带最近尚未观察的工具调用和配对结果。原参数可能包含写入失败的笔记，写入是否成功看回执。同一轮在重组后仍可能未读。
- `work_live` 按需携带全部未决 `execution_evidence`、还没看过的前台插话、前台转交的 `handover` 和 `subtasks`。`subtasks` 先按创建顺序列出整棵子树中未结束的子项，再列最近结束的五个，没有时省略。每行有 `id`、装配时的 `state`、目标开头 80 字，委派另有可直接用于 `executor.agent` 的 `agent`（被授权人看到的是授权 ID）和名称 `agent_label`。更早结束的和最新进展用 `get_tasks` 查询。见[子任务事实用例](../../tests/integration/test_subtask_facts_e2e.py)。启动子项的回执不强设未决，外部委派沿真实 `dispatch.pending`。运行现场 `runtime_context` 随后给出当前时间、活动 Work ID 和当前目标，消息 Work 的唤醒末尾再带 `reply_hint`。

旧 opaque、签名、思考、创建时聊天和更早各轮工具往返不搬入新链，当前 journal 按差额释放引用。
`chain_links` 记 `business_resume`。同一激活后续请求的观察边界不再重复补入已装配的新聊天。
越线时按逻辑公共投影与实际排列核对公共压缩 P 的资格（#746），P 只读取公共部分；P 之后的下一请求仍高于触发值就不买 P，轮到 E，E 也降不到触发值以下则不买摘要（见[会话 Compact](conversation-compact.md)）。
[五种协议下的装配核对](../history/experiments/agent-os-2026-12-15/visibility.md)记录了实验基线，读取权限以本页现行规则为准。

准备阶段（`select_protocol_recovery`）与 `WorkSession.restore` 在合同兼容且来源有效时用同一条件，只有 Provider 暂停重放、
子 Work 与尚未结清的原调用（无回执或确定未派发）选择精确恢复。

精确恢复保持原私有前缀、签名和工具配对，尚未执行的调用先按原回执续跑。
根 Work 在下一次真实模型派发前，经公共观察边界把原链未见过的新聊天补在末尾。可回收投影缺失时按原会话重建。
Work 只增加本次实际交给模型的事件依赖。未获历史授权的插件和子 Work 不装载公共观察边界。

其他换链原因包括[恢复合同](../../src/yuki/services/agent_runner.py)变化（上下文布局、INVARIANT 技术规则、
固定工具声明与 manifest revision、web 设置、Profile revision）、根 Work 来源修订变化且无法再证明原依赖、
公共或执行压缩；已派发的响应未持久化（journal 停在 `dispatched`）且有待处理的业务输入（`lost_response`，
原请求不重购；没有新输入时仍报 `work_response_not_persisted`）。明确的恢复就是新的业务输入：
`manage_task(resume)` 不带原话、管理入口的恢复和父项不带要求地恢复子任务，都在排队的同一事务里给停在
`dispatched` 的 Work 记一条“收到恢复要求”，任务沿新链只发一次新请求，预算不重置；重复恢复不再增加请求。
没有人要求时不恢复、不重购。这条只管进程被强杀和供应商结果未知。
Yuki 自己取消的请求（被新消息打断、正常停机）在 `recover_failure` 的同一事务里把 `dispatched` 收回
`paired`，原 Work 从同一边界重新请求一次，已发生的两次请求都计入预算；被取消的是整理请求时，
恢复到它保存的原文。插件后台回合的首次运行可被新消息打断，恢复后的运行不再打断，
新消息最多等它的一次请求。本人停止的 Work 已是终态，不会回来。新链保原 Work ID、预算和回执，
`chain_links` 记录 from／to／reason；合同变化与 `lost_response` 的新链带入原 Work 的私有执行检查点
（`task_material`）与跨链搜索观察，来源守卫失败时二者都不带入。合同或来源变化时，
旧链未配对的调用按原 effect key 只读对账，不重发。来源守卫与隐私清退仍按原依赖和隐私代次使旧来源失效，
精确恢复不绕过它们。普通 unknown 仅约束原效果，不阻止续跑。
本轮已经接纳的精确恢复继续使用其原 read set；下一次激活重新按原回执选择恢复方式。
退役工具合同及冻结最终发送计划只在离线升级保留原件，运行时不再提供旧计划执行或导入命令。
公共历史的冻结与采用见[会话 Compact](conversation-compact.md)；
该轮本地验证、合并及上线证据见[实施交付记录](../operations/work-context-delivery-2026-10-03.md)。
结果由调用方取得不代表 QQ 已发送；只有实际网关回执可以确认发送。

Journal 保留 dispatched、response、paired 的独立持久边界。Host 首次接纳业务工具时，原响应、已付请求和
新 Work 在同一事务内提交。执行紧接的首段调用直接沿用本次提交。跨控制调用后的尾段、只读控制产生的新结果键
和后续模型响应仍按当时的实际状态保存。接纳成功不代替执行时核验或预算扣取。见[含中断恢复的首次接纳](../../tests/integration/test_execution_continuity_e2e.py)
和[多轮检查点对照](../../tests/integration/test_work_response_checkpoint_e2e.py)。

每条转录只记录本链协议检查点的位置，原件仍在原条目中。追加结果时直接定位最近检查点，
压缩截取前缀时只保留范围内的位置。恢复同一份 manifest 时，在数据库读连接释放后由一个线程任务
逐文件核验并解码，重复引用同一文件的位置各有独立值。下次恢复重新按当前来源和文件读取。
并发工具各自准备和发布本次回执的媒体，沿用同一目录的 GC 锁和各自读取的容量配置。
未提交的兄弟调用不占用此回执的引用和容量。

在原协议锁内核验文件，使用同一读快照准备旧 journal、待接入媒体与本 Work 已持有的协议引用。
发布时仍核原租约、来源和代次。保存只批量插入缺少的对象与 blob。
协议对象在 writer 插入时取得发布时间，按实际新增字节计量。同批复用的旧对象单独刷新时间并撤销
旧删除标记。已无权保留引用的工作只登记新对象供 GC 回收。当前 Work 的 refs 按引用差额增删。
manifest 的 `held` 列出它读取的协议对象（transcript 项、
continuation、pending、metadata、模型观察；压缩未完成时另含压缩前链所持对象），上一版持有而
新版不再持有的对象释放引用，GC 宽限期后回收，占用随当前链而非唤醒次数累计（#766）。媒体 blob、
效果回执对象、pending/staged 输入媒体及离线割接保留的旧 journal 所读对象不按差额释放，保留到 Work
结束、归档或隐私删除；`held` 出现前保存的 manifest 按其字段推出同一集合。
其他 Work 的引用不被当前保存回收。恢复仍按原 call、response、预算和执行回执，不因减少媒体
写放大而跳过请求意图、实际响应或成对工具结果的记录。

### 输入发布与恢复

新真人 keeper 入账后先尝试原 Work/wait；正 input ID、有效部分匹配 0 和未匹配 None
保持不同含义。原输入不要求先通过新接话资格，不以去抖窗口延迟已有工作的输入。
普通接纳与等待观察共用内部事件。一次普通请求可被多个工作同时观察，每项明确指向的答复、暂停或追加仍归各自目标。普通接纳在提交时复验原接手、来源与重放，观察本身不领取普通请求，不为普通聊天补建任务。
conversation 信号用实际触发该发布的内部事件 ID；全部 matched 引用仍保留在原 wait 条件中。
已在当前聊天展示的 anchor 不吞掉信号，consumer 仍带 wait_id、reason、conditions 与获准正文。
平台私聊和群内直接请求命中普通消息观察时，观察者只获得触发事实，不因订阅取得该请求或再次领取正文。
直接请求仍按原入口处理，明确引用已送达问题的回复按问题归属处理。App 和 ACP 未引用的输入见[等待条件](#等待条件与唤醒)。纯旁听不额外发起用户轮次。
匹配到 conversation 等待时，在 reader 之外完成原语音转写和记忆入队，再准备接纳来源；
原 writer 复核等待、身份和代次后才发布 ready/admission/wake。部分匹配也先保留转写，
后到信号沿原事件读取真实语音正文。开放群聊逐条准备原语音和记忆，只合并新 Main 机会，
不把前条语音的准备交给最终候选。未直接呼叫的开放群消息若只有语音且全部识别失败，
保留原事件和内部失败类别，不因此公开报错。直接请求仍沿原入口反馈。要求提及的群中，
未匹配且无接话资格的消息不额外调用 ASR。

Work 发现首个 pending 输入尚未准备完时，立即按原 `WorkInputsPreparing` 退出本轮，
沿原 ending/reason 传递 `work_input_preparing`，由既有结算提交 `waiting_external` 并释放 activation。
准备提交按原输入 ID、Work 和 canonical generation 核验所有权，原输入的图像使用既有
媒体 blob/引用持久化；即使旧 activation 已退出或进程重启，也能恢复。准备完成与结算
在同一 SQLite writer 边界串行核验首个输入：先准备或先结算均续原 Work 入队；后面的
ready 输入不能越过未准备的首项。已准备或消费的输入重试只确认原记录，不覆盖内容或预算。
原 Work 已先结算（终态）或 canonical generation 已变时，准备在同一 writer 拒绝发布并直接清退
这条未发布输入（`cancelled`，不改原 Work、admission 或事件）；live 调用方另走新 Main，repair
不再重试。Work 结算后、activation 释放租约前到达的同人消息会在内存绑定上暂存为这类输入。
真人 live/repair 共用原 publisher，将 ready、ordinary admission 和原 Work 入队提交在同一事务。
repair 在 reader 准备来源，只有原 prepare_owner 证明属于先前进程的未发布输入才可接手；
不因当前准备超过固定秒数抢占。缺失或真实失效来源清退原未发布输入；清退与停放反序也由
原 writer 读取实际 mailbox，不保留已经清退的 preparing 等待。原 complete/fail 决定在准备
期间保留；同一 fulfilled wait 的旧结束决定沿原 wait_id 撤下，接续原预算，不重注册或重发。

上下文准备与 compact 的模型请求在 effect gate 外执行。gate 内只复核 turn snapshot、
read version 或原 Work source guard 并提交 projection；reset/privacy 不等待模型占用 writer。
`ContextAssembler` 在同一 reader 内选择公共检查点、有效投影、来源版本与高水位 H，
热准备只加载新增原文和真实未接纳洞；显式 raw-history reader 仍返回完整获准后缀。
Main 先选择实际投影与最终 context，再 compose 一次；同一公共投影 owner 贯穿读取与发布。
恢复与无公共投影的入口仍使用各自实际 context，本轮 short_state、插件资料不进入公共段。
当前公共表示由 `prompt_projections` 头与 `prompt_projection_chunks` 的当前 epoch 有序块持有，
这是唯一的冻结存储（0133 删除旧 head blob 列，0171 删除 `model_context_selections`）。原头
CAS 只追加新不可变块，未派发候选不提升前缀；冻结集为空或无前序投影时直接从事件纯渲染重建。
失效、reset、事件删除、更换 epoch 及容量回收沿原 canonical 来源清退当前块，摘要与原执行/
付费/发送回执保留。
轻量原分组、显示引用与精确洞索引归原 repository，同 view/LRU/字节预算回收，不保存正文副本。
候选固定捕获头、H、引用序号和洞；其他读取或提交不能改写旧候选。旧 current 剔除造成的真实
分组传播按受影响范围处理，不截断原事件；内存淘汰或真实失效时按数据库原件冷重建。
热 ID 追加为持久 AVL 的 `O(Δ log E)`，冷索引为 `O(E log E)`；最终请求展开与编码仍须线性
输出完整内容。准备继续位于原前台流程，不在入站时异步预装配。
`prepare_context` 先核原 journal 是否需要保留未决私有协议；合法 exact 恢复使用原签名与配对，
业务恢复使用当前公共历史和原任务材料，不再创建公共摘要等待或 extractive fallback。

普通聊天先只读检查同一内部 source key、actor 与交接边界是否有可选 Work；没有候选时
上下文准备不领取再释放空租约。只读结果仅用于安排准备，正式激活仍重新读取候选、
取得租约并执行原来源与状态核验，准备期间新增、取消或改向的 Work 不复用旧预检授权。
运行中的普通 Main 可在原业务续请求接纳已分类的普通补充：复用原音频、引用与媒体准备，
仅对最终请求确实保留的输入，将其 ordinary admission 与公共 projection 同事务提交。
准备期间的重读只刷新首批选中事件，不扩收后来到达的输入或越过它推进观察水位。
容量整理后按各候选实际保留的材料选择；一个候选被替换不连带否决另一个完整候选。
补充沿原 activation，保各事件的真实作者、Presence 和 binding；原 ToolActor、Memory、
预算与效果回执不改绑。准备材料留在业务私有尾部，纯文本沿原公开片段，不重复注入。
普通参与资格在选择补充前判定；同 Main 已选择输入的发布不再复查后到的 K、quiet 或语义纠正。
这些反馈收起后续选择和新 activation，不能通过否决已选择补充连带结束原 Main；真实来源与授权仍按原边界处理。
排队入口读同一 admission，不再为已接纳事件新开 Main；仅观察、晚就绪或被 compact
替换掉的输入保留原合法机会。历史曝光和公共/私有 compact 请求不取得 ordinary 归属，
接纳也不证明已经回复；空 final、NO_REPLY、取消或失败均不授予重放资格。
Compact 已公开同一投影后，业务接纳仍在原 writer 核验来源、隐私和投影版本，只跳过重复写入。
接纳后的派生参与反馈保存失败保留错误记录，不阻断业务请求；真实取消和接纳失败仍传播。
关闭 Work 运行时仍核验原公共来源及已采用补充，不创建 Work 或空租约。新输入的
ASR 使公共投影失效时，只有原来源核验仍有效才用原冻结字节追加新材料并重建投影
epoch；模型原请求链不变。公共检查点不覆盖这条新输入，保留原摘要与覆盖点（只有覆盖范围内的来源
变化才退役检查点，见[会话 Compact](conversation-compact.md)）。准备期间正文、附件或身份变化，不给旧载荷换新来源。
已占用或过时代际的作用域领取、失效租约的续期和释放可只读拒绝；真实变更仍使用原
writer 与执行时的 owner/fence/generation/期限条件，不以锁外读取代替 CAS。

Work 来源（`runtime_work.source_json`）只有 `runtime/work_source.py` 的判别联合一种形状：
普通消息、SELF、自动化、插件后台回合、插件主调用、迁移 0060 停用的旧入口，以及七天工作者归档
释放后存下的空对象 `{}`（已释放来源：不指名任何人，不授权，也不恢复）。入口按类型写入，
读者在读取原行处解析一次，之后只按字段使用；未知 owner/origin 或已知字段类型不符是解析错误，
该 Work 不被激活或恢复，原行保持不变。旧行的退役键原样读出、原样写回。外部 Agent 操作、
沙盒任务与表情意图各自保存的来源是另一份记录，不属于此形状。外部 Agent 操作在激活内由该 Work
记录的 Person 行事，Work 未记录时才用调用方给出的 Person（SELF 两者都没有）；激活外由调用方
显式给出 Person。操作记录的调用方事实（如回答渠道）只作溯源，不参与授权。

未决私有协议恢复在公共历史准备前核原 journal、固定合同和持久来源依赖；合法时复用原
协议，不准备最终不会派发的新公共窗口。已配对的根 Work 按上文以当前公共组合 `rebase_business`，
最近一次私有 compact 检查点仍归原 Work，随 Work 材料进入新链。整理在完整往返边界建立新链，来源冲突不重购已付响应。
新 Work source guard 使用 codec 3：普通事件来源按实际 owner、输入、版本和引用核验，
不绑定无关的诊断 privacy counter；存在 observation 依赖时仍核原隐私依赖。
旧 codec 2 继续按原完整指纹和原计数围栏读取，不原地升级或用当前上下文重新认证。
旧已付来源无法证明有效时保留原 Work、journal、预算和回执，沿原恢复失败处理；
不得借此重新购买响应、重派 unknown 调用或重发已提交效果。
Work 输入准备恢复使用 pending 且 ready 为 false 的部分索引发现有界候选；空轮询
不读取已消费或取消输入的历史页，也不申请 writer。准备 owner 不同或超过原 120 秒
时限的判定不变，unknown owner 的 SQL NULL 语义不变；取得 writer 后按原 ID、
state、ready、owner 和时限复核，保留原输入、Work 与累计预算。

Protocol GC 分 deleting 恢复与普通过期两个索引分支，每支直接沿 `(deleting, prepared_at)`
索引选出最旧一页无拥有者的对象（不翻读仍被引用的行，不在内存保存扫描位置，重启后照常命中），
宽限期 `GC_GRACE_SECONDS`（24 小时）内的对象不删；有回收则下一 tick 继续，否则回到 600 秒周期。
短 writer 重新核对原 metadata、期限和无拥有者条件并提交 deleting 屏障；文件锁只保护
实际文件查证/删除，释放后批量确认仍 deleting 且无拥有者的 metadata。GC 不持 writer
等待文件锁；publication 保留文件核验至原 journal/ref 提交的保护。同内容对象的新引用在
原 writer 撤销旧删除标记；GC 取得文件锁后重新读取删除资格，避免删除已复用的对象。
文件线程在调用方取消后须真正收尾才释放原保护。普通不可变检查点条目复用随原记录
生命周期释放的弱引用 digest/size 元数据。同文消息各自保留缓存断点和聊天片段范围。
opaque 与会改变媒体外置的条目仍按原协议准备。

同一 ProtocolStore 只保留上次清单中 Host 模型观察的独立快照、摘要与大小。位置和完整内容
一致的观察可复用引用，工具配对追加的结果和换链后的变化逐项重新编码。工具输出的文字
和媒体分别沿原路径保存。每次检查点读取当前的协议存储容量配置。复用仍须在发布前
核验真实文件身份与完整性。文件缺失重新准备，变化重新查证，损坏拒绝发布。

### 压缩与恢复

[会话 Compact](conversation-compact.md) 定义触发值、硬容量、公共 P 与私有 E 的切点及手动命令。
普通轮整理不会自动接纳业务 Work，付费输入和响应留在私有的 observation 存储。已有 Work 使用原 journal。
compact 看到工具回执不算正常 Main 已观察，换链时仍须接入尚未观察的最后一轮。恢复重用已付响应，未知派发不盲重试。

### SELF 接纳

SELF 接纳记录构成持久待派发事实，以 `initiative:<run_id>` 唯一关联原 Work；同一标记
也写入 journal，避免恢复时把新 brief 或记忆重新追加成原触发。沙箱完成先唤醒原 Work/
子任务，保留执行 ID 和总预算。controller owner/epoch 切换只控制新接纳，不使已接受工作
失效；generation reset 或原授权失效仍阻止继续执行。发送沿原 Presence，不借当前主动路由。
Host 对原 run 独立对账真实效果；终态迟到回执保留，但不复活 Work、重复记账或重发。
保留型 `suspended`/`waiting_user` 不使原 run 丧失执行资格，管理 resume 由原 SELF 来源继续。
资料尚存的 failed 可明确沿原 ID 继续；子目标不为读取来源和预算重开已结束的祖先或原 run。
只有真实终态根 Work 才终结原 run，参与控制器不自行启动新任务。首次连接准备失败继续沿
原 Work 重排，不因三次重试或未开始执行另判终结失败。
WorkScheduler 始终启动；`RUNTIME_WORK_ENABLED` 控制普通聊天及 Host 调用的新 Work 接纳，
包括私聊和群内直接委托的 Host 接纳。关闭时不经上述入口自动建根，也没有按段截断。调度器仍会[检查已登记的未决插话](../../src/yuki/runtime/work_scheduler.py)，符合[接管条件](#直接请求与插话归属)时可另建根。
关闭开关不停止 WorkScheduler 所管理的已有 Work，也不阻断原定时 Work 的恢复与发生结算。SELF 接纳继续使用这套持久恢复机制，不能产生无人调度的执行记录。
SubagentScheduler 同样启动以恢复原子任务；新子任务接纳关闭不等于停止已有子任务的恢复。

## 预算、等待与异常

### 外部 Agent 委派

自有或获授权的 Codex、Claude 与 ACP Agent 沿设备连接执行。桌面连接不要求选择项目。
原生会话归用户、设备与实例。委派、观察的不同归属和工具签名见[持久工作者](persistent-subagents.md)。
退役的 `local_device` 只保留原 ID 和效果键查证，不重派或转换旧操作。

**外部 Agent 委派**（[第二阶段任务书](../history/2026-11/Yuki-外部Agent委派与协作第二阶段任务书-2026-11-18.md)）。没有单独的编码 Agent 工具：`start_subtask` 给 `executor={agent, device?, model?, model_scope?}` 时创建委派记录（[选型与用量](persistent-subagents.md#外部委派的选型与用量)），`relationship` 为 delegate（默认）、observe 或 takeover（仅在用户明确要求时）。没有当前 Work 时，`start_subtask` 与首次业务工具一样先自动登记当前执行，整批登记在同一个 Work 下，不要求模型先调用 `manage_task`；委派本身会被拒绝、是 observe，或同处另有可续接的 Work 时不登记，后一种返回 `subtask_requires_current_task` 并列出这些 Work，由模型选择 resume 或 start。委派记录是发起它的 Work 的子 Work，观察记录是原会话的根 Work；二者的执行者资料保存在 `runtime_subagents.executor_json`，两个调度器都不为它们启动 Main。委派时可固定 `scope`（`write_paths`、`network`、`commands`，`commands` 是整词前缀，连接器 0.9.9 起按 `&&`、`||`、`;` 分段逐段判断（另认 `cd` 到 `write_paths` 内的绝对目录），含管道、重定向、`$`、反引号、换行等的段只有 `"*"` 才算范围内，`commands` 含 `"*"` 即全部命令；判定不检查命令写哪些路径，见[连接器范围](../operations/local-agent-connector.zh-CN.md)），随记录保存、写进每次派发；改范围就是新委派。新会话委派省略 `scope` 时由 `start_subtask` 填入完全访问（`write_paths=["/"]`、`network=true`、`commands=["*"]`）并随记录保存，只在用户要求限制时由 Yuki 给更小的范围；observe 不带范围。连接器 0.9.2 起把完全范围映射到原生的完全访问模式：Claude `auto` 权限模式、Codex `dangerFullAccess`＋审批 `never`（回合后恢复线程原设置）、ACP 保留 Agent 自己的模式，见[委派原生完全访问任务书](../history/2026-11/Yuki-委派原生完全访问任务书-2026-11-20.md)。连接器没有声明 `scope` 能力时，带范围的委派在执行处返回 `connector_outdated`，不在无范围的情况下执行。同一原生会话同时只有一个委派拥有者，第二个返回 `conflict` 与现有拥有者（事实，不是上限；不设并发上限）。

委派记录的状态由原生事实确定性结算：需父项处理的权限或提问 → `waiting_user`（父视角 `waiting_parent`）并向父 Work 交付卡片。父项明确等其他运行时卡片留在原邮箱，等该委派或其具体运行时才中断这份组合等待。属于该委派的全部运行都结束 → completed／failed／cancelled，结果卡片经子任务结果通知交给父 Work；执行者消失（`status: unknown`、设备离线）只记原因并告诉父 Work 一次，不改判失败、不重派，设备重连后按真实终态结算。ACP Agent 的一轮例外：连接器从不重新接上断开的 ACP 回合，所以它报告 `native_prompt_result_unknown`、`native_acp_process_exited`、`native_acp_connection_lost`，或重启后报告 `original_owner_not_attached`，都是这一轮的最后事实。运行以 `unknown` 结束，记录保持未完成、不算失败也不重发，卡片写明“这一轮断了，结果未知”并叫醒父 Work 一次；之后等这条记录立即得到 `unknown`，不再空等，父 Work 也可以收尾。带 `text` 的 `manage_task(resume)` 在原会话接着做。升级前已经这样断开的记录，在设备下次连接时按已存回执结算。Agent 进程退出后，同一个连接器进程不会再启动它，重启连接器后才能接着做；接纳中的 `previous_acp_owner_not_attached` 和 SDK 执行者（Claude、Codex）仍等真实终态。父 Work 读过记录当前结果（该结果在其发布修订上的 `worker-result` 通知已呈现或已消费），记录为 completed／failed（自启回合只重开这两种；已取消的记录按真实终态立即满足），执行者在当前连接上声明 `followup`（Claude 连接器 0.10.5 起），且该连接进程在握手或目录的 `owners` 中声明持有这条记录某个输入的原生 owner 时，再用普通等待（any，含默认单项）`wait(for=[{"run": id}])` 等的是下一份结果：条件记下该发布修订 `after_result`，只有更高修订发布的结果按其状态满足，回合结束帧、进展、后续回合开始、queue 回执和静默都不算。显式 `all` 不跟进下一份结果：登记时已结束的记录不论是否读过、有无 owner，都以其终态满足该条件，登记时在运行的原批次仍须收齐；已登记的等待按其登记时的条件继续。发布水位 `notified_revision` 在不发布结果时也会前移（派发前失败的 resume 恢复记录、父 Work 自己结束记录）：这两处在已有结果的 `result_json` 里只记一次被掩盖的原发布修订 `published_revision`（未发布的 `{}` 保持为空，重复前移不覆盖，新结果整体替换时自然消失；不在 `get_tasks` 结果中展示），结果的发布修订即它与 `notified_revision` 的 coalesce，按主键点查。谁持有 owner 只认连接器进程自己的声明（连接内存，不入库），不看输入行的会话、接纳回执或结果；原生拒绝或从未取用的输入、已重启或升级的连接器进程都不是持有者，这时按原终态立即满足。不再可能有结果时交付 `{status: unknown, reason}`：记录的输入已 detach（`released`）或会话已归其他记录（`session_taken_over`，与 `can_follow` 同一判据），这两种按存储事实判断，声明 `followup` 时即使无人持有也如此交付（detach 回执不是驱动事实，不带出目录，目录可能仍列已释放的 owner，也以存储事实为准）；持有者报告空闲 SDK owner 消失（`native_sdk_connection_lost`，只认这条原因，嵌套任务自己的 unknown 不算，当前连接仍持有该记录其他 owner 时迟到的这条也不算）；或实例在一条连接上首次可用时声明的 `owners` 不含该记录任何输入（`original_owner_not_attached`：进程重启、升级或替换连接；启动中暂不可用的实例不判断），或目录不再列出该实例（同一原因：配置删除实例后连接器停掉它的驱动，或只为仍在运行的操作暂留、已无法跟进；仍在运行的操作照常结算）。不再列出由 `register` 把实例标为未配置的那次写入得出，内存更新后进 writer 核对，该连接随即被替换时也照报；只报 `unavailable`（启动中、配置变更后重启或启动失败）不算删除，再次可用时按 `owners` 判断，一直不可用时等待保持，可取消或设时限。后两种在事实到达的 writer 里记在等待条件上，由下一个调度 tick 交付，已发布更高修订的结果时以结果为准。连接器在持有的 owner 变化时先发目录再发随后的事实，Bot 按同一连接的到达顺序处理。空闲时设备离线以一张设备离线卡告诉父 Work 一次（键与运行中记录相同，按连接计；送卡照旧撤销活动等待）；下一份结果已经发布、只待调度 tick 交付时不算空闲等待，不发卡，等待（含 `all` 的其他条件）照常。断线处理即使读到空集也进 writer 复核，首次可用的 owner 核对直接在 writer 中读，都与按旧连接读到持有、尚未提交的等待登记串行。尚未读到的新结果、未声明 `followup` 的执行者（Codex、ACP、旧连接器）、Yuki 子 Work 与命令仍按原终态立即满足。进展（文本、工具调用、计划、处置、已解决）只记原生事件，按需投影，不写 Work 输入、不唤醒、不打断时间或 `all` 等待。父 Work 只等消息（`waiting_user`）时，委派的请求也会唤醒它；挂起或终态的父 Work 保存卡片但不被复活。`message_task(id, text, mode?)` 向委派追加输入（默认 queue），`message_task(id, reply_to=permission_id, answer, text=理由)` 回答一个原生请求（先答者生效，回答者、选项、理由与原请求摘要写进时间线，批准只对该请求有效）；`manage_task(cancel)` 取消原生回合并结束关系，`resume` 带 text 在同一会话继续；重开已结束的记录时，续接出的运行属于发起 resume 的 Work，与原父 Work 是否还在推进、有没有等待无关：记录的父 Work 改为它（限同会话同代，与创建一致），结果通知、提问、离线提示与完成收拢都归它，原父 Work 不再收到这些通知，也不被它没有发起的运行挡住完成；还在运行的一轮不转移；派发前失败恢复原状态、原因、原父与发布水位（期间有他人登记的运行则不恢复），同一调用重放只读原回执、不重开（#709、#844），`release` 只结束拥有关系，声明 `release` 的连接器在回合边界关闭 Yuki 自己持有的原生进程，以便用户接回而不分叉。`get_tasks(id)` 默认读卡片和进展摘要，原始时间线用 `view="timeline"`；记录已结束（completed／failed）时，卡片 `status_line` 按执行者连接当前声明的 owner 写明 `wait(for=[{"run": id}])` 会等它自己交回的下一份结果，还是不会再有、按现有终态满足（与登记等待时同一判据，Client API 的卡片不带这句），结果通知不再要求模型判断「支持接续且仍有原生持有者」这类读不到的条件（#844）。用 `get_tasks(agents=…)` 在线只读查询设备、Agent、会话及执行者支持的原生历史。

能续接一条委派的 Work 就能 `wait(for=[{"run": id}])` 等它（同一人、同会话同代），不必是它的父 Work（#844）。能不能等只在登记时核对，到期只读运行状态，所以归属转移不影响已登记的等待。结果卡片、提问和离线提示只给当前父 Work；其他 Work 等到的是结束信号，正文用 `get_tasks(id)` 读。

父 Work 等待委派时，仅在没有截止时间且必须由该父项答复才能解除等待时，返回 `run_waiting_for_you` 和相应待答请求。`all` 有任一必需的委派在等它，或 `any` 所有候选都在等它时需先作答。`any` 能由另一条消息等条件唤醒、已设截止时间、答复属于其他父项或只可在原生终端答复时，仍可登记。核验时读事件与回答操作的事实，不看卡片输入是否已消费；核验与登记之间到达的卡片仍是待处理输入，进入下一步模型请求并撤销刚登记的等待。`message_task` 的回答结果附 `remaining`，即该记录其余仍待父 Work 回答的请求，不提供批量回答。一次回答在回执到达前与回执确认 `response_submitted` 时算已答；回执为 `request_resolved`（该回调已不在）时请求已结束；其他 unknown 或失败回执下该请求仍待回答，可再次回答，是否仍可回答由原生持有者裁决。无主等待的拒绝按其会话计入。Yuki 自己的子 Work 不适用此核验。委派的发言和时间线独立翻页，不用 Work 步骤的游标。

**授权实例上的委派**。机主（任何拥有已配对设备的 Person）可在桌面端把自己的任一实例授权给另一个 Person（[Client API · 授权他人使用我的 Agent](client-api.md#授权他人使用我的-agent)）。授权不绑定群或会话：被授权人在私聊、任意群、App 或 ACP 的 Work 里，用 `get_tasks(agents={})` 的 `shared[].agent`（授权 ID）作 `start_subtask` 的 `executor.agent`，与机主本人一样新建委派（省略 scope 为完全权限，可收窄；cwd、模型、fork 照常可选），也可用授权 ID 列出、读取实例上的会话并带 `session` 接续。接续的会话保持原权限：scope 取该会话最近一次 Yuki 输入的 scope（没有则为完全权限），不按接续者重算，被授权人显式指定 scope 只能收窄（`session_scope_exceeds`）。机主省略 scope 也沿用原值，显式指定时可另定，见 [作用域选择](../../src/yuki/external_agents/subtasks.py)。会话占用沿用 `session_owner`：原记录仍在运行时接续返回冲突。观察会话只由机主发起（`share_observe_owner_only`），设备工具不随授权开放，[和电脑互传文件](client-api.md#让别人和我的电脑互传文件)是另一种授权。编码 Agent 读不到 Yuki 环境里的 `/workspace` 与 `/inputs`，文件先复制到它所在的电脑再写进委派；它做好的文件要存进那台电脑的 `Yuki-Received`，被授权人才能取回。被授权人发起的委派记录与 Work 归被授权人，executor 记 `grant_id`；原记录、操作、回执与 scope 不改写。之后每个新输入与读取（prompt/queue/steer/respond、list/get）在执行处和写出前按授权、设备与实例重核，cancel/detach 只要求记录经过该授权。原生 `permission` 是机主资源上的审批，`answer_at: resource_owner`，不唤醒父 Work、不进入 `run_waiting_for_you`，只由机主在桌面端回答；`question` 仍交被授权人的父 Work。撤销后被授权人的新输入返回 `share_revoked`，机主本人不受影响；迟到结果与归属见 Client API 文档。机主本人使用自己实例的路径不变。

**委派进展查询**（#843）。`get_tasks(id=委派记录)` 默认读取本地已收事件。状态、卡片、可见活动、发言、预览和本轮结果来自同一数据库快照。委派归[原委派者的 Person](../../src/yuki/runtime/work_queries.py)（`native_access`）。被授权人的记录仍归被授权人，机主审批资源不会取得其 Work 读取权。撤权后到达的原生事件不进入该记录对被授权人的发言、预览、活动、卡片事件汇总或原始时间线。已有操作和生命周期继续按事实结算。

| 查询 | 返回及续读 |
|---|---|
| `get_tasks(id=...)` | `card` 保留执行者、待决请求、模型与用量。`latest_activity` 是最近可见事件的时间、类型和出处。`recent_messages` 默认最近三条公开发言。有在途片段时另列 `latest_preview`。更多发言用 `more_messages` 的参数原样调用。已发布本轮结果时另有 `result`。 |
| `get_tasks(id=..., view="messages")` | 仅按发言向前翻，`recent_messages` 与顶层 `next_cursor`。Agent 没有逐条上报发言的一轮（如 ACP），以终态正文作为这轮的发言；上报过的不重复列出。最新活动仍按查询时的事实给出。 |
| `get_tasks(id=..., view="timeline")` | 含卡片和 `timeline`，保留操作、未分类原文、原生请求、工具活动与用量。更早事件用 `timeline.next_cursor`。旧调用仅带委派 ID 和数字 cursor 时沿用时间线。 |
| `get_tasks(parent=..., status="all")` | 同页列直属子项，包括终态。每项独立核权，显示获准的最近一条发言、预览、活动与已有的结果引用。省略 status 只列 active。普通全局目录不带进展正文。 |

两个明细视图默认 8 条，`limit` 为 1 到 50。按事件 ID 倒序，在原视图将返回的字符串 `next_cursor` 传给 `cursor`，没有更早记录时停止。超长工具结果按[结果预算](tool-results.md#预算)读取同一页的剩余内容。显式查设备会话用 `agents`，其范围可能包括多份委派。外部 ACP 驱动只提供会话状态，`history_available=false`。查询这份委派已上送的正文用子项 ID。

[发言](../../src/yuki/external_agents/progress.py)按原事件记 `at`、`cursor`、`operation_id` 和可确认的 `execution_id`。记录可能跨轮，最新发言可能早于新输入。Codex 取已完成的 agentMessage，Claude 取有主执行者标识的文字块。嵌套代理、无来源碎片、命令与计划仍在时间线。驱动没给独立公开发言时列表为空。没有新活动时省略 `latest_activity`。进度查询不唤醒父项，也不替代等待、审批或交付。

外部 ACP 连接器按原执行汇聚公开的 `agent_message_chunk`。有明确消息边界的发言进入 `recent_messages`。尚无完整边界的片段可以在工具调用等节点形成 `latest_preview`，不占发言分页名额。只有收到对应事件才有预览，较早版本的连接器可能只交回终态正文。续派后不展示上轮预览。原生工具活动只在摘要标明类型，内部思考不进入发言或预览。见[连接器](../operations/local-agent-connector.zh-CN.md)。

要在编码 Agent 交回后继续检查，成功委派的 `wait_for_result` 是可直接传给 `wait` 的参数，如 `{"for":[{"run":"子项 ID"}]}`。独立观察没有该字段。工具回执只提供选择，不登记等待。没登记等待就结束时，委派交回的结果仍会[请模型看一轮](#结束决定与结算)，`wait` 用于还要接着做事的情况。

**本轮结果与原始时间线。** 本轮结果是记录当前修订已发布的结果，即父项收到的 `worker-result` 通知里的同一张卡（不附检查点，检查点只是这张卡的副本；也不附内部发布修订）；续派或原生持有者自启的一轮未结束时没有本轮结果，不把上一轮结果当作本轮；父项交还（release）运行中的一轮后也没有，原结果、它的事件与通知照旧留在历史里；拒绝的续派恢复原记录、直接交还已完成的记录后仍是原结果。`manage_task` 的 release／cancel 回执写记录实际所处的状态：结束运行中的一轮或取消 failed 记录时为 cancelled，对已完成等终态记录不改写，回执仍是原状态。存下的结果须与记录当前状态一致才算本轮结果。结果由某条原生事件结算时，`result_json` 私下记下该设备事件 ID（`result_event`，与 `published_revision` 一样不随结果展示）；只有本轮结果的这条事件在时间线上带 `result: true`。取消、续派被拒等没有原生事件结算的结果不标记任何事件，即使上一轮的 completed 恰是最后一条事件；新一轮未结束时上一轮的事件也不再标记。时间线首页（不带 cursor）不含标记事件时另附 `result`，含它或翻页时不附，同一结果正文不重复出现。卡片的 `after_result` 只在记录终态时出现：以父项拿到的那份结果为界（原生事件结算的以那条事件为界，没有原生事件结算的以其通知写入时本记录已有的最后一条事件为界），统计其后的事件数 `{events}`，表示结果之后的活动，不是结果版本，也不作完成条件。被父项取消的记录之后又收到原生持有者自启回合的事件、续派运行被取消而原生没有回结果，都按这条界线计数；没有父 Work 的委派记录不发布结果，交还运行中一轮的记录没有本轮结果，都没有 `after_result`；有这类事件时 `status_line` 写“X 本轮已完成，之后收到 N 条进展”。`background` 汇总执行者公开的原生后台任务事实，形如 `{open: [{task_id, task_type, description}], ended: k}`：open 是见过帧、未见结束回执的任务，只说执行者报过这个 task ID，不声称它执行过或仍在运行（它唯一的帧可能只是 `pending` 状态）；ended 只数执行者标为 `ended` 的回执（结束与否由驱动按 SDK 判定，Bot 不另列终态），不按其状态判成败；同一任务的重复帧按 task ID 只算一次。执行者从未公开这类事实（Codex、ACP、旧连接器）时为 `"unknown"`，与空列表区分；哪种驱动能给出哪些事实见[连接器](../operations/local-agent-connector.zh-CN.md#状态断线与原执行)。open 非空时 `status_line` 补“k 个后台任务未见结束回执”。这些字段只读原事件，不写 Work 输入、不唤醒父 Work、不改结算，也不因记录已完成而隐去 open 或 unknown。唤醒父项的结果卡在执行者随结果报告了未结束任务时带 `background_tasks`（同样的 task ID、类型、描述，按卡片预算截断），没有时卡片字节不变，父项不必为此多查一次。

没有任何操作接收的原生等待（只上传了元信息）交给最后持有该会话的记录：委派的父 Work 收到 `answer_at: deny_only` 的卡片，只能拒绝；观察记录只通知。最后持有者已经 `release` 该会话时不再问任何人（#645）：用户够不到 Yuki 进程里的回调，由交还以 deny 结算，结算挂在被交还记录的时间线上（`answered_via: release`），不唤醒父 Work。放行只认事实：该记录对该会话带 `release` 的 detach 行，且其后没有能回答的记录（委派或接管，不含观察）再给该会话输入；标记本身不授权，答复不改变持有者；新委派接管或同一记录 resume 后归持有者自己的路径。回调已消费、原生已解决或 `request_resolved` 即结束；其他拒绝只说明此刻没有 owner，在下一个事实（该会话又一个无主等待或设备重连）以新操作 ID 再试，不设定时重试；送达未知的答复在重连时以原 ID 重发（连接器按 ID 至多执行一次）。连接器只接受一次性回答（`one_time_only`），持续性的"总是允许"不经 Yuki 或 Desktop 生效。

观察记录只看：服务端拒绝以观察记录或其操作为目标的输入、回答（含 deny）与原生控制（`observe_only`），观察到的请求不带 `permission_id`。唤醒更窄：同一请求只提醒一次，整轮失败、执行者消失或会话消失才提醒，回合结束只在用户要求“做完告诉我”时提醒（`notify_turn_end`）；提醒由原会话里的一次普通 Main（独立的通知 Work，沿原请求的来源）用 send 告诉用户。观察独立存在，直到用户停止或原生会话消失。

所有派发沿稳定调用键登记原 SandboxTaskRun 与 ExternalAgent 操作后即返回原操作视图，激活不等待设备写入或回复：写出由 ExternalAgent 服务在 writer 外承接，写前再核当前连接、设备授权与原来源；设备协议 5 的回执作为可重传事件随事件流到达，服务器在结算提交后才 ACK。投递不明不重发，只按原 ID 查证。实例能力只按当前连接的实时声明提前拒绝新输入，原操作控制交设备裁决。run_id 是原 Work 等待引用，execution_id 是原生执行映射的内部 ID，native thread／turn／permission ID 留在适配器映射中。

Desktop「等你回答」中设备所属人物的回答由服务端直接结算到原生请求（`POST /client/v1/works/{id}/native-requests/{permission_id}/answer`），不经 Main、不花模型调用；观察记录的请求只显示“在终端处理”。

业务工具在实际派发时计入所属根的工具预算。Work 控制工具（包括 start_subtask、message_task 和 wait）及 read_result 不扣业务工具次数。原生内部轮数、usage、cache 只记实际报告字段，缺失保持未知。原生完整上下文和工具留在原生 Agent，Yuki 只接收卡片与按 ID 读取的时间线。部署前已登记的旧编码 Agent 操作沿原 run 与回执结算，旧名调用按未声明工具拒绝。

旧服务器 ACP 不再接纳新 peer 或 prompt；legacy reader 仅保原 request／run／peer／cursor／permission／completion 的查询、原活动精准取消和结算，不作为后备设备 runtime。确认丢失查原 ID，unknown 不重发；历史回执不改名、不清空，也不声称擦除供应商或用户电脑上的资料。

### 根预算与实际计量

自动化创建在最终短 writer 中复核永久创建者、当前权限与 SELF 场景；
同 creation key 读取原创建版本，不重新校验已经过去的首次日期。普通 create/update/pause/resume/cancel/run_now
与强制管理审计共用事务，审计失败一同回滚，before 使用写时实际版本；resume/run_now
沿当前任务定义合同核验未来安排。读取目录不授予修改权限，修改按当前 canonical owner 或 superuser 核验。

Main 激活不设每段模型请求或业务工具调用上限，也没有段末 handoff 请求或到限排队；
辅助请求与 HTTP 重试同样不受写死的段额度限制。插件 SDK `agent.run` 的显式
`max_model_requests`/`max_tool_calls` 在首次接纳时与 Work 同一事务写入根 Work 预算的
`model_limit`/`tool_limit`，是整棵 Work 的总额度；旧来源中保存的 `max_*` 只读保留，
恢复时不再使用。非法值按原规则收敛（请求至少 1，工具至少 0）；`max_tool_calls=0` 表示
不声明任何工具、只作回答。工具额度在批次派发前按根预算剩余量拒绝超出的调用
（`executed=false`、`work_total_budget_exhausted`），T2 仍原子扣费。没有 Work 时
（`RUNTIME_WORK_ENABLED=false` 且无原 Work），或在已有激活内调用 `agent.run` 而复用当前
控制时，没有新根预算可写，显式上限不生效；不另设替代限额。持久工作仅记入原根 Work 账本，
同一次发生不再叠加定时 limits、timeout、第二 run 预算或二次扣费。根 Work 的既存
累计值、明确有限预算和真实 Provider 超时仍保持；恢复不清零，不为升级取得新额度。
发生记录在真实根 Work 终态后结算并安排下一次时间；没有 Work 的激活结算其实际返回计数，
异常退出时按该激活实际已接纳的模型请求数记 `llm_calls`。
历史 messages_sent 的无 Work 成功分片口径和 Work 投递预留口径不能混称送达数。查询从原 Social
操作/分片回执解释成功、失败和未知，预留及待派发认原 Work 意图，不改预算或预留数来修正展示。
确定无 send 且无意图时是已知零发送，有派发或预留但缺确认则保持未知。丢进程或未知执行保留
uncertain，不重跑模型或工具猜测结果。

主模型请求在 `TaskModelExecutor` 统一接纳；AutomationWorker 不再按模型池 N−1 限制整项任务。
后台与自省请求合计不超过
`max(1, N-1)`，总请求不超过 N；N 大于 1 时保留一个前台名额，N 为 1 时串行并优先
接纳已排队的前台。普通持久后台请求使用不可抢占的 `BACKGROUND`；SELF 自省等
最佳努力任务仍可被前台抢占；压缩请求沿用所在轮次的优先级。
`ConcurrencyManager` 只保留会话互斥和排队/执行中的取消登记。Runner 在实际请求
接纳后复核来源，登记一次逻辑请求预算和 `dispatched` 检查点。第 2 次起的 HTTP 重试和已有物理派发后的备用跳另计根 Work 辅助请求预算，不增加 journal 请求序号。未返回用量时费用未知。见[传输与重试](model-providers.md#传输超时与断连)。

实际 Provider 在每次派发前执行共同 dispatch guard，覆盖名额等待与重试退避后的来源变化；
Executor 不在同一物理 attempt 前重复调用它。原 Work source guard 首次完整证明依赖，
之后只在同一实例的来源 revision、身份与隐私代次未变时复用原 fingerprint，新增事件仍准备原依赖。
来源修订变化重新核原件，不因未观察的新语音转写直接拒绝；observation DAG 与跨会话输入继续单独核验。
临时 projection 准备以同一 guard 的 fork/adopt 保持 stage/rollback，journal 冷恢复重新证明来源。
这些读取准备不取代派发、journal/publication writer 和效果边界的真实授权与 CAS。

### 直接请求与插话归属

先查原事件与普通接纳，再查输入记录和执行回执。单凭新根的数量无法区分新目标、工具调用所需的恢复记录和未决请求的接管。

| 路径 | 何时发生 | 查证 |
| --- | --- | --- |
| 原问题的答复 | 任务本人在同一入口引用已送达的问题，核同人、入口、代次和问题归属。普通消息观察不抢走答复。别人答复只作[证据](#问了谁就等谁) | [work_replies.py](../../src/yuki/runtime/work_replies.py) |
| 活动 Main 暂接 | 私聊或群内直接请求未由等待接手，当前会话有已接纳 Work 的活动控制器，双方归同一人。接入时 `disposition=open` | [ChatService.stage_work_input](../../src/yuki/services/chat.py) |
| 宿主登记执行 | 启用 Work 的真人私聊或群内直接委托，未有归属的首段业务调用派发前，同事务保存根、已用计量与原响应 | [TurnExecution.admit_execution](../../src/yuki/services/turn_execution.py) 与 [WorkControl](../../src/yuki/runtime/work_control.py) 的 `admission=host_execution` |
| 未决请求接管 | 原处理者已结束，或一轮中途坏掉时留下仍有效的 `open` 输入，调度器重新核权后入队 | [repair_foreground](../../src/yuki/runtime/foreground.py) 的 `source_key=foreground:<input_id>`、`foreground_input_id` |
| 模型明确决定 | `manage_task` 转交、恢复或独立开始，沿原事件和调用键查证 | [群聊与私聊归属用例](../../tests/integration/test_group_work_attribution_e2e.py) |

`send` 和五个 Work 控制工具本身不触发 `host_execution`。其他调用包括只读业务查询，连免扣业务次数的 `read_result` 也在内。
前置 start 或 resume 先处理，尚无归属才检查下一段。旁听不会因发言人已有工作而自动成为它的输入。

两条自动登记路径把触发事件留在来源中，`goal` 存空串。查询工具不因此产生业务目标。`get_tasks` 用 `request` 附上触发它的原消息（最多 160 字），只在同一会话或本人私聊里给出；原消息不写回 `goal`，写入会让普通 final 多跑一轮。首次明确的原请求 start 或 update(goal) 在原根命名，保留既有等待、决定、来源、预算、子项和回执。命名、调用引用和同一次 update 的笔记在同一事务写入。笔记校验冲突也不能留下半个成功回执。独立插话仍按它的事件交办。同一已付响应内多个 start 按原调用键分别接纳，恢复按链和请求序号核对，不凭“以前接纳过”推断同批。旧记录保留原值，不按标题推断归属。

真人前台对普通根的 `manage_task(action=resume)` 按参数区分管理与交办。子项控制、插件与个人接口各沿原合同。

| 调用 | 接纳的事实 |
| --- | --- |
| 只给 `id` | 唤醒原工作，`input_delivered=false`。已排队时只回报现状，不重复入队，也不交入本轮消息。上次请求没拿到回复的，沿 `lost_response` 新链继续 |
| 给 `id, event_id` | 本人同会话同代交回完整要求，可恢复 failed。取原事件正文和本人转写。返回 `input_id`、`event_id` |
| 给 `id, event_id, text` | 已有的本人私聊定向补充，按来源与调用分别入账，可拆给不同目标。群聊不接受局部转交 |

整条移交只认本次真人触发，或已展示、尚未答复也未撤回的插话。后者随入队原子标明转交。控制回执中的 queued 记录接纳时的状态，
同事件对同一目标的整条重试取原输入。原根的初始事件在定时唤醒时仍可作为历史读取，不能冒充这次真人新交办。
中立前台整条交接后退出。先查聊天已经有执行时，查询回执和剩余工作留在本次执行上，不触发原执行让位重排。
未配对批次沿原 journal 保留前台事件来源。旧批次缺少该标记时，只在结清原已付私聊片段时使用原触发来源，新请求不继承。
整条交回按自己的声明键配对，旧版缺 text 的无效调用不会在升级后获得投递语义。
工具名称、参数、权限和其余同批控制的声明核验不随之变化。

**看过的归 Main，没看到的归后端（#921）。** Main 自己结束一轮（final、`wait`、finish、fail、cancel、pause）时，这一轮展示过的插话随同一次结算记为 `closed`，不需要登记归属，也不会再为它们建工作。要不要答复、并入当前目标还是另行 start，由 Main 决定；以后的轮次仍可引用答复、转交或撤回。展示过哪些事件随 `accepted_control.seen` 落盘，进程在决定和结算之间退出时照旧认得。

邮箱的 `state` 记录取用进度，`disposition` 记录处置。`staged` 或 `consumed` 的插话在这一轮结束前仍为 `open`。
临时答复用 `send(reply_to=内部事件 ID)`，未引用的 `send` 仍交付原 Work，即便只有一项未决插话。
[答复回执](../../src/yuki/runtime/foreground.py)先把命中的 `open` 或 `closed` 输入绑定为 `sending`。
任一消息或附件确认送达即可记为 `answered`，整批是否送完另查分段。确认未交付退回 `open`，随后的结束不把它当成看过就算，未决或未知仍等原回执。

临时答复只处置对应的插话。原请求也办完时，Main 可显式 `finish`，包括和最后一次发送同批。没有显式决定时，[普通 final](../../src/yuki/runtime/work_control.py) 按本次实际展示的输入决定范围。

- 无独立目标的执行中，若余下插话均已答、也没有调用因新输入被拦下，Main 随后的 final 结算原请求。发送本身不会触发结束，Main 可以先继续原工作。无需向用户汇报原请求才可结算。
- 其他情况下，临时 final 仅结束插话，原工作保留接续。因新输入被拦下的调用有 `new_input_before_execution` 回执。拒派事实随日志跨工具配对、重启和换链保留，普通 final 处理后或明确控制结算后即撤下。它不要求重试旧操作。等待、交接、已接纳决定和晚到的新业务输入仍按各自规则处理。

回放见[群内多次发送与命令完成](../../tests/integration/test_group_interjection_cost_e2e.py)、[同人插话](../../tests/integration/test_work_foreground_e2e.py)和[原回执冷恢复](../../tests/integration/test_foreground_finish_recovery_e2e.py)。比较调度前后的实际请求、发送和原调用键。

补充和更正不需要登记，Main 按最新要求继续。目标变了用 `manage_task(action=update,goal=…)`，不带事件 ID。被压缩出公共历史的已看插话保留在 Work 的 `original_inputs`，已答复的带 `answered: true`。

临时插话不打断只读业务调用。尚未派发的发送、写和等待需先让 Main 看见新输入。
[派发事务](../../src/yuki/runtime/work_repository.py)也会核对新的业务输入和另行接纳的抢占，已开始的调用仍按原键结算。

[调度修复](../../src/yuki/runtime/foreground.py)只处理不在 running、queued 的开放输入，跳过 `work_input_preparing` 和 `hard_boundary`。
原 Work 停在任何等待时，未读且准备好的普通插话让它提前入队一次，看过之后原等待继续有效，不改变计时截止。被 all 部分命中的问题答复不靠计时器提前唤醒。原 Work 已经结束，或这一轮展示插话之后中途坏掉时，仍有效、未被其他入口接手的请求只接管一次，在登记新根的同一事务把原输入标为 `transferred`。
原事件无效、撤回或已答复的请求不据此再执行。重建时 `open_inputs` 保留事件 ID，公共历史可见的原文不重复附带。

因此，看到“继续”多出一个根时，先区分本轮做了业务查询、上一轮坏掉后遗留的插话，还是模型显式 start。
三者都不能证明这句话在语义上提出了新目标。对照[前台接管](../../tests/integration/test_work_foreground_e2e.py)、
[带等待的插话](../../tests/integration/test_waiting_foreground_e2e.py)和[显式交接](../../tests/integration/test_work_explicit_handoff_e2e.py)。

插话已展示、这一轮还没结束时，Main 发起的发送和写操作（读、`wait`、`get_tasks`、`manage_task` 除外）在派发同一事务里把这些插话的内部 ID 和原参数的前 400 字符记在自己的执行回执上（`invocation.open_event_ids`、`invocation.arguments`，截断时 `invocation.arguments_complete` 为 false）。这只是“开始时它们开着”的事实，不答复、不归属、不阻止转交，也不按命令文本去重。原处理者这一轮坏掉时，该插话整条转给新根 `foreground:<输入行>`；新根的 `handover`（首次激活在工作材料里，之后的唤醒在 `work_live` 里）按当前读取范围（与 `get_tasks(id=…)` 能读的相同）列出这些原执行的当前回执、原参数与 `effect_key`、`run_id`，最近 32 条。由模型核对请求是否已经做到：已做到的只需按需答复；未决或结果未知时按 `run_id` 读取原执行或查原工作回执，不重做。默认运行的回执在原处理者的等待或读取结清后更新（带 `terminal_on_finish` 的运行完成时由 Host 直接结清），命令已经退出而原等待尚未结清时仍显示运行中，读取原执行即得最新状态。插话只会暂交同一 Person 的活动 Main，所以不会把别人的执行展示给新根（#898，[验证](../history/experiments/foreground-exec-898-2026-12-17/README.md)）。

A 交接独立目标 B 后结束本次激活，没有其他等待或终止决定时 A 仍排队续跑。有所属执行仍在运行时按原执行等待。

`manage_task(action=start, goal=…, event_id=…)` 以可见入站事件和本次调用登记独立目标。多个候选须指定事件。一次请求可以有多个独立根，控制回执记原执行与目标。跨入口分工保留原文和分工内容。已暂停的工作保留到达事实，显式恢复才重新调度。

同人私聊可通过 `get_tasks(id=…)` 查看入口，使用 `manage_task(action=move,id=…,conversation_id=…,previous_id=…)` 指定后续个人投递位置。详见[个人接口](client-api.md#原-work-的个人访问与补充)。原执行继续沿原会话读取公共材料，目标窗口的无关历史不并入。移动不唤醒模型。移动先提交时，未受理的默认发送重新解析目标。发送先受理时，文件、附言与分条按原计划发出，移动不补发。

默认发送在 Social 受理时按同一次核验的位置版本冻结 `work_move_id`，首次位置记为 JSON null。移动提交后，Main 工具回执的 `accepted_deliveries` 列出上一位置已受理的默认发送。按原 Work 树的效果引用和位置版本读取，排除临时答复、点名其他目标和缺少版本的历史计划。空列表不能证明历史上从未发送。回执仅展示原平台、会话、分段类型、状态及确认事件，不复制文件或正文。只有 `succeeded` 段有送达确认。整批中止时 `stopped` 标明剩余的 `not_sent` 段已停止。在途与失去确认的段都显示 `unknown`，不因移动而重发。重查 `get_tasks(id=…)` 的 `move` 或恢复未配对的移动调用，可看到原计划最新回执，不再移动或重发。

### 会话锁与抢占

[普通聊天](../../src/yuki/services/chat.py)与[消息来源的根 Work 恢复](../../src/yuki/services/work_resume.py)按会话串行，锁覆盖整次激活。
同人插话优先由当前 Main 取用。独立直接轮等锁期间才计为等待者，取消或获锁立即移出。已派发的调用沿原键结清。整批 `paired` 落盘后若仍有直接等待者，或本轮取得租约后同会话另一可调度根收到独立的就绪输入，可恢复根沿 `foreground_yield` 结算、退租、释放会话锁，再由原调度器续跑。
同一内部事件的交接与旁听不拆开发起轮。获取租约时已经就绪的输入随原选取顺序竞争，后来完成准备或重试到期的输入按新就绪处理。等待独立条件、暂停或重试尚未到期的任务不引发让位。让位只提示调度器再选一次，实际执行仍须重新核验租约和候选资格。选择时已有其他可执行根且本次执行确有进展，调度器随即再选，沿用直接消息优先和最老根轮转。既有控制、交接和协议暂停保持原决定，工作者与无根轮不在这里让位。有恢复根的自动化也可在这里让位，再沿原 run 继续。无恢复根的自动化先结清本轮。锁不会在一批调用中途交出，不保证固定延迟或持续来信下的公平性。
排查时分开看 `conversation_lock` 记录的协调等待与会话互斥等待、Work 租约、模型槽位和外部调用耗时。
工作者有自己的租约，不占这把聊天锁。

输入版本只在入站事件首次入账后推进：同一入口回执的平台重投（飞书 WS、QQ 官方 resume 至少一次投递）或 App 重发返回 `duplicate_delivery`，不推进版本、不抢占或作废回答原事件的在途轮次，也不再执行命令。`/ai new` 在入账前先取消在途阶段，所以先在 reader 查同一入口回执：已有回执的重投不取消任何轮次（包括之后新消息的轮次），按普通重投去重。
普通私聊的新用户输入可抢占尚未接纳 Work、尚未开始本地效果且尚未派发原生工具的旧轮。
入口在 Coordinator guard 内捕获原 token 登记的 task，推进输入版本后只取消该原 task，
并在 guard 外等待它真正退出；不得延迟按 conversation key 重新找当前请求来取消。
准备和生成嵌套登记共享原 task 的保护，发送/修改开始与原生工具请求派发前标记的保护
一直保留到该 task 最后退出，不因连续新输入更新 version 而清除。新入口自身取消时仍
收拢原任务，不能二次取消正在完成的 transport、线程或回执清理；会话互斥和 Provider
名额沿各自真实 finally 释放。已接受 Work 继续接入原 Work 输入；群聊和显式停止仍沿原策略。
已开始的分段发送保存完整计划和真实配对回执，不以首条成功提前终止 Runner。原 HTTP
取消可能已经发生上游计费或原生效果，未知不当零、不盲重发、不退还原预算；新的内部
事件须通过正常来源与权限接纳形成新的请求。此策略允许新私聊输入替代旧轮尚未发送的
回答，不能据此承诺新轮必定完整回答旧问题。原生保护由 MainAgentBackend 的原 token
实施；无普通私聊入口的 SDK backend 不获得该抢占状态。
主请求的派发 admission 在真实原生工具请求启动前调用该保护；不依赖已退休的旧循环。

定时 claim 使用每次唯一所有者并续期，首次发生提交时核对原 owner、到期时间和版本。
会话忙时不分配新 run；已开始的发生在会话锁内取得 Work 租约，同会话用户 Main 排队等待
会话锁，不因租约忙被丢弃。发生只受 generation 约束，不受此后用户输入版本作废。
插件后台轮、SDK `agent.run` 新根激活与插件 Work 恢复也在会话锁内持 Work 租约。
一次长激活没有固定的分段时长或次数上限。原版本与绑定的 canonical 目标保存于既有版本表，新定义只用于
未来发生；缺失旧版本事实不按当前角色、日期或 hash 猜补。实际身份从原永久 Person
当前账号关系解析，历史创建账号仅为来源元数据。
每次新发生使用原目标会话的当前 generation；创建时的旧 generation 不封锁未来发生。
已接纳 Work 仍绑定原 generation，重置不会重开旧工作或清零其预算、效果与回执。
Main 的读取与内部执行不要求发送路由未暂停，也不按后来的主动发送路由重选原触发目标。
实际发送沿共同 Social 路由与发送权限核验，暂停发送仍在发送处生效。

Work、子任务与定时激活的租约由原 task 监督；失效后沿原 Work/run 事实收拢，不新建
执行身份或清空检查点。心跳以发起上次确认续租的时刻加时长作期限下界；到达下界仍未确认续租
（超时或 BUSY 重试）时结果未知，先读原租约行：仍有效就沿该行期限继续续租，原行已失效或到期
才中断激活。只有明确 SQLite BUSY 且 Database 已确认没有提交的续租错误才重试；
LOCKED 不当外部 writer 繁忙；心跳不重放模型、工具或计量。已有 Work 只由共同调度器
恢复，不再周期扫描 running_runs、步骤游标或 pending_work_id。未接纳 Work 且丢失
进程的原发生一次记录未知，不重新激活。

超时的写入和发送可能已经提交。插件副作用不因 transient_once 自动重试，未知结果携带
`uncertain` 回执，同一原调用不再取得派发资格；其他独立调用仍可执行。读取可按声明重试。
插件 Work/Social 状态由共同 Host 类型化回执解释，业务 JSON 的 state、pending、
work_id 或 usage 不授予恢复、控制或预算权。查询不重计旧累计，不重新执行原工具。
原效果未知时保留未知，同一原调用不得重新派发，独立新调用仍沿普通执行合同处理。

普通回答无需接纳 Work。直接委托执行首段业务工具时由 Host 接纳（见上）。模型最终文字可结束内部循环，但不触发发送；
工作完成由 Agent 提交决定，原 writer 收拢实际所属执行。发送是否成功只看显式发送回执，
不自动把工具 JSON 或固定成功句发到聊天中。
分条 `send` 在首条网关调用前持久记录计划段数，并按原调用的确定性子调用 ID
核对每一段 Social 回执。完整计划和同目标的全部子回执说明实际投递，部分成功不
冒充整次发送成功；缺失计划或结果保持未知。领域回执不补造原 Work 工具结果，也不
给未知调用重新派发资格。原 Work effect 与 Social 操作之间的真实归属继续核验。
明确管理命令和模型完全不可用时的运行状态反馈与普通 Agent 正文区分。

任务的沟通要求沿原 goal、用户追加输入与 note 保留，不另外保存汇报模式。
用户要求安静、SELF 自主工作和后台维护按原指令安静处理，新追问照常响应；用户委托的工作在后台运行仍按原反馈约定处理。

沟通由 Agent 在原循环决定，send 是有原领域权限和回执的显式工具。开始、实质进展、阻塞和追问需要说明时直接发送；没有必须先通报的门槛，不再分类汇报、保存答复水位或哈希批次，也不补固定暂停模板。
同批 send→complete 与 complete→send 均依原调用顺序、来源及授权执行并配对；已确认发送不回滚或重发，未确认不补造成功。当前目标的真实 failed/cancelled 撤销、来源失效、撤权或预算拒绝按原事实阻止新效果；取消另一个目标不撤销当前执行权。记忆修改与普通生命周期决定不迫使整批发送停止。
子目标只由 `start_subtask` 派生（原 derive 已删除）；`get_tasks` 可查父子与祖先，指定 id 的 cancel/fail/resume 使用原管理 writer（子任务的 cancel/resume 走子任务路径，resume 可带新要求 `text`）。直接父与预算根不同，子任务继续保留来源和预算，不重开已完成祖先。

### 等待条件与唤醒

[wait 的声明和接纳](../../src/yuki/runtime/work_control.py)使用 `wait(for=[…], all?, deadline?)`，每项恰有一个键。

| 条件 | 命中依据 |
| --- | --- |
| `{"run": id}` | 核过归属的子任务、委派或命令。终态或未知状态按实际信号交付，未知不算成功。父 Work 已读过本轮结果且执行者声明 `followup` 时，委派记录等下一份结果 |
| `{"message": true}` | 观察本会话登记水位之后的来信。直接请求仍可另行接纳，[唤醒信号](#直接请求唤醒观察者)写明由谁处理 |
| `{"question_event_id": id}` | 被问的人对该已送达问题的答复，消息、插件通知或本人日程开的工作都可以等。id 是出站内部事件号，按[答复回执](../../src/yuki/runtime/work_replies.py)定位原 Work，见[问了谁就等谁](#问了谁就等谁) |
| `{"seconds": n}` 或 `{"at": 带时区时间}` | 有限秒数或带时区的绝对时刻 |
| `{"plugin_event": {plugin_id, event_type, source?}}` | 获准插件在同一会话发布的匹配事件 |

[待处理输入判定](../../src/yuki/runtime/work_repository.py)只复用 SQL 表达式结构。
每次执行仍从当前事务读取等待、回答和子项归属。仅完成时额外核对未读子项交回的结果。
同一工作先后收到回答、插话和子项结果时，先前查询不能替后续决定认领输入。
见[输入与检查点复验](../../tests/integration/test_runtime_checkpoint_reuse_e2e.py)。

#### 直接请求唤醒观察者

一条直接请求会唤醒同会话里所有等下一条消息的 Work，它自己的回合照常处理。取用信号时后端查一次处理方，写进这次唤醒的末尾（#922）：

| `requests[]` 字段 | 内容 |
| --- | --- |
| `event_id` | 原消息的内部编号。原文不在当前公共历史里时才附 `text`，账本不再可读时写明不可读 |
| `handling` | 由它建立的根 Work，或把它当插话看过的 Work，各带 `work_id`、当前 `state`、非空的 `goal`。私聊里、或读取范围允许时附最近 8 条回执 `recent_steps`。还没有 Work 时写“由它自己的对话处理，尚未登记任务” |

这些事实只属于这次唤醒，之后不刷新，也不进工作材料，处理方的进度变化不改变可复用的前缀。后端不加互斥、不替 Main 决定归谁，它可能正是等这句话的一方。见[唤醒事实用例](../../tests/integration/test_work_wake_facts_e2e.py)。

#### 问了谁就等谁

问题发到私聊，被问的就是那段私聊的本人；发到群里，是问题里 @ 到的人；都没点名时是任务本人。Work 本人在同一入口引用作答，仍按原路径成为它的输入。其他情况下答复只是证据：条件记下 `matched.kind=answer` 和那条消息的事件 ID，Work 立即醒来，信号的 `answers` 给出原话，`matched.from` 给出是谁说的。那条消息照常有自己的回合，不会变成这项 Work 的输入，也不给说话的人控制它的权限。

| 情形 | 处理 |
| --- | --- |
| 问题和答复在另一个会话 | 只读被引用的那一条，来源由登记过它的等待证明（`cites_answer`） |
| 答复先到，等待后登记 | 登记时按问题查已有的引用答复，从最早一条起立即交付；已交给过这项 Work 的不再交付 |
| `all=true` 等几个人 | 各自命中，凑齐才唤醒 |
| 被问的人没引用或引用错了 | 他的回合用 `manage_task(action=resume, id, event_id)` 交给原 Work，返回 `answered`；已经自动交付过的返回同一结果。没被问到的人仍是 `resume_work_not_authorized` |
| 答复被撤回 | 信号写明原文不可读 |

见[被问者作答用例](../../tests/integration/test_asked_person_answers_e2e.py)。

根 Work 单独等 message 或单独等 question 都会呈现 `waiting_user`，查绑定才能区分。App/ACP 未引用来信按提问限制、当前入口和登记水位先筛选，再判唯一，准备完成后提交时重查。可暂交唯一合格的普通消息等待，仍作为插话，不能替代指定问题的引用。见[问题归属用例](../../tests/integration/test_work_receipt_wait_e2e.py)。
直接引用只满足 all 中一部分时，回答证据和整句处置共用原输入与普通接纳。即使只剩计时器，整句仍能在发言入口接手。若 A 先获执行，由 A 处理。若已交接，A 在条件齐备后只读当前仍获准的回答证据，按原来源核权。证据本身不能再作为 A 发起 start 的交办事件。群旁观不带来独立接管。见[竞态与撤回](../../tests/integration/test_work_reply_partial_e2e.py)。
同时接收会话输入与子结果时，在 `for` 中同时列 `message` 与 `run`（默认任一命中即唤醒）。
等待是一次性的。默认任一条件命中即结束整组等待，其余条件不会单独保留。仍依赖未完成子任务且当前没有可执行步骤时，按原 ID 等待剩余结果。

只需到点提醒时，单独等 `at` 或 `seconds` 即可，正常聊天有自己的入口。只有新消息本身也应唤醒这项工作时才加 `message`。例如同时等来信和 14:50，来信先到就会消耗整组等待。唤醒信号的时间条件保留原 `due`，并给出能表示为带时区时间的 `at`，也可查 `get_tasks(id)`。若提醒仍有效，已到点就执行，尚未到点则用原 `at` 重新登记。见[等待时间回放](../../tests/integration/test_wait_time_view_e2e.py)。
`all=true` 等全部条件满足，局部命中留在原绑定中。可选的 `deadline` 只约束这次等待。调度检查时若条件已经满足，交付命中的信号。到期仍未满足才交付超时，不会再单独唤醒一次。没有隐式 90 秒有效期。绑定持久化在
`runtime_work_waits`，带 Work ID、generation、主体、事件水位和唯一调用键。消息入口、
插件发布事务与 WorkScheduler 的时钟分别交付信号；命中时同事务登记原 Work 输入并入队，
不创建第二项 Agent 工作。超时向原 Work 交付明确结果，
不视作同意。插件必须显式设置 SDK 的 `resume_waiting_work`，否则维持原通知和新轮行为；
命中原 Work 的事件不会同时启动独立的插件 Agent 轮。等待命中与输入只保存事件引用和匹配元数据；构造请求时按当前 canonical Conversation、generation 和可见性读取原账本正文，历史 matched.text 不再采用。

插件条件沿[发布入口](../../src/yuki/plugin_host/notification_entry.py)核对运行中的插件、当前授权、同一 Conversation 及真实 Presence。只有另一话题或另一私聊入口获准、授权缺有效入口时，登记即返回 `plugin_wait_target_not_granted`。同一已接纳调用重入仍核对原请求并沿原 wait 读取，不重新计时或申请新授权。

撤销发布资格时保留已发生的命中。任一条件可满足的等待只移除失去来源的未命中分支，保留原水位和时刻。只剩截止时仍等原定到期。全部条件必需而有分支失效，或已无条件与截止可等时，原信号交回一次 `plugin_grant_revoked`，失效条件保留未命中状态并注明原因。已到期或已命中优先按事实结算。重新授权不添加旧分支。启动仅复核原控制决定仍引用、原主体和代次仍有效、旧撤权与等待失效有同次写入证据的旧记录，证据不足的保留原状。

只等 `message` 不会因普通子任务完成通知而唤醒。完成结果持久化、父 Work 入队、模型实际观察和用户交付是分别发生的事实；命令完成通知不撤销已接纳结束决定，恢复仍可按原 complete 直接收尾；未读的子项结果会撤回 complete，见[结束决定与结算](#结束决定与结算)。用户交付以显式 `send` 的真实回执为准，完成通知不提供新授权。
AutomationWorker 只扫描未来安排、接纳唯一发生并结算真实结果。实际 Work 的等待
和信号由 WorkWaitRepository 与 WorkScheduler 沿原 Work ID 处理，不唤醒第二个步骤机，
也不因停放或迟到信号创建另一份 run。
信号到达不解锁 `suspended`：容量和来源失效等独立暂停原因不被信号覆盖，信号作为待处理
输入保留在原邮箱。控制面的原 Work 详情与等待详情
同时给出暂停原因、已到达信号及其输入状态、可用的原 resume/cancel 动作；显式 resume 消费原信号，
不创建新事件或新状态。
`get_tasks(id=…)` 的 `wait` 给出原绑定及条件。新 wait、明确 resume 或目标修改在原 writer 替换旧绑定，旧计时器不再唤醒新执行。
时间条件保留原 `due`，另附可填回 wait 的带时区 `at`。超出 datetime 范围时只有 `due`。

跟进外部状态时，Main 优先等现有执行或事件。只有单次查询时，可让一条命令持续观察，
在得到结果、观察源失联或遇到需要判断的阻塞时退出。Manager 通道中断只影响回执的取得，
恢复后仍认原运行。例如已配置 GitHub CLI 的环境可先记下提交，再用
[`gh pr checks <PR> --repo <所属仓库> --watch`](https://cli.github.com/manual/gh_pr_checks)。本人电脑上省略 `cwd` 时命令在主目录运行，不带 `--repo` 的 `gh` 会以非零退出并报 `not a git repository`；首次结果已带这段输出（[#891 复现](../history/experiments/agent-os-2026-12-17/a/README.md)）。自写循环若把查询失败当作仍在运行，运行时不解析其文本，只在原截止时间交付。
命令仍在运行时，原 Work 用 `wait(for=[{"run": id}])` 等 `run_command` 返回的执行，
醒来按同一 ID 用 `read_command` 核对退出码和输出。报 CI 结论前核对检查对应的提交与当前 HEAD。
缺少检查、取消、失联和旧提交成功都不能证明当前提交通过。命令观察仍会查询外部 API。
提醒、真实截止和没有可等来源时的复查保留原时间条件。命令先结束时，组合等待已交付，
Main 可从 `get_tasks(id)` 取回原 `at`，重新登记尚未兑现的提醒。

`uv run pytest -q tests/integration/test_command_watch_e2e.py` 将每个场景的实际提示片段、
脚本模型请求、模拟查询和原运行回执写到 `test-results/command-watch/`。
对照 `timer.json` 与 `watch.json` 时，模拟源都在第 870 秒变化，分别每 120 秒和 60 秒观察，
交付延迟按模拟时间计算。脚本模型没有提供商用量，未缓存输入为未知。

时钟轮询先分页只读观察等待条件、原 Work 终态及 Conversation/Work generation，
没有变化时不取得 SQLite 写锁。有变化的最多 128 个候选在短写事务中重新核验，
再更新部分命中、失效状态或向原 Work 投递；所属子 Agent 的状态取自原 Work。
输入准备修复与未引用媒体回收也先只读发现候选，空轮询不产生写事务。

### 终态与恢复资格

普通根 completed、cancelled 后不再恢复。failed 根仍可恢复或取消。未归档的 completed 工作者可附新要求接续，不重开已完成的祖先。
[protocol_refs_closed_work](../../src/yuki/runtime/protocol_schema.py) 在取消或没有工作者记录的 Work 完成时删除该项的 protocol refs，
GC 只回收失去所有者的对象。failed 及未归档的已完成工作者仍保留恢复依据。
放弃恢复时提交 failed → cancelled，只取消非终态后代，
failed/completed 后代保持原状态，它们的 refs 随根 Work 的工作者归档释放（根 completed 或 cancelled 满七天才归档；
failed 根连同整棵树的 journal、效果、输入、媒体与 refs 保留到 resume 或放弃，与没有子任务的 failed 根一致）；原失败码保留在
`runtime_work_recovery.failure_json`。`manage_task` 对非当前目标做 cancel/fail/resume 时，如果本次激活已经用
`get_tasks(id)` 读到它是 failed，普通 Work、子任务、委派记录和中性前台 resume 都以读到的 revision 核对，期间被其他入口改动则返回
`version_conflict`，不写入任何内容（委派记录的 cancel 在结束记录的写事务里核对，resume 在派发前的重开写事务里核对）。记录只在操作成功或重新读取成功时结束，冲突后不重新读取的重试仍会冲突。消息分页等详情读取失败时保留上一次成功读取的版本。
同一已付响应在配对前中断时，按原顺序从控制工具的 T3 回执恢复其读取和解除记录。旧激活的读取仅适用于这份未配对响应，新激活里的实际重读按新事实处理。没有读过或旧回执没有记录该观察时不猜版本，以调用时的当前 revision 执行。对所属[外部委派](../../src/yuki/external_agents/subtasks.py)，
带新要求的 resume 可按原会话接续 completed 或 failed。要放弃 failed 的恢复，先 cancel，交还会话再 release。
直接 release 仍处于 failed 的委派会在派发前被拒绝。范围外的超管放弃权限仅允许 failed → cancelled。
看门狗只在协议存储达到告警线或出现容量挂起时，在存储事实里列出持有字节最多的 5 个 failed Work（只含内部 ID、
revision、分类码、原因码、时间和字节），`exclusive_bytes`/`failed_only_bytes` 只是观察时的可回收估算或上界；
看门狗不取消，放弃由主人在普通轮里决定。
运行时异常让根 Work 进入 failed 时（不可重试的异常，没有已接受的生命周期决定；那一轮不交付），看门狗另开
`work_failed:{work_id}:{revision}`（[#675 任务书](../history/2026-11/Yuki-看门狗报告运行时异常失败Work任务书-2026-11-21.md)）。判据是
recovery 的 `exit_reason='failed'` 且 Work 的 `reason` 等于 `failure_json.code`：只有 `recover_failure` 在没有已接受决定时
把两者写在同一事务；模型自己的 `fail`（reason `failed`）、已决定 fail 后的辅助异常（reason 为空）、
工作者（结果交给父 Work）与委派记录（没有 recovery）都不报。管理端 fail 不写 recovery，通常不报；但若它作用于 resume 后、尚未有新响应的 Work，
且原因文本恰等于残留的旧失败码，就会被误报（概率未知）。facts 只含 ID、revision、分类码、stage、失败码、时间、模型请求数
和 `resume_blocker`（原执行链能否继续，为空表示可以），不含 goal 与 diagnostics。failed 期间 revision 不变，所以同一 Work
恢复后再失败是新的一次；Work 被恢复、放弃或删除后问题按清除计时关闭。与存储持有者列表各自独立，不去重。
本次范围（同会话、同代、同来源）里找不到的 failed Work，当前超管仍可用 `manage_task(cancel, id)` 放弃恢复
（[#673 任务书](../history/2026-11/Yuki-超管放弃跨会话代与群SELF的failed-Work任务书-2026-11-21.md)），包括旧会话代、群里的 SELF Work、
工作者和别人的委派记录。核验：本轮原 actor Person 当前是超管（reader 先核，写事务内再核）；本轮是该人物自己的直接输入
（`principal_kind=person`、`origin=user_message`、有触发事件；QQ 等平台私聊、Desktop App 和 ACP 会话的个人消息都经
`AppIngress`/平台入站成为 `user_message`）；本轮会话是该人物的私聊（`kind=private`，Desktop App 与 ACP 会话也是）；
Main 激活且不在任何 Work 中（本轮已登记自己的任务、工作者或之后的激活都不算）；激活租约仍有效；写事务里先核
`get_tasks(id)` 读到的 revision（没读过用写事务里读到的），再核目标仍是 failed，然后走 `manage_work` 的 CAS。
只开放 failed → cancelled，resume/fail/release 维持原范围与原错误。目标的归属、来源、会话和 generation 不变，
原因写固定码 `superuser_abandoned`，不写模型的 `text`。非超管得到原错误；超管在 Work 中调用返回
`superuser_abandon_direct_only`（提示另起一句直接说）；不满足来源或会话条件返回 `superuser_abandon_private_only`；
读到的 revision 已变返回 `version_conflict`；目标不是 failed 返回 `superuser_abandon_failed_only`；都不写入。工具声明不变，只认完整 UUID。工作者显式归档与 canonical 隐私清退沿各自合同处理。
表情原件、标签和索引沿共享沙箱文件维护，不在主业务库领取分析租约。Work 激活的有效期在执行
数据库语句时核验；等待写锁期间到期的旧租约不能续期或提交状态。

## 持久化与验证

同一个 Database 的业务和诊断写入共用 FIFO owner，先排队，再取得连接并开始
`BEGIN IMMEDIATE`。owned 读取使用 `read_session()`，不 autoflush、不自动提交；组合操作
显式复用当前 writer session。历史扫描、分词、文件和外部工作在 writer 外完成，当前 writer
只核验选定来源、真实身份、租约和原始回执，并提交完整原子单位。

付费响应发布仍保留原 stage/finalize/journal。仅已确认未提交的 BUSY 可重备同一份纯数据库
发布；commit 未知不回到模型或工具重放。工具结果保存实际提交三态和原错误阶段，错误展示
不把已确认提交改成未提交。跨入口的 client input 在发布 writer 中重新核对原事件、邮箱和 Person。

既有迁移保存自动化创建调用键、历史发生与累计计数；0110 只发布干净未来定义，旧执行记录存档。
0071 为 SELF 自动化增添可判别创建者和唯一调用键，并增添 SELF 时区、Work 等待绑定与
插件恢复选择字段；原 Person 任务和运行回执不重建身份。
同一 Host 调用重放和并发提交只登记一次，参数冲突明确拒绝；同事件的两个合法调用不合并。
创建调用恢复只认原调用键、原参数和领域回执，已确认结果先于新 schema 校验读取。
同一事件的不同合法调用不合并，不以自然语言或结构等价查询代替原创建回执。
迁移保留既有 run、Work 的消耗与旧步骤原件；缺恢复所有者的旧 SDK/自动化 work 明确暂停并保留原因。
迁移不重跑旧日记、不清除原 work、artifact、预算或交付回执。

V6 迁移链从 `0064` 接到 `0066`（autonomy 接纳和反馈）→
`0067`（SELF 工具证据及自省独立回执水位）→ `0068`（内部引用事件）→
`0069`（Social 发送回执的内部事件关联）→ `0070`（无来源机会与讨论线程）。
SELF 工具证据沿原真实执行来源归属，不通过假聊天事件进入 Memory。
定时来源可用已保存的发生、原 Version 和 SDK 执行锚点；0111 退出早期 event/run
二选一的来源 CHECK。自省迟到回执按原 run 的独立水位续读。

新发送成功的 Social 回执与其内部出站事件在同一短事务中关联。恢复投影只按回执的
`event_id` 查询并核验会话、来源与因果关系，不按平台消息编号或时间窗口反查。
旧回执没有内部关联，或原事件因隐私清理而不存在时，保留成功状态并明确正文不可用；
不能据此补发或从当前调用参数伪造已发送正文。

验收比较两个 Provider 协议的实际 messages/input、工具和原生工具；统计命中率需要 Provider
真实指标。离线请求回放可证明协议前缀，不等于真实缓存命中率；指标不可用标记未知。

本地已对照 SELF 的 Responses / Chat Completions 真实序列化输入，以及 Responses 原生工具
声明；长执行跨越多次请求时继续原 Work，恢复前缀不改写。这不替代 T20 真实 QQ、生产
缓存和长期参与效果验收。Jev 合成 smoke 只提供协议及样本分歧证据，不是独立人工准确率。


## 统计故障与未接纳轮次

模型调用统计是观测数据，不是执行预算或副作用回执。统计写入抛出数据库异常时，
保留 Provider 已返回的结果；模型请求失败时，统计异常不能覆盖原始模型异常。
成功请求之后的可丢统计身份校验或编程错误同样只记固定类别和缺样，保留成功响应、
不重跑模型；实际 dispatch 身份/权限、预算、journal 与效果回执失败仍按原合同阻断。
任务取消及 SystemExit/KeyboardInterrupt 照常传播，不承诺
取消或进程终止时仍能交还、持久化已经收到的 Provider 响应。

生产统计由调用任务冻结原可信身份、时间和 trace 根已捕获的 privacy generation，
有界快照入原共享队列；锁外编码与 SQL 准备由同一个空 Context 消费者处理，
来源/隐私条件在最终 INSERT 原子核验，不逐条建立独立来源 reader。
没有原 trace/privacy 来源的直接 queued record 丢样，不在模型成功后重新捕获删除代次。
同步 writer=None 的独立调用保留原即时 API。模型返回和并发名额释放不等待可丢准备或写锁。数据库聚合只代表已经落盘的样本，队列中仍可能有待写记录，
不能宣称完整命中率。入队拒绝、异步写入失败及关闭丢弃通过内容无关日志和诊断 health
报告 coverage_incomplete；报错可能发生在真实提交后，不把失败次数当作确定缺失数，也不重试
结果未知的 INSERT。容量、隐私删除围栏及生命周期见 [执行过程查看](execution-trace.md)。
预算、授权、请求检查点和工具回执仍按原持久化合同失败关闭。

ModelInvocation latency_seconds 的新成功/失败样本统一从完成路由/归一化后、进入
Provider 调用等待前计到调用及结果准备完成，含 Provider slot 等待、guard、重试和响应处理；
成功样本不再直接使用协议自身的 complete latency。ChatResponse.latency_seconds 保留各协议
原兼容定义。完整 logical call 与 cancellation 通过 version=1 的 model_phases 观测，旧统计
没有分段/版本时不可推断新阶段；取消仍不新增虚假的成功统计。互斥/嵌套计量见
[执行过程查看](execution-trace.md)。

### 根 Work 选择顺序

[WorkScheduler](../../src/yuki/runtime/work_scheduler.py) 先修复输入、回收资源，再按 Conversation 轮转选择候选。
维护失败单独报告。当前并发最多 8 个会话，同会话不重复，忙碌、未到恢复时间或不符合来源的候选不占空位。
同会话默认取 `updated`、Work ID 排序的首项。若有就绪输入，优先消息，再选控制与子任务，同级按输入 ID。
实际越过首项后，该会话下一次取最早可运行项。轮转游标和偏好只在内存中影响顺序，不改变租约、恢复时间与资格。

尚未接纳工作的普通聊天，Provider、配置、容量、校验和内部异常保留原日志、
ProcessResult 原失败原因及 TURN_CLOSED，不因异常自动向 QQ 插入固定报错。
工具失败仍按原工具结果交回模型；模型请求失败不另外购买一次请求来解释错误。
旧 detached sandbox continuation 的 claimed 状态由 0116 一次性迁移为 blocked；
保留原 request/run ID、次数和执行回执，启动不再重复清理。
没有持久恢复所有者时不自动重放；有 Work 时由原 supervisor 保存真实状态和恢复事实。
发送或存储未知仍保持未知，不因删除通知改成成功。

## 执行诊断

[执行过程查看](execution-trace.md) 在共享执行器和协议 HTTP 边界记录逐次请求、
Provider 实际返回的可读思考、重试与单项工具结果。逻辑 turn/model 不再复制整份正文，
空 Provider 结束与重复工具批次诊断删除。它独立于覆盖/回收的恢复 journal，
没有重放、预算重置或发送权限。Chat 在组装历史和 Memory 前绑定诊断删除代次，
隐私删除后旧调用不能再写回旧上下文。
诊断数据库/编码失败只报告 coverage_incomplete；取消及进程终止照常传播，
不承诺取消时仍能保存或交还已收到的响应。过程记录复用上述有界诊断队列，
异步提交失败由诊断日志和 health 报告；轮次结束标记只反映当时已知的记录缺口。
诊断可以丢弃，不建立额外持久恢复状态，也不替代任何真实效果回执。

LENGTH 截断保留已付费响应并以 incomplete 失败收尾，不自动购买下一轮纠正请求；截断的本地工具调用不执行，先配对 non-execution 回执并保存在 `paired` journal，明确 resume 沿原 journal 继续。受支持的 Provider pause 仍按原 checkpoint 续接。

只有执行器确认各跳未受理的可重试失败才由 WorkScheduler 按 2/10/30 秒重排，没有经验次数上限。连接失败、连接池等待、代理拒绝、限流和 5xx 适用条件见[传输判据与冷恢复](model-providers.md#传输超时与断连)。实际费用须另核。

读超时、504、回复中途断开和明确报告正用量的拒绝保留 `dispatched`。原输入在确认后留作材料，不能单独触发重购。崩溃后按原派发的输入 ID 区分旧材料与新交办，只有新增业务输入才沿新链继续。确定收到的失败响应（如 Gemini `MALFORMED_FUNCTION_CALL`、截断）配对后保留 `paired`，可明确沿原 ID 继续。failed 根 Work 由看门狗报告（#789）。
