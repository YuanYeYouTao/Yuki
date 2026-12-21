"""Work 唤醒首请求的缓存布局：真实分块请求与 #845 离线对照。

分块接续失败清单（先于本次适配）：
* W1  记录布局时丢了分叉点，H、稳定材料、X、动态段、触发和追加输入不符合实际 HTTP 顺序；
      为调整缓存断点修改了公共原件，或 X 抢走 H 的断点。
* W2  分块重组丢失或重复真实回执，较早回执混入未决段，未决集合、已结次序或状态与数据库不符；
      不能靠从数据库补进缺失项让测试通过。
* W3  动态段遗漏未结束子项、错误地列出已结束子项或混入另一棵树；冷重放只比较了旧版合成材料。
      同一快照只改时钟时，工作材料跟着一起变化，或发送时仍沿用上次激活的时间。
* W4  把离线还原的单块基线误当成实际发送或拿它和真实链尾相比；原有单变量对照失效。
* W5  多次穿插时丢掉中间的 X，或把新批次挪到已经读过的旧聊天前。多条材料可以共用
      一个公共位置；两次追加的聊天之间也可以恰好有一批回执，最后一批之后仍可追加聊天。
* W6  多个插入位置让 H 的断点跟着新聊天移动，旧聊天断点丢失、重复，稳定材料末尾
      丢失断点，或修改了逻辑公共历史。消息比较默认不核对断点，必须单独核实。

下文 cur 与各变体沿用 12-15 对照口径，从实际传出的材料还原旧版单块顺序。
physical、prev_close、L0、L8 与 HTTP 校验使用当次真实请求。

依据 issue #845 第 4 条与 docs/history/2026-12/Yuki-Agent操作系统与自主接续任务书-2026-12-15.md
§4 第 3 条。当时唯一的 src 改动是 F11：start_subtask 回执不再强设 pending。
结论见 docs/history/2026-12/Yuki-Work唤醒首请求缓存布局实验-2026-12-15.md。

Main、Work、内建工作者、Social、WorkScheduler、Gemini 与 Responses 生产适配器、执行器、
诊断写入和 SQLite 都是真实的。只在 HTTP 边界脚本化模型回复，命令 Manager 是本地 Unix
socket 桩。运行资料的 current_time 由测试的虚拟时钟提供。不调用真实模型，没有付费请求。

先列情形（每个都跑 gemini 与 responses 两种协议）：

* L0  同一数据库快照与冻结时钟，两次重放同一次唤醒，首请求的 HTTP 请求体与 Host 协议项
      必须逐字节相同。第三次只把时钟推后一分钟，记录第一处差异。
* L1  无新聊天，上一激活只登记 wait。压缩后再测一次。
* L2  期间有插话。(a) 与 A 无关的闲聊 X 进入公共历史；(b) 插话纠正 A 的要求，前台用
      manage_task(resume, id, event_id) 交给 A，A 立即被唤醒。
* L3  同一回执更新。A 的 run_command 回执由 Manager 回报，从 running 结算为 succeeded。
* L4  增加回执。窗口未满时加一条；新增一条未决回执；一次加 24 条把窗口填满；窗口满后再加一条，
      最旧项滑出。
* L5  公共压缩（/ai compact），分别看 A 与 B。
* L6  交替处理其他 Work。同一会话有两个根 A、B，按 A→B→闲聊 X→A→B 唤醒。每次同时和同根
      上一请求、相邻请求、此前任意请求比较，不能只比相邻两次。
* L7  长间隔。30 天后唤醒，只记录位置，不推断服务端缓存是否仍在。
* L8  未配对精确恢复。唤醒中已付响应的调用未执行即中断，重开同一数据库后恢复。恢复请求只在
      原链末尾追加，原请求的字节不变，不重新购买原请求。
* 另外两项。A 委派五个内建子 Work，错峰交回，其中一个先 wait 再被唤醒，核对子项沿私有原链
  追加。授权撤回指遗忘一位无关人物，全库隐私代次前进，自动装配隐藏 context_note。
* 每个情形另核对它确实发生，否则实验什么也没量到：回执由未决转结算、窗口为 32 加未决、
  子项结果卡进入唤醒、撤回后 context_note 变化、压缩后旧 H 不再是前缀。

每次唤醒首请求记录以下内容，不存正文：
事件数量；段名序列与各段字节（system、history、runtime_context、unobserved_round、
material，material 再细分 header、execution_evidence[i]、tail，以及 host_other、
trigger、current_input）；与同根上一请求的第一处差异（段名、段内序号、偏移）；与上一链
收尾请求、同根上一请求、相邻请求、此前任意请求的共同前缀（字节、条目）；本地估算 token。
位置分 Host 协议项与真实协议序列化两套。真实协议序列化用 gemini 的 content/part 和
responses 的 input 项表示。

离线反事实只在抓到的请求上重排，再用同一个生产适配器重新序列化：
a1 运行资料整块后置；a2 只把 current_time 移到末尾；b 证据按稳定键升序，分 effect_key、
创建时间（窗口 32）和创建时间（不设上限）；c 只带与同根上次不同的证据项；d 删重复投影，
分别删与未观察轮同 effect_key 的证据项、删与根相同的 work_id 字段、两者都删。
四种布局与回执窗口策略分开比，分别是旧版、仅移动态材料、工作期间固定会话公共前缀、逐根保留
公共边界。后两种装配为 H、当前 Work 稳定材料与已结算回执、边界后可见新聊天 X（原序、恰好
一次）、未决回执、未读工具结果、时间、本次触发。旧 H 逐字节仍是当前公共投影的前缀时才复用，
否则用最新合法组合。另记两行组合，不计入四种布局：逐根边界＋已结算回执按创建时间升序，
窗口 32 与不设上限各一行。
每个对照都核对是否丢失未决 effect_key、最新更新的 effect_key、补充要求、U 的原 effect_key。

失败情形（对现行行为的回归保护，必须通过）：

* F1  任一未决 effect_key 不在唤醒首请求中。
* F2  最新更新的回执不在唤醒首请求中。
* F3  已交给 A 的补充要求在之后某次唤醒中缺失，包括公共压缩之后。
* F4  重组唤醒缺少未观察轮，或其中调用不带原 effect_key。
* F5  journal 重发。Work 计量与实际请求、调用不符，或同一调用写出两份回执。
* F6  工具声明在主 Agent 请求之间变化。
* F7  私有材料出现在公共历史或普通聊天请求中，包括工作材料、未观察轮、context_note 原文。
* F8  L0 两次重放不逐字节相同。
* F9  L8 恢复请求换链、改写原请求的任何字节或重新购买；子项再次激活不沿原链追加。
* F10 离线重序列化与生产适配器实际发出的请求体不一致，测量方法失效。
* F11 start_subtask 已正常返回，父项里这条回执仍为未决：占据每次唤醒的未决尾部、子项交回后
      仍不结算、Desktop 步骤一直显示 running。子项自身状态只经 subtask_id 读取。另以下任一即失败：
      子项归属错：startA-c{i} 的启动回执不是恰好一条，或其 Desktop 步骤的 subtask_id 不等于场景为
      CHILD_GOAL_{i} 创建的真实子项 ID（只在内存中比对，不以非空代替）；产物泄漏随机 ID：
      checks.subtask_steps 只记子项序号、状态、pending 与归属布尔值，同一提交两次运行的产物应逐字节
      相同（runs_sha256 一致）。

F2 取整棵 Work 树最新更新的回执，不只取窗口内。F4 要求未观察轮每个调用的 effect_key
是该调用自己的原回执。产物另列 scenarios_missing，某个用例中途失败或未运行即不算通过。

位置、字节和反事实收益只写入产物，不设阈值。共同前缀有两套口径，分开记录。bytes 是可复验
的保守估计：停在字母数字中间时退到上一个非字母数字字节之后，使随机标识偶然同前缀不计；
first.offset 是规范化项内真实的第一处差异字节，conservative_offset 是对应的保守值。请求链 ID
由固定种子生成，回执的 effect_key 与生产一样随机排序，又能逐次复现。

产物是 test-results/work-wake-cache-layout-e2e.json，含 scenarios_passed、
all_scenarios_passed、源码修订号与 src 补丁摘要。即使断言失败也会写出。runs_sha256 是各协议
运行结果的摘要，用来比较两次运行是否一致。

复审补充。结果记为 review: 前缀的情形，确定性夹具记在 runs.fixtures 下。产物仍不存正文。

R1 变体混杂
* L_dyn 即 _boundary_layout(cap, None)：H 整段在前，不复用旧边界，X 留在 H 原位；未决回执与
      L_root 一样拆到动态尾部。因此 L_dyn 与 L_root 只差 X 的位置。
* R1a 没有新聊天 X 的唤醒里，L_dyn 与 L_root 的装配必须逐项相等。必须至少有一个“有未决、
      无 X”的唤醒，否则没覆盖到。
* R1b 单变量对照，排布与排序分开比。cur→L_dyn 只改排布：非证据消息多重集合相同、证据键集合
      相同，且每个证据块都保持原证据序列中的相对次序。L_dyn→L_root 只改公共边界：除 H/X 外的
      段序列与证据键序列都不变。L_root→L_root_b、cur→b_created32 只改排序：段序列与证据键集合
      不变。L_root_b→L_root_b_all、b_created32→b_created_all 只改窗口：小窗口的键是大窗口键
      序列的有序子列。任一对改了不止一个因素即失败。

R2 计量口径
* R2a 确定性夹具（时间只差一分钟；长的无分隔标识）：host 与 wire 的 first.offset 必须等于
      真实首差；conservative_offset 与 _common 不大于真实首差，同样输入两次结果相同。
* R2b F10 比较的是 _wire_units 的规范化协议项（去掉缓存标记，键排序后的 JSON），天然看不见
      原始 HTTP 字节的差异。夹具把这条本质限制固定下来：原始字节不同（键序、空白、缓存提示）时
      规范化项仍可相等。真实运行另做独立核对：用 httpx 离线编码的请求体与实际 HTTP 字节逐字节
      相等。两者分开记录，原有规范化指标不变。
* 所有字节、前缀和 token 估算都只是本地代理，不代表服务端真实命中、模型质量或支出。

R3 S7 精确还原
* 模拟矩阵复用 E2E 抓到的 A2 的 H 和 A3 新增的 X（纯文本消息），在其上模拟当前合法投影：
      H 不变加新聊天；改写 H 中一条；撤回 H 中一条；按可见权限隐藏 H 中另一条；按可见权限隐藏
      X 中一条；调换 H 中相邻两条。隐藏只是从投影中去掉该消息的模拟，不是真实 ACL 判定。
      以 A2 的 H 为旧边界，用同一个 _boundary_layout 装配。以下任一即失败：H 与 X 的拼接（顺序
      与内容）不等于模拟投影；切点仍有效却没复用，或已无效却没退回当前合法历史；被改写、撤回或
      隐藏的原文出现在装配中（前提是该原文不在非历史段）；前提不成立（A2 的 H 不是 A3 的前缀，
      X 为空，或 H 中没有三条只出现在历史段的消息），即什么也没量到。
* 真实运行中，每次唤醒的每个变体，system/history/x_chat 的拼接都要与当前公共投影逐项相等，
      不只数 CHAT_X。真实压缩后，A17 的四种边界与 B3 的逐根边界都不再有效；L_fix 共用的
      会话边界已在 A17 更新，B3 应复用它。A15 的 context_note 非空且含
      NOTE_MARK，A16 遗忘后为 null，A16 的所有变体都不含 NOTE_MARK。
* 合成样本中 A、B 的开始消息（START_A、START_B）在开始请求里是触发，边界停在它之前；它进入
      历史后是该 Work 自己的输入，不算 X。只认这两条脚本消息，不是一般规则。
* 未测范围：真实权限判定与撤回链路（这里只在抓到的消息上模拟投影）、图片与媒体、缓存提示
      （_strip 去掉）、生产存储、pause。

R4 独立核对
* R4a F2 在同一快照的 times 全量上按仓库排序 (updated, effect_key) 求最新，再查是否在请求里，
      不从已投影的窗口求最大值。确定性夹具中窗口外有更新项时 _latest 必须指向它。
* R4b 关键状态。A5-run 的回执在 A6 未决、A7 已结算，两次材料中该项不同，数据库里
      receipt_json 的 outcome.pending 也不同（effects.state 列不表示结算，只记录不判定）。
      每次唤醒材料中的每项都等于同一快照全量查询中的同键事实。
* R4c F4 之外，未观察轮中每个调用的 call_id 还须属于同根上一次激活。
* R4d F7。B 的所有主请求（含材料全文）都不含 A 的 NOTE_MARK。
* R4e _captures 按记录快照时的已发请求数，取首请求之前最近一份同 Work 快照，不按同键序列
      逆序匹配。该快照的窗口键序列必须等于材料中的证据键序列。确定性夹具中有两份键序列相同、
      状态不同的快照时，必须取到前一份。

R5 补充对照（issue 未完成项：仅后置高频变化字段、相同回执稳定输出、分离变化项）
* L_dyn_b 即 L_dyn 再把已结算回执按 (创建时间, effect_key) 升序：H 与 X 照现行公共投影整段
      在前，X 不后移，未决块与 L_dyn 相同，窗口 32 不变。L_dyn→L_dyn_b 只改排序，
      L_dyn_b→L_root_b 只改公共边界，用来把 L_root_b 的收益在排序与 X 后移之间拆开。失败情形：
      R5a1 L_dyn→L_dyn_b 不止改排序（段序列或证据键集合变化，含出现 x_chat）；
      R5a2 L_dyn_b→L_root_b 不止改边界（除 H/X 外的段序列或证据键序列变化）；
      R5a3 L_dyn_b 的已结算块不按 (创建时间, effect_key) 升序，或键集合与 L_dyn 的已结算块
           不同，或未决块与 L_dyn 的未决块不逐项相等；
      R5a4 没有 X 的唤醒里 L_dyn_b 与 L_root_b 装配不逐项相等；
      R5a5 前提不成立：没有一次唤醒 L_dyn_b 与 L_dyn 不同（排序从未起作用），没有一次唤醒
           L_dyn_b 与 L_root_b 不同（X 从未后移），或没有不含 X 的唤醒，即控制对什么也没量到。
* c_required 即 c_changed 再带回必需项：与同根上一首请求不同的证据项，加全部未决项与同一
      快照全量回执中 (updated, effect_key) 最新的一项，保持旧版证据次序，材料头、U、补充
      要求、触发、本轮输入都不动。只取本快照的现行事实，不引入过期回执或新存储。失败情形：
      R5c1 c_changed→c_required 或 c_required→cur 不是只增删证据项（段序列变化，或小者不是大者
           证据键序列的有序子列）；
      R5c2 c_changed、c_required、L_dyn_b 的任一证据项不等于同一快照全量查询中的同键事实；
      R5c3 前提不成立：没有一次唤醒 c_required 省略了证据项，或没有一次唤醒带回了 c_changed
           丢掉的项。
* R5x 除原始 c_changed 外，任一变体在任一唤醒丢失核对项（未决、全量最新、补充要求、U 原键、
      X 恰好一次）。c_changed 的丢失照常只记录。R5a1、R5a2、R5c1 计入 R1b 的单变量核对。
* R5w 窗口回执缺失与“丢必需项”分开记：每个变体逐次记 window_receipt_missing（本快照窗口内
      回执的键不在请求中的条数），summary 记 wakes_missing_window_receipts。它只是测量，不并入
      losses，R5x 不因此放宽。以下任一即失败：旧版 cur 在任一唤醒有窗口回执缺失（测量失效）；
      c_changed 或 c_required 任一唤醒的缺失数不等于该唤醒省略且键未在本请求他处出现的条数。
* 产物 review.R5c 逐次记带回与省略的条数、比 c_changed 多带回的条数、相对旧版省下的规范化
      字节、被省略项的键是否仍经 U 等出现在本请求中、上一首请求是否在另一条链；summary 旁的
      controls 记每个控制对的 ΔT、ΔA。c 判定“变化”比的是同根上一份未经删减的基线（还原旧版首请求的
      材料），不是上一次删减后的请求，所以不能假定被省略项曾出现在任何已发的删减请求里；本请求
      看不到它们的状态与证据。模型不靠它们能否完成工作、判定“与上次不同”所需的额外查询及其代价
      都没有实测。字节是本地代理，不是付费；只写入产物，不设阈值，不据此声称可以无代价删历史。

R6 真实未决跨过 32 窗口。F11 修复前 start_subtask 启动回执被强写为未决，五个子项交回后仍占窗口外；
修复后它们不再未决，窗口外装配改由一个真实未决执行来量。
startA 已有的委派批次里加一个 run_command（startA-hold），复用 Manager 桩回报 running，此后不再
结算；不增加模型请求。它在 A1 位于最近 32 条之内，A8 起被新回执挤出，只因真实未决仍被装配。A5-run
照旧 A6 未决、A7 结算。判定只用同一份独立快照：effects 行的 (updated, effect_key) 与 receipt_json 的
outcome.pending，以及全量回执中的 tool 名；不读装配结果，不依赖 start_subtask 是否未决。失败情形：
* R6a 任一 A 唤醒中 startA-hold 不是本快照的真实未决：outcome.pending 不为真、不在 only_unresolved
      中，或其 tool 不是 run_command。
* R6b 没有跨窗口：A1 时 startA-hold 不在最近 32 条之内，或 A8、A9、A17、A18、A19 时仍在其中。
* R6c 窗口外不可见：任一 A 唤醒的材料证据缺 startA-hold。
* R6d 窗口按独立快照判：任一唤醒的证据键集合不等于“最近 32 条 ∪ 快照中全部 outcome.pending”，
      或条数不等于最近条数加窗口外真实未决数。原有 A8、A9 的 32+evidence_pending 仍同时成立。
* R6e A17、A18、A19 的快照中没有 outcome.pending 为真的回执。F11 保证启动回执不在其中，R1a 的
      “有未决、无 X”与这里计的因此都是真实执行。
* R6f Manager 桩收到的不是恰好 startA 与 A5 两次调用，或 A5-run 的结算波及 startA-hold（由 R6a 在
      A7 之后继续核对）。

R7 未结束子项 ID（F11 回归：修复前 5 条假未决的启动回执碰巧提醒父项还有子任务；只修 F11 时 A8、A9
的请求里没有任何子项迹象，父项可能直接 finish，迟到结果不会重开它）。重新装配的 Work 材料应从现有
事实投影本 Work 未结束后代的 ID（unfinished_subtask_ids，空时不加），状态按需 get_tasks 查询；不加
finish/wait 门槛、不存新状态、不把启动回执重新当未决。真值在每份快照时独立读取：全部 Work 行按
parent_work_id 求本 Work 的后代，取 state 不是 completed/failed/cancelled 的 ID。真实 ID 只在内存中
比对，产物只记条数、布尔值和信号类别。失败情形（两种协议）：
* R7a 任一唤醒的字段与真值不等：缺 ID、多 ID（含已交回、B 根或本 Work 自身）、重复；字段是否
      出现按 "unfinished_subtask_ids" in material 判，真值为空时出现即失败（null、空列表都算）。
* R7b 顺序不稳定：列表不按子项创建顺序（CHILD_GOAL_1..5 的派生次序）排列。
* R7c B 根隔离：B 的任一主请求含 A 的任一子项 ID。
* R7d 情形未发生：A8、A9 的真值不是 5（全部未交回），A9–A14 的真值不是随交回 5,4,3,2,1,0 递减，
      或压缩后 A17–A19 真值不为 0；即没有量到交回前后与压缩后。
* R7e 投影改变未决：任一快照的未决集合含启动回执（F11），或 startA-hold 不再是真实未决（R6a）。
* R7f 重放：L0 从同一快照两次重放（含 5 个未开始的子项）首请求不逐字节相同（F8），或其中字段的
      ID 集合不等于这 5 个子项。
* R7g 线索随变体丢失：除反事实 e_no_unfinished_ids 外，任一变体在真值非空的唤醒缺任一未结束子项
      ID（每变体记 unfinished_ids_missing，summary 记 wakes_missing_unfinished_ids；不并入 losses，
      主测量语义不变）。e_no_unfinished_ids 只从材料删去该字段，离线量“只修 F11、不投影 ID”时的
      线索损失：没有一次真值非空的唤醒缺 ID 即失败（反事实没量到东西）；缺多少只记录，其余 ID 可能
      仍经子项回执或结果卡出现。真实的旧版、只修 F11 与修正
      后三版对照由 R7 的逐次信号覆盖，反事实只是同一请求上的单变量补充。
产物 review.R7 逐次记 unfinished_truth、字段是否出现、是否等于真值、顺序、启动回执未决数和信号类别。
信号 ids 指字段非空；pending_start_receipts 指没有字段但有未决的启动回执；none 指两者都没有，不表示
请求里毫无子项迹象（例如启动回执本身、已交回子项的 ID 仍可能出现）。旧版、只修 F11 与修正后都能
核算，不为模拟旧版加产品开关。

运行完整性：F7 还要求真的抓到公共压缩输入（public_compactions_seen > 0），否则“压缩输入不含私有
材料”什么也没量到；故事用例最后登记 story_evaluated，缺失计入 scenarios_missing。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import random
import re
import shutil
import subprocess
import tempfile
import time
import uuid
from collections import Counter
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from sqlalchemy import func, select
from tests.conftest import MemorySender, build_harness, make_settings
from tests.integration.test_model_invocation_request_kind_e2e import Wire, chained, oracle
from tests.integration.test_work_foreground_e2e import _reopen
from tests.integration.test_work_wake_rebase_e2e import _strip
from tests.integration.test_work_wake_rule_e2e import _calls, _is_worker
from tests.support.canonical_identity import ensure_person
from tests.support.commands_and_chat_helpers import inbound
from tests.support.correctness_wire import KINDS
from tests.support.event_seed import seed_scoped_event
from tests.support.fixed_contract_fixture import bind_main_contract
from tests.support.person_forget import delete_person
from tests.support.runtime_execution import make_child_executor, make_work_resumer
from tests.support.social_identity_cases import social_env
from tests.unit.test_history_dispatch_ownership import retry_due_now

from yuki.client_api.work_projection import public_step
from yuki.domain.conversations import ConversationScope
from yuki.domain.messages import ChatMessage, ChatRequest, ChatResponse
from yuki.identity.db_models import CanonicalPersonModel
from yuki.llm.base import LLMUnavailableError
from yuki.llm.fake import FakeLLMProvider
from yuki.model_runtime.capacity import estimate_request_tokens
from yuki.persistence.database import Database
from yuki.persistence.people_repository import PeopleRepository
from yuki.runtime.effect_outcomes import historical_evidence
from yuki.runtime.work_control import WORK_CONTROL_NAMES
from yuki.runtime.work_repository import WorkRepository
from yuki.runtime.work_scheduler import WorkScheduler
from yuki.runtime.work_schema_v1 import effects, work
from yuki.runtime.work_session import WorkSession
from yuki.runtime.work_wait import WorkWaitRepository
from yuki.services.turn_transcript import TurnTranscript

PROTOCOLS = ("gemini", "responses")
ROOT = Path(__file__).resolve().parents[2]
ARTIFACT = ROOT / "test-results" / "work-wake-cache-layout-e2e.json"
RESULTS: dict[str, Any] = {}
HOUR = 3600
BASE = datetime(2026, 12, 15, 1, 0, tzinfo=UTC)
HISTORY = "HISTORY_FACT shared earlier discussion; " * 120
CHAT_X = "CHAT_X unrelated weekend plan; " * 20
NOTE_MARK = "PRIVATE_NOTE_A keep the vendor quote private"
SUPPLEMENT = "SUPPLEMENT_A also compare the shipping fee"
PUBLIC_CHECKPOINT = "PUBLIC_CHECKPOINT: the earlier shared discussion is summarised."
EXECUTION_CHECKPOINT = "EXECUTION_CHECKPOINT: unexpected in this experiment."
PRIVATE = (
    "work_current_material",
    "work_unobserved_tool_round",
    "work_receipts",
    "work_live",
    NOTE_MARK,
)
RUN = "00000000-0000-4000-8000-000000000845"
HOLD = "startA-hold"
HOLD_RUN = "00000000-0000-4000-8000-000000000846"
ENDED = frozenset({"completed", "failed", "cancelled"})
OTHER = "30001"
CHILDREN = range(1, 6)
WORK_PARTS = {
    "work_unobserved_tool_round": "unobserved_round",
    "work_current_material": "material",
    "work_checkpoint": "checkpoint",
    "work_receipts": "receipts",
    "work_judgment": "judgment",
    "work_live": "live",
}
STABLE = {"material", "checkpoint", "receipts", "judgment"}
VARIANTS = (
    "physical",
    "cur",
    "a1",
    "a2",
    "b_key32",
    "b_created32",
    "b_created_all",
    "c_changed",
    "d_unobserved_dup",
    "d_root_work_id",
    "d_dedup",
    "L_dyn",
    "L_fix",
    "L_root",
    "L_root_b",
    "L_root_b_all",
    "L_dyn_b",
    "c_required",
    "e_no_unfinished_ids",
)
BOUNDARY = ("L_fix", "L_root", "L_root_b", "L_root_b_all")


def _source_patch_sha256() -> str:
    """Tracked patch, followed by each untracked source path, NUL and its SHA-256."""
    digest = hashlib.sha256(subprocess.check_output(["git", "diff", "HEAD", "--", "src"], cwd=ROOT))
    paths = subprocess.check_output(
        ["git", "ls-files", "--others", "--exclude-standard", "-z", "--", "src"], cwd=ROOT
    )
    for path in paths.split(b"\0")[:-1]:
        digest.update(path + b"\0")
        digest.update(hashlib.sha256((ROOT / path.decode()).read_bytes()).digest())
    return digest.hexdigest()


@pytest.fixture(scope="module", autouse=True)
def _write_artifact():
    yield
    passed = sorted(
        f"{kind}:{name}"
        for kind, run in RESULTS.items()
        for name, ok in run.get("scenarios", {}).items()
        if ok
    )
    failed = sorted(
        f"{kind}:{name}"
        for kind, run in RESULTS.items()
        for name, ok in run.get("scenarios", {}).items()
        if not ok
    )
    # A test that crashed or was deselected registers nothing; that is not a pass.
    expected = (
        "L0_identical_replay",
        "R7f_replay_unfinished_subtask_ids",
        "story_evaluated",
        "L8_unpaired_exact_recovery",
        *(f"wake:{label}" for label in SCENARIOS),
    )
    missing = [
        f"{kind}:{name}"
        for kind in PROTOCOLS
        for name in expected
        if name not in RESULTS.get(kind, {}).get("scenarios", {})
    ]
    ARTIFACT.parent.mkdir(parents=True, exist_ok=True)
    ARTIFACT.write_text(
        json.dumps(
            {
                "test": "tests/integration/test_work_wake_cache_layout_e2e.py",
                "issue": 845,
                "source_revision": subprocess.check_output(
                    ["git", "rev-parse", "HEAD"], cwd=ROOT, text=True
                ).strip(),
                "source_patch_sha256": _source_patch_sha256(),
                "unit": "UTF-8 bytes of Host message content / of sorted-key JSON per wire unit",
                "metric_scope": "local proxies over normalized items; not upstream cache hits, "
                "model quality or spend",
                "layout_scope": "physical, prev_close and cold replay use sent requests; "
                "cur reconstructs the pre-split baseline for offline comparisons",
                "scenarios_passed": passed,
                "scenarios_failed": failed,
                "scenarios_missing": missing,
                "all_scenarios_passed": bool(passed) and not failed and not missing,
                "runs_sha256": {
                    kind: hashlib.sha256(
                        json.dumps(run, ensure_ascii=False, sort_keys=True).encode()
                    ).hexdigest()
                    for kind, run in sorted(RESULTS.items())
                },
                "runs": RESULTS,
            },
            ensure_ascii=False,
            indent=1,
            sort_keys=True,
        )
        + "\n",
        encoding="utf-8",
    )


class VirtualClock(datetime):
    """The runtime-context clock; history keeps the stored event times."""

    hours = 0.0

    @classmethod
    def now(cls, tz=None):
        return BASE + timedelta(hours=cls.hours)


def _text(messages) -> str:
    return "\n".join(message.content or "" for message in messages)


def _notes(label: str, count: int) -> ChatResponse:
    # Same slot and text: the visible short-note block stays byte-stable.
    return _calls(
        *(("set_short_note", {"slot": 1, "text": "stable"}, f"{label}-n{i}") for i in range(count))
    )


def _shown_event(messages, text: str) -> int:
    (identity,) = re.findall(r"(?m)^#(\d+)>" + re.escape(text), _text(messages))
    return int(identity)


class Story:
    """One Conversation, the production Main/Work stack, scripted HTTP model replies."""

    def __init__(self, database, tmp_path, kind, monkeypatch) -> None:
        self.database = database
        self.tmp_path = tmp_path
        self.kind = kind
        self.label = "seed"
        self.scripts: dict[str, list[Any]] = {}
        self.labels: list[str] = []
        self.sent: list[dict[str, Any]] = []
        self.raw: list[bytes] = []
        self.layouts: dict[str, tuple[tuple[ChatMessage, ...], ...]] = {}
        self.forks: dict[str, tuple[int, ...] | None] = {}
        self.evidence: list[dict[str, Any]] = []
        self.roots: dict[str, str] = {}
        self.children: dict[int, str] = {}
        self.manager_calls: list[dict[str, Any]] = []
        self.answered: Counter[str] = Counter()
        self.calls: list[str] = []
        self.supplemented: dict[str, int] = {}
        # Seeded chain IDs: effect keys sort as randomly as production uuid4 keys,
        # yet identically run to run.
        chains = random.Random(845)
        monkeypatch.setattr(
            "yuki.services.turn_transcript.uuid4",
            lambda: uuid.UUID(int=chains.getrandbits(128), version=4),
        )
        # A whole-second origin: absolute wait times and deliveries keep fixed lengths.
        self.t0 = float(int(time.time()))
        VirtualClock.hours = 0.0
        monkeypatch.setattr("yuki.services.turn_execution.datetime", VirtualClock)
        finalize = TurnTranscript.finalize_initial

        def capture(transcript, public, host, current_inputs, *, fork=None):
            self.layouts[transcript.chain_id] = (public, host, current_inputs)
            self.forks[transcript.chain_id] = fork
            markers = [m.cache_breakpoint for m in public]
            finalize(transcript, public, host, current_inputs, fork=fork)
            assert [m.cache_breakpoint for m in public] == markers

        monkeypatch.setattr(TurnTranscript, "finalize_initial", capture)
        evidence = WorkSession.execution_evidence

        async def record(session):
            window, pending_keys = await evidence(session)
            repository = session.control.repository
            identity = session.control.current["id"]
            lease = session.control.lease
            every = await repository.effect_evidence(lease, identity)
            pending = await repository.effect_evidence(lease, identity, only_unresolved=True)
            async with repository.database.read_session() as reader:
                rows = list(
                    await reader.execute(
                        select(
                            effects.c.effect_key,
                            effects.c.created,
                            effects.c.updated,
                            effects.c.state,
                            func.json_extract(effects.c.receipt_json, "$.outcome.pending").label(
                                "outcome_pending"
                            ),
                        ).where(effects.c.effect_key.in_([item["effect_key"] for item in every]))
                    )
                )
                tree = list(
                    await reader.execute(select(work.c.id, work.c.parent_work_id, work.c.state))
                )
            # R7 truth: unfinished descendants from plain Work rows (no product query).
            below, frontier = [], [identity]
            while frontier:
                frontier = [row.id for row in tree if row.parent_work_id in frontier]
                below += [row.id for row in tree if row.id in frontier and row.state not in ENDED]
            assert pending_keys == {item["effect_key"] for item in pending}
            self.evidence.append(
                {
                    "work_id": identity,
                    "window": [item["effect_key"] for item in window],
                    "all": every,
                    "pending": [item["effect_key"] for item in pending],
                    "times": {row.effect_key: (row.created, row.updated) for row in rows},
                    # R4: the database state and the request count at snapshot time.
                    "states": {row.effect_key: [row.state, row.outcome_pending] for row in rows},
                    "label": self.label,
                    "sent": self.requests_sent,
                    "unfinished": below,
                }
            )
            return window, pending_keys

        monkeypatch.setattr(WorkSession, "execution_evidence", record)

    def respond(self, request):
        kind = oracle(request)
        if kind != "main":
            self.labels.append(kind)
            text = PUBLIC_CHECKPOINT if kind == "public_compact" else EXECUTION_CHECKPOINT
            return ChatResponse(text, 0)
        label = self.label
        if _is_worker(request):
            text = _text(request.messages)
            (index,) = [i for i in CHILDREN if f"CHILD_GOAL_{i} " in text]
            label = f"child{index}"
        self.labels.append(label)
        queue = self.scripts.get(label) or []
        if not queue:
            return ChatResponse("NO_REPLY", 0)
        item = queue.pop(0)
        response = item(request) if callable(item) else item
        for call in response.tool_calls:
            self.answered[label] += call.function.name not in WORK_CONTROL_NAMES
            self.calls.append(call.id)
        return response

    async def open(self) -> None:
        self.env = await social_env(self.database, self.tmp_path)
        async with self.database.immediate_session() as writer:
            (await writer.get(CanonicalPersonModel, self.env.person)).is_superuser = True
        self.provider = FakeLLMProvider(self.respond)
        self.settings = make_settings(
            self.database.url,
            runtime_work_enabled=True,
            enabled_groups_csv="20001",
            subagents_enabled=True,
        )
        self.router = self.env.router
        harness = build_harness(self.database, self.settings, self.provider)
        await self._bind(harness, self.env.service)

    async def _bind(self, harness, service) -> None:
        bind_main_contract(harness, self.tmp_path)
        chat = harness.processor._chat
        chat._tools.social_service = service
        service.runtime_config = chat._runtime_config
        self.wire = Wire(self.database, self.provider, self.kind)
        await self.wire.__aenter__()
        transport = self.wire.client._transport
        handler = transport.handler

        def keep_raw(request):
            self.raw.append(request.content)
            return handler(request)

        transport.handler = keep_raw
        chat.runtime.runner._models = self.wire.executor
        self.harness, self.chat = harness, chat
        self.repository = WorkRepository(self.database)
        self.sandbox = chat._tools.sandbox_client
        self.executor = make_child_executor(
            self.repository,
            chat=chat,
            config=chat._runtime_config,
            runner=chat.runtime.runner,
            load_tools=chat.runtime.runner.main_contract.definitions,
            sandbox_client=self.sandbox,
            sandbox_tasks=self.sandbox.tasks,
        )

    async def close(self) -> None:
        await self.wire.__aexit__(None, None, None)
        self.sent += self.wire.sent
        self.wire.sent = []

    async def reopen(self) -> None:
        await self.close()
        await self.database.close()
        self.database = Database(self.database.url)
        harness, self.router = _reopen(self.database, self.settings, self.provider, self.env)
        await self._bind(harness, harness.processor._chat._tools.social_service)

    def scheduler(self) -> WorkScheduler:
        chat = self.chat
        resumer = make_work_resumer(
            self.repository,
            ledger=self.harness.ledger,
            scopes=chat._conversation_scopes,
            turns=chat._turn_coordinator,
            router=self.router,
            config=chat._runtime_config,
            generate_self=chat.generate_self_initiative,
            generate_wakeup=chat.generate_main_agent_wakeup,
            bindings=chat.runtime.bindings,
            concurrency=chat._concurrency,
            settings=self.harness.settings,
        )
        scheduler = WorkScheduler(self.repository, resumer.resume, chat_admission_enabled=True)
        scheduler._last_reclaim = time.monotonic()
        return scheduler

    def wait(self, hours: float, call: str) -> ChatResponse:
        """Wait until ten minutes before the planned delivery, as an absolute time."""
        due = datetime.fromtimestamp(self.t0 + hours * HOUR - 600, UTC).isoformat()
        return _calls(("wait", {"for": [{"at": due}]}, call))

    def plan(self, label: str, hours: float, script) -> None:
        VirtualClock.hours = hours
        self.label = label
        self.scripts[label] = list(script)

    async def turn(self, label: str, hours: float, text: str, *script) -> None:
        self.plan(label, hours, script)
        await self.harness.processor.handle(chained(self.env, text, label), MemorySender())

    async def command(self, label: str, hours: float, text: str) -> None:
        self.plan(label, hours, ())
        env = self.env
        message = replace(
            inbound(text, message_id=label, user_id="10001", group_id="20001"),
            bot_user_id="80001",
            person_id=env.person,
            space_id=env.space,
            conversation_id=env.context.conversation_id,
            presence_id=env.presence,
        )
        await self.harness.processor.handle(message, MemorySender())

    async def wake(self, label: str, hours: float, *script) -> int:
        self.plan(label, hours, script)
        delivered = await WorkWaitRepository(self.repository).deliver_due(
            now=self.t0 + hours * HOUR
        )
        await self.scheduler().drain_once()
        return delivered

    async def drain(self, label: str, hours: float, *script) -> None:
        self.plan(label, hours, script)
        await self.scheduler().drain_once()

    @property
    def requests_sent(self) -> int:
        return len(self.sent) + len(self.wire.sent)

    async def child(self, index: int, hours: float, *, deliver: bool = False) -> None:
        VirtualClock.hours = hours
        if deliver:
            assert (
                await WorkWaitRepository(self.repository).deliver_due(now=self.t0 + hours * HOUR)
                == 1
            )
        await self.executor.run(self.children[index])

    async def works(self) -> list[dict[str, Any]]:
        async with self.database.read_session() as reader:
            return [dict(row) for row in (await reader.execute(select(work))).mappings()]

    async def subtask_steps(self) -> list[dict[str, Any]]:
        """Each start_subtask receipt as the Desktop step and as Work evidence see it."""
        async with self.database.read_session() as reader:
            rows = [dict(row) for row in (await reader.execute(select(effects))).mappings()]
        return [
            {
                "effect_key": row["effect_key"],
                "status": public_step(row, b"845")["status"],
                "subtask_id": public_step(row, b"845")["detail"].get("subtask_id"),
                "pending": historical_evidence(
                    json.loads(row["receipt_json"]), state=row["state"], kind=row["kind"]
                ).get("pending"),
            }
            for row in rows
            if json.loads(row["receipt_json"]).get("invocation", {}).get("tool_id")
            == "start_subtask"
        ]

    async def effect_keys(self) -> list[str]:
        async with self.database.read_session() as reader:
            return list(await reader.scalars(select(effects.c.effect_key)))

    async def manager(self, reader, writer) -> None:
        try:
            call = json.loads(await reader.readline())
            self.manager_calls.append({**call, "story_label": self.label})
            # R6: A5-run settles at A7; startA-hold stays running for the whole story.
            run = RUN if self.label == "A5" else HOLD_RUN
            receipt = {"run_id": run, "status": "running", "pending": True}
            writer.write(json.dumps(receipt).encode() + b"\n")
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    async def settle_run(self) -> None:
        (call,) = [c for c in self.manager_calls if c["story_label"] == "A5"]
        await self.sandbox.tasks.receive(
            {
                "request_id": call["request_id"],
                "run_id": RUN,
                "result": {"run_id": RUN, "status": "succeeded", "pending": False, "exit_code": 0},
            }
        )

    async def revoke(self, hours: float) -> None:
        """Forget an unrelated person: the database-wide privacy generation advances."""
        VirtualClock.hours = hours
        async with self.database.immediate_session() as writer:
            await ensure_person(writer, OTHER)
        await seed_scoped_event(
            self.env.service.writer,
            scope=ConversationScope.private("80001", OTHER),
            origin_key="other-person",
            sender_user_id=OTHER,
            direction="inbound",
            content="unrelated",
        )
        assert await delete_person(PeopleRepository(self.database), OTHER)


# --------------------------------------------------------------------------- capture


def _parts(layout) -> list[tuple[str, ChatMessage]]:
    """Host protocol items of a composed first request, named by their content prefix."""
    public, host, current = layout
    parts: list[tuple[str, ChatMessage]] = []
    for message in public[:-1]:
        system = message.role in {"system", "developer"} and all(
            name == "system" for name, _ in parts
        )
        parts.append(("system" if system else "history", message))
    for message in host:
        content = (message.content or "").lstrip()
        name = "host_other"
        if content.startswith("<runtime_context>"):
            name = "runtime_context"
        elif content.startswith('{"kind"'):
            name = WORK_PARTS.get(json.loads(content)["kind"], name)
        parts.append((name, message))
    parts.append(("trigger", public[-1]))
    parts.extend(("current_input", message) for message in current)
    return parts


def _physical_parts(story, request, layout):
    """Independently reconstruct the physical order and markers from the canonical split."""
    parts = _parts(layout)
    fork = story.forks[request.request_chain_id]
    if fork is not None:
        public, _, _ = layout
        end = len(public) - 1
        assert fork and fork == tuple(sorted(fork)) and 0 <= fork[0] <= fork[-1] <= end
        stable = parts[end : end + len(fork)]
        names = [n for n, _ in stable]
        assert names[0] == "material"
        assert names == [n for n, _ in parts if n in STABLE]
        assert [i for i, (_, m) in enumerate(stable) if m.cache_breakpoint] == [len(stable) - 1]
        # Independently group stable items by gaps between canonical public messages.
        gaps = [[] for _ in range(end + 1)]
        for position, part in zip(fork, stable, strict=True):
            gaps[position].append(part)
        h = fork[0]
        last = next((i for i in reversed(range(h)) if public[i].role == "user"), None)
        history = []
        for i, (name, m) in enumerate(parts[:end]):
            history.extend(gaps[i])
            if m.role == "user":
                m = replace(m, cache_breakpoint=i == last)
            history.append((name if i < h else "x_chat", m))
        parts = [*history, *gaps[end], *parts[end + len(fork) :]]
    expected = tuple(m for _, m in parts)
    assert request.messages == expected
    # ChatMessage excludes breakpoints from dataclass equality.
    assert [m.cache_breakpoint for m in request.messages] == [m.cache_breakpoint for m in expected]
    return parts


def _material(parts) -> dict[str, Any] | None:
    found = [json.loads(m.content) for name, m in parts if name == "material"]
    return found[0] if found else None


def _material_message(message: ChatMessage, value: dict[str, Any]) -> ChatMessage:
    return replace(message, content="\n\n" + json.dumps(value, ensure_ascii=False) + "\n\n")


def _live(parts):
    blocks = [json.loads(m.content) for name, m in parts if name == "live"]
    assert len(blocks) <= 1
    return blocks[0] if blocks else {}


def _legacy_parts(layout, material, record):
    """Undo only the split for the #845 controls. Never fill in evidence from the DB."""
    public, _, current = layout
    parts = _parts(layout)
    live = _live(parts)
    settled = _items(parts, {"receipts"})
    pending = live.get("execution_evidence", [])
    by_key = {item["effect_key"]: item for item in [*settled, *pending]}
    assert len(by_key) == len(settled) + len(pending)
    assert set(by_key) == set(record["window"])
    unresolved = set(record["pending"])
    assert [item["effect_key"] for item in pending] == [
        k for k in record["window"] if k in unresolved
    ]
    # Settled order is a layout choice; each receipt still carries its own times.
    assert {item["effect_key"] for item in settled} == by_key.keys() - unresolved
    assert (
        not {
            "execution_evidence",
            "unfinished_subtask_ids",
            "task_material",
            "context_note",
        }
        & material.keys()
    )
    (checkpoint,) = [json.loads(m.content) for n, m in parts if n == "checkpoint"]
    (judgment,) = [json.loads(m.content) for n, m in parts if n == "judgment"]
    value = {}
    for key, field in material.items():
        value[key] = field
        if key == "work_id":
            value["task_material"] = checkpoint["task_material"]
        if key == "original_request":
            value["context_note"] = judgment["context_note"]
        if key == "original_inputs" and "open_inputs" in live:
            value["open_inputs"] = live["open_inputs"]
            value["open_inputs_instruction"] = live["open_inputs_instruction"]
    instruction = value.pop("instruction")
    # Recreate the former query order independently of the captured list (R4e):
    # newest 32 by (updated, key), then the remaining unresolved keys in key order.
    recent = sorted(by_key, key=lambda k: (record["times"][k][1], k), reverse=True)[:32]
    original = [*recent, *sorted(by_key.keys() - set(recent))]
    value["execution_evidence"] = [by_key[key] for key in original]
    if "unfinished_subtask_ids" in live:
        value["unfinished_subtask_ids"] = live["unfinished_subtask_ids"]
    value["instruction"] = instruction
    (base,) = [m for n, m in parts if n == "material"]
    (runtime,) = [m for n, m in parts if n == "runtime_context"]
    host = (
        runtime,
        *(m for n, m in parts if n in {"host_other", "unobserved_round"}),
        _material_message(replace(base, cache_breakpoint=False), value),
    )
    return _parts((public, host, current))


def _material_pieces(content: str) -> list[tuple[str, int, int]]:
    """Contiguous byte spans of header, execution_evidence[i] and tail in the material message.

    Each evidence span owns the ", " that follows it, so a difference at an item boundary
    belongs to that item.
    """
    value = json.loads(content)
    items = [json.dumps(item, ensure_ascii=False) for item in value["execution_evidence"]]
    key = '"execution_evidence": ['
    start = content.index(key + ", ".join(items) + "]") + len(key)
    pieces = [("material.header", 0, len(content[:start].encode()))]
    cursor = start
    for index, item in enumerate(items):
        begin = len(content[:cursor].encode())
        cursor += len(item) + (2 if index < len(items) - 1 else 0)
        pieces.append((f"material.evidence[{index}]", begin, len(content[:cursor].encode())))
    pieces.append(("material.tail", pieces[-1][2], len(content.encode())))
    return pieces


def _first_difference(a: bytes, b: bytes) -> int:
    """The exact first differing byte (the shorter length when one is a prefix)."""
    pairs = enumerate(zip(a, b, strict=False))
    return next((i for i, (x, y) in pairs if x != y), min(len(a), len(b)))


def _common(a: bytes, b: bytes) -> int:
    """Conservative common prefix: backed off to the last non-alphanumeric byte mid-word.

    Random identifiers sometimes share a leading character; such a partial match is
    neither a token match nor reproducible, so it never counts. Never above the exact
    first difference.
    """
    count = _first_difference(a, b)
    if count < min(len(a), len(b)):
        while count and chr(a[count - 1]).isalnum():
            count -= 1
    return count


def _first(left: str, right: str, **where: Any) -> dict[str, Any]:
    a, b = left.encode(), right.encode()
    return {**where, "offset": _first_difference(a, b), "conservative_offset": _common(a, b)}


def _host_prefix(a, b) -> dict[str, Any]:
    units = size = 0
    seen: Counter[str] = Counter()
    for (name, left), (_, right) in zip(a, b, strict=False):
        position = seen[name]
        seen[name] += 1
        if (left.role, left.content) == (right.role, right.content):
            units += 1
            size += len((left.content or "").encode())
            continue
        same = left.role == right.role
        first = _first(
            (left.content or "") if same else "",
            (right.content or "") if same else "",
            segment=name,
            index=position,
        )
        if name == "material" and "execution_evidence" in json.loads(left.content):
            for piece, begin, end in _material_pieces(left.content or ""):
                if begin <= first["offset"] < end or piece == "material.tail":
                    first.update(piece=piece, piece_offset=first["offset"] - begin)
                    break
        return {"units": units, "bytes": size + first["conservative_offset"], "first": first}
    return {"units": units, "bytes": size, "first": None}


def _wire_units(kind: str, body: dict[str, Any]) -> list[tuple[str, str]]:
    """The provider sequence: fixed head, then gemini role/part or responses input items."""
    body = _strip(body)
    head = (
        ("systemInstruction", "tools", "toolConfig")
        if kind == "gemini"
        else (
            "instructions",
            "tools",
            "tool_choice",
        )
    )
    units = [(key, body[key]) for key in head if key in body]
    if kind == "gemini":
        for index, content in enumerate(body["contents"]):
            units.append((f"contents[{index}].role", content["role"]))
            units.extend(
                (f"contents[{index}].parts[{part}]", value)
                for part, value in enumerate(content["parts"])
            )
    else:
        units.extend((f"input[{index}]", item) for index, item in enumerate(body["input"]))
    return [
        (label, json.dumps(value, ensure_ascii=False, sort_keys=True)) for label, value in units
    ]


def _unit_text(serialized: str) -> str | None:
    value = json.loads(serialized)
    if isinstance(value, dict):
        if isinstance(value.get("text"), str):
            return value["text"]
        content = value.get("content")
        if isinstance(content, str):
            return content
        if isinstance(content, list) and content and isinstance(content[0], dict):
            return content[0].get("text")
    return None


def _wire_prefix(a, b, parts) -> dict[str, Any]:
    units = size = 0
    for (label, left), (_, right) in zip(a, b, strict=False):
        if left == right:
            units += 1
            size += len(left.encode())
            continue
        text = _unit_text(left)
        segment = next((name for name, m in parts if text and m.content == text), None)
        if label in {"systemInstruction", "instructions"}:
            segment = "system"
        first = _first(left, right, unit=label, segment=segment or label)
        return {"units": units, "bytes": size + first["conservative_offset"], "first": first}
    return {"units": units, "bytes": size, "first": None}


def _segments(parts) -> list[list[Any]]:
    out: list[list[Any]] = []
    for name, message in parts:
        size = len((message.content or "").encode())
        if out and out[-1][0] == name:
            out[-1][1] += 1
            out[-1][2] += size
        else:
            out.append([name, 1, size])
    return out


class Serializer:
    """The production adapters' own payload builders, used offline (no HTTP)."""

    def __init__(self, kind: str) -> None:
        cls, _, _ = KINDS[kind]
        self.kind = kind
        self.client = httpx.AsyncClient(transport=httpx.MockTransport(lambda _: None))
        self.adapter = cls(
            base_url="https://wire.invalid",
            api_key="synthetic",
            timeout_seconds=2,
            max_retries=0,
            client=self.client,
        )

    def units(self, request, messages) -> list[tuple[str, str]]:
        payload = self.adapter._build_payload(replace(request, messages=tuple(messages)))
        return _wire_units(self.kind, payload)


# --------------------------------------------------------------------------- analysis


def _captures(story: Story, roots: dict[str, str]) -> list[dict[str, Any]]:
    """Every composed first request of a chain (chat turns, Work starts and wakes, workers)."""
    out = []
    seen: set[str] = set()
    for index, item in enumerate(story.sent):
        request = item["request"]
        chain = request.request_chain_id
        layout = story.layouts.get(chain)
        if layout is None or chain in seen or oracle(request) != "main":
            continue
        seen.add(chain)
        physical = _physical_parts(story, request, layout)
        label = story.labels[index]
        material = _material(physical)
        root = (
            label
            if label.startswith("child")
            else roots.get(material["work_id"])
            if material
            else label[len("start") :]
            if label.startswith("start")
            else None
        )
        wake = material is not None and root in roots.values()
        # R4e: this Work's last snapshot taken before this request was sent.
        before = [r for r in story.evidence if r["sent"] <= index]
        record = [r for r in before if r["work_id"] == material["work_id"]][-1] if wake else None
        parts = _legacy_parts(layout, material, record) if wake else physical
        out.append(
            {
                "index": index,
                "label": label,
                "root": root,
                "wake": wake,
                "request": request,
                "body": item["body"],
                "physical": physical,
                "fork": story.forks[chain],
                "parts": parts,
                "material": _material(parts),
                "record": record,
            }
        )
    return out


def _unobserved_calls(parts) -> list[tuple[str, str | None]]:
    return [
        (call["call_id"], call.get("effect_key"))
        for name, message in parts
        if name == "unobserved_round"
        for call in json.loads(message.content)["calls"]
    ]


def _unobserved_keys(parts) -> list[str | None]:
    return [key for _, key in _unobserved_calls(parts)]


def _latest(record) -> str:
    """Newest receipt of the whole Work tree snapshot (not only the window), by the
    repository's (updated, effect_key)."""
    return max(record["times"], key=lambda key: (record["times"][key][1], key))


def _replace_part(parts, name, message) -> list[tuple[str, ChatMessage]]:
    return [(n, message if n == name else m) for n, m in parts]


def _runtime_split(message: ChatMessage) -> tuple[ChatMessage, ChatMessage]:
    content = message.content or ""
    head, rest = content.split("<runtime_context>\n", 1)
    body, tail = rest.split("\n</runtime_context>", 1)
    state = json.loads(body)
    clock = {"current_time": state.pop("current_time")}

    def block(value):
        return replace(
            message,
            content=head
            + "<runtime_context>\n"
            + json.dumps(value, ensure_ascii=False, separators=(",", ":"))
            + "\n</runtime_context>"
            + tail,
        )

    return block(state), block(clock)


def _with_evidence(parts, material, evidence, *, strip_work_id=False):
    value = dict(material)
    value["execution_evidence"] = [
        {
            k: v
            for k, v in item.items()
            if not (strip_work_id and k == "work_id" and v == material["work_id"])
        }
        for item in evidence
    ]
    (message,) = [m for n, m in parts if n == "material"]
    return _replace_part(parts, "material", _material_message(message, value))


def _boundary_layout(cap, boundary, *, settled_order=None, unlimited=False):
    """H (if still a byte prefix) + stable material/settled receipts + X + dynamic tail."""
    parts = cap["parts"]
    history = [(n, m) for n, m in parts if n in {"system", "history"}]
    current = [(m.role, m.content) for _, m in history]
    valid = boundary is not None and current[: len(boundary)] == boundary
    head = history[: len(boundary)] if valid else history
    # Synthetic sample only: the scripted start message of A/B was the trigger of the start
    # request, so the boundary taken there ends just before it. Once it enters history it
    # is that Work's own input, not new chat X. No general rule for other messages.
    start = SAMPLE_STARTS.get(cap["root"])
    if start and len(history) > len(head) and start in (history[len(head)][1].content or ""):
        head = history[: len(head) + 1]
    fresh = [("x_chat", m) for _, m in history[len(head) :]]
    material = cap["material"]
    record = cap["record"]
    pending = set(record["pending"])
    source = record["all"] if unlimited else material["execution_evidence"]
    settled = [item for item in source if item["effect_key"] not in pending]
    if settled_order is not None:
        settled = sorted(settled, key=settled_order)
    open_items = [item for item in material["execution_evidence"] if item["effect_key"] in pending]
    (message,) = [m for n, m in parts if n == "material"]
    stable = ("material", _material_message(message, {**material, "execution_evidence": settled}))
    tail: list[tuple[str, ChatMessage]] = []
    if open_items:
        block = {"kind": "work_pending_evidence", "execution_evidence": open_items}
        tail.append(("pending_evidence", _material_message(message, block)))
    for name in ("host_other", "unobserved_round", "runtime_context", "trigger", "current_input"):
        tail.extend((n, m) for n, m in parts if n == name)
    return [*head, stable, *fresh, *tail], valid, current


def _variant(name, cap, previous, state) -> list[tuple[str, ChatMessage]]:
    parts = cap["parts"]
    if not cap["wake"]:
        return parts
    material, record = cap["material"], cap["record"]
    evidence = material["execution_evidence"]
    times = record["times"]
    if name == "cur":
        return parts
    if name == "e_no_unfinished_ids":
        # R7g counterfactual: the same request without the unfinished subtask IDs only.
        (message,) = [m for n, m in parts if n == "material"]
        value = {k: v for k, v in material.items() if k != "unfinished_subtask_ids"}
        return _replace_part(parts, "material", _material_message(message, value))
    if name == "a1":
        runtime = [p for p in parts if p[0] == "runtime_context"]
        return [p for p in parts if p[0] != "runtime_context"] + runtime
    if name == "a2":
        (runtime,) = [m for n, m in parts if n == "runtime_context"]
        rest, clock = _runtime_split(runtime)
        return [*_replace_part(parts, "runtime_context", rest), ("runtime_clock", clock)]
    if name == "b_key32":
        return _with_evidence(parts, material, sorted(evidence, key=lambda i: i["effect_key"]))
    if name == "b_created32":
        order = sorted(evidence, key=lambda i: (times[i["effect_key"]][0], i["effect_key"]))
        return _with_evidence(parts, material, order)
    if name == "b_created_all":
        order = sorted(record["all"], key=lambda i: (times[i["effect_key"]][0], i["effect_key"]))
        return _with_evidence(parts, material, order)
    if name in {"c_changed", "c_required"}:
        before = (
            {json.dumps(i, sort_keys=True) for i in previous["material"]["execution_evidence"]}
            if previous is not None and previous["wake"]
            else set()
        )
        # c_required keeps every pending item and the snapshot's newest receipt (R5).
        required = {*record["pending"], _latest(record)} if name == "c_required" else set()
        changed = [
            i
            for i in evidence
            if json.dumps(i, sort_keys=True) not in before or i["effect_key"] in required
        ]
        return _with_evidence(parts, material, changed)
    if name.startswith("d_"):
        seen = set(_unobserved_keys(parts)) if name != "d_root_work_id" else set()
        kept = [i for i in evidence if i["effect_key"] not in seen]
        return _with_evidence(parts, material, kept, strip_work_id=name != "d_unobserved_dup")

    def created(item):
        return times[item["effect_key"]][0], item["effect_key"]

    if name in {"L_dyn", "L_dyn_b"}:
        # No reused boundary: X stays inside H; otherwise exactly L_root / L_root_b (R1, R5).
        return _boundary_layout(cap, None, settled_order=created if name == "L_dyn_b" else None)[0]
    key = "session" if name == "L_fix" else cap["root"]
    stable = name.startswith("L_root_b")
    order = created if stable else None
    assembled, valid, current = _boundary_layout(
        cap, state.get((name, key)), settled_order=order, unlimited=name == "L_root_b_all"
    )
    state.setdefault("valid", {})[(name, cap["label"])] = valid
    if not valid:
        state[(name, key)] = current
    return assembled


def _losses(cap, parts) -> list[str]:
    text = _text(m for _, m in parts)
    record = cap["record"]
    lost = []
    if any(key not in text for key in record["pending"]):
        lost.append("pending_effect_key")
    if _latest(record) not in text:
        lost.append("latest_updated_effect_key")
    if SUPPLEMENT in _text(m for _, m in cap["parts"]) and SUPPLEMENT not in text:
        lost.append("supplement")
    if any(key and key not in text for key in _unobserved_keys(cap["parts"])):
        lost.append("unobserved_effect_key")
    if text.count("CHAT_X") != _text(m for _, m in cap["parts"]).count("CHAT_X"):
        lost.append("chat_not_exactly_once")
    return lost


def _window_missing(cap, parts) -> list[str]:
    """R5w: window receipts whose key is absent; a measurement, never a required-item loss."""
    text = _text(m for _, m in parts)
    return [key for key in cap["record"]["window"] if key not in text]


async def _analyse(story: Story, scenarios: dict[str, list[str]]) -> dict[str, Any]:
    serializer = Serializer(story.kind)
    caps = _captures(story, {identity: name for name, identity in story.roots.items()})
    checks: dict[str, Any] = {}
    # F10: offline serialization equals what the production adapter sent.
    checks["offline_serialization_matches_wire"] = all(
        serializer.units(c["request"], [m for _, m in c["physical"]])
        == _wire_units(story.kind, c["body"])
        for c in caps
    )
    # F6: one tool declaration digest across Main (non-worker) requests.
    tools = {
        hashlib.sha256(json.dumps(item["body"].get("tools"), sort_keys=True).encode()).hexdigest()
        for item, label in zip(story.sent, story.labels, strict=True)
        if not label.startswith("child") and oracle(item["request"]) == "main"
    }
    checks["tool_declarations_digests"] = len(tools)
    # F7: no private material in any public history or plain chat request.
    leaks = []
    for c in caps:
        history = _text(m for n, m in c["physical"] if n in {"history", "x_chat"})
        if any(marker in history for marker in PRIVATE):
            leaks.append(c["label"])
        if c["root"] is None and any(marker in _text(c["request"].messages) for marker in PRIVATE):
            leaks.append(c["label"])
    # The public compaction input is public history too.
    compactions = [
        item
        for item, label in zip(story.sent, story.labels, strict=True)
        if label == "public_compact"
    ]
    leaks.extend(
        "public_compact"
        for item in compactions
        if any(marker in _text(item["request"].messages) for marker in PRIVATE)
    )
    checks["public_compactions_seen"] = len(compactions)
    checks["private_material_leaks"] = leaks

    transformed: dict[str, list[tuple[list, list]]] = {name: [] for name in VARIANTS}
    state: dict[Any, Any] = {}
    for c in caps:
        boundary = [(m.role, m.content) for n, m in c["parts"] if n in {"system", "history"}]
        if c["label"] == "startA":
            for name in BOUNDARY:
                state[(name, "session" if name == "L_fix" else "A")] = boundary
        if c["label"] == "startB":
            for name in BOUNDARY[1:]:
                state[(name, "B")] = boundary
    wakes = []
    for position, c in enumerate(caps):
        previous = next(
            (p for p in reversed(caps[:position]) if p["root"] == c["root"] and c["root"]), None
        )
        for name in VARIANTS:
            if name == "physical":
                parts, units = c["physical"], _wire_units(story.kind, c["body"])
            else:
                parts = _variant(name, c, previous, state)
                units = serializer.units(c["request"], [m for _, m in parts])
            transformed[name].append((parts, units))
        if not c["wake"]:
            continue
        before = caps.index(previous) if previous is not None else None
        record = c["record"]
        text = _text(c["request"].messages)
        unobserved = _unobserved_calls(c["physical"])
        receipts = {item["effect_key"] for item in record["all"]}
        invariants = {
            "F1_pending_present": all(key in text for key in record["pending"]),
            "F2_latest_present": _latest(record) in text,
            "F3_supplement_present": c["index"] < story.supplemented.get(c["root"], len(story.sent))
            or SUPPLEMENT in text,
            # The original receipt of that very call, not merely some key.
            "F4_unobserved_with_keys": bool(unobserved)
            and all(
                key is not None and key in receipts and key.endswith(":" + call_id)
                for call_id, key in unobserved
            ),
            "F7_history_private_free": c["label"] not in leaks,
            "W1_public_projection_preserved": _pairs(p for p in c["physical"] if p[0] in SHARED)
            == _pairs(p for p in c["parts"] if p[0] in SHARED),
        }
        closing = None
        if previous is not None:
            chain = previous["request"].request_chain_id
            closing_index = max(
                i
                for i, item in enumerate(story.sent)
                if item["request"].request_chain_id == chain and oracle(item["request"]) == "main"
            )
            closing = story.sent[closing_index]
        adjacent = caps[position - 1] if position else None
        variants = {}
        for name in VARIANTS:
            parts, units = transformed[name][position]
            row: dict[str, Any] = {
                "bytes": sum(len((m.content or "").encode()) for _, m in parts),
                "wire_bytes": sum(len(u.encode()) for _, u in units),
                "estimated_tokens": estimate_request_tokens(
                    replace(c["request"], messages=tuple(m for _, m in parts))
                ),
                "losses": _losses(c, parts),
                "window_receipt_missing": len(_window_missing(c, parts)),
                "unfinished_ids_missing": sum(
                    i not in _text(m for _, m in parts) for i in c["record"]["unfinished"]
                ),
            }
            if before is not None:
                prev_parts, prev_units = transformed[name][before]
                row["prev_root"] = {
                    "host": _host_prefix(parts, prev_parts),
                    "wire": _wire_prefix(units, prev_units, parts),
                }
            if adjacent is not None:
                row["adjacent_wire_bytes"] = _wire_prefix(
                    units, transformed[name][position - 1][1], parts
                )["bytes"]
            row["best_any_wire_bytes"] = max(
                (
                    _wire_prefix(units, other[1], parts)["bytes"]
                    for other in transformed[name][:position]
                ),
                default=0,
            )
            if name in BOUNDARY:
                row["boundary_reused"] = state["valid"][(name, c["label"])]
            if name in BOUNDARY or name == "physical":
                row["x_chat_bytes"] = sum(
                    len((m.content or "").encode()) for n, m in parts if n == "x_chat"
                )
            if before is not None and previous["wake"]:
                # The material compared alone, as the issue compared its two evidence lists.
                (mine,) = [m.content or "" for n, m in parts if n == "material"]
                (theirs,) = [
                    m.content or "" for n, m in transformed[name][before][0] if n == "material"
                ]
                row["material_prefix_bytes"] = _common(mine.encode(), theirs.encode())
            variants[name] = row
        evidence = c["material"]["execution_evidence"]
        actual, wire = transformed["physical"][position]
        live = _live(actual)
        variants["physical"].update(
            fork=c["fork"],
            settled_in_blocks=len(_items(actual, {"receipts"})),
            pending=len(live.get("execution_evidence", [])),
            unfinished=len(live.get("unfinished_subtask_ids", [])),
        )
        entry = {
            "label": c["label"],
            "root": c["root"],
            "scenarios": scenarios.get(c["label"], []),
            "events": {
                "history_messages": sum(n == "history" for n, _ in c["parts"]),
                "evidence": len(evidence),
                "evidence_pending": len(record["pending"]),
                "receipts_total": len(record["all"]),
                "unobserved_calls": len(unobserved),
                "current_inputs": sum(n == "current_input" for n, _ in c["parts"]),
                # Subtask ids the wake request names anywhere (only a count is kept).
                "subtask_ids_named": sum(i in text for i in story.children.values()),
                "subtask_ids_named_outside_evidence": sum(
                    i in _text(m for n, m in c["parts"] if n != "material")
                    for i in story.children.values()
                ),
            },
            "segments": _segments(actual),
            "legacy_segments": _segments(c["parts"]),
            "evidence_bytes": [len(json.dumps(i, ensure_ascii=False).encode()) for i in evidence],
            "evidence_alignment": _alignment(evidence, previous),
            "material_keys_changed": sorted(
                key
                for key in {*c["material"], *previous["material"]} - {"execution_evidence"}
                if c["material"].get(key) != previous["material"].get(key)
            )
            if previous is not None and previous["wake"]
            else [],
            "invariants": invariants,
            "variants": variants,
        }
        if closing is not None:
            # The closing request's own messages, named after the first request's segments.
            names = [n for n, _ in previous["physical"]]
            closing_parts = [
                (names[i] if i < len(names) else "appended", m)
                for i, m in enumerate(closing["request"].messages)
            ]
            entry["prev_close"] = {
                "host": _host_prefix(actual, closing_parts),
                "wire": _wire_prefix(
                    wire,
                    _wire_units(story.kind, closing["body"]),
                    actual,
                ),
                "messages_extend_first_request": closing["request"].messages[
                    : len(previous["physical"])
                ]
                == previous["request"].messages,
            }
        wakes.append(entry)
    review = _review(story, caps, transformed, serializer)
    await serializer.client.aclose()
    summary = _summary(wakes)
    return {
        "wakes": wakes,
        "checks": checks,
        "summary": summary,
        "controls": _controls(summary),
        "review": review,
    }


def _alignment(evidence, previous) -> list[list[int]]:
    """Runs [new_start, old_start, length] of identical evidence items (0-based)."""
    if previous is None or not previous["wake"]:
        return []
    old = [json.dumps(i, sort_keys=True) for i in previous["material"]["execution_evidence"]]
    runs: list[list[int]] = []
    for index, item in enumerate(json.dumps(i, sort_keys=True) for i in evidence):
        if item not in old:
            continue
        where = old.index(item)
        if runs and runs[-1][0] + runs[-1][2] == index and runs[-1][1] + runs[-1][2] == where:
            runs[-1][2] += 1
        else:
            runs.append([index, where, 1])
    return runs


def _summary(wakes: list[dict[str, Any]]) -> dict[str, Any]:
    """Per variant: total wire bytes and bytes after the best earlier prefix (local proxy)."""
    out = {}
    for name in VARIANTS:
        total = sum(w["variants"][name]["wire_bytes"] for w in wakes)
        reused = sum(w["variants"][name]["best_any_wire_bytes"] for w in wakes)
        same_root = sum(
            w["variants"][name].get("prev_root", {}).get("wire", {}).get("bytes", 0) for w in wakes
        )
        out[name] = {
            "material_prefix_bytes": sum(
                w["variants"][name].get("material_prefix_bytes", 0) for w in wakes
            ),
            "x_chat_bytes": sum(w["variants"][name].get("x_chat_bytes", 0) for w in wakes),
            "estimated_tokens": sum(w["variants"][name]["estimated_tokens"] for w in wakes),
            "wire_bytes": total,
            "best_prefix_bytes": reused,
            "after_best_prefix_bytes": total - reused,
            "prev_root_prefix_bytes": same_root,
            "wakes_with_losses": sum(bool(w["variants"][name]["losses"]) for w in wakes),
            "wakes_missing_unfinished_ids": sum(
                bool(w["variants"][name]["unfinished_ids_missing"]) for w in wakes
            ),
            "wakes_missing_window_receipts": sum(
                bool(w["variants"][name]["window_receipt_missing"]) for w in wakes
            ),
        }
    return out


def _controls(summary: dict[str, Any]) -> dict[str, Any]:
    """ΔT and ΔA of each compared pair (local proxy, reported only)."""
    out = {}
    for left, right, factor in REVIEW_PAIRS:
        row: dict[str, Any] = {"factor": factor}
        for key in ("wire_bytes", "after_best_prefix_bytes"):
            delta = summary[right][key] - summary[left][key]
            row[key] = {"delta": delta, "percent": round(100 * delta / summary[left][key], 2)}
        out[f"{left}->{right}"] = row
    return out


# --------------------------------------------------------------------------- review (R1-R5)

REVIEW_PAIRS = (
    ("cur", "L_dyn", "layout"),
    ("L_dyn", "L_root", "boundary"),
    ("L_root", "L_root_b", "order"),
    ("L_root_b", "L_root_b_all", "window"),
    ("cur", "b_created32", "order"),
    ("b_created32", "b_created_all", "window"),
    ("L_dyn", "L_dyn_b", "order"),
    ("L_dyn_b", "L_root_b", "boundary"),
    ("c_changed", "c_required", "subset"),
    ("c_required", "cur", "subset"),
)
SHARED = {"system", "history", "x_chat"}
EVIDENCE = {"material", "pending_evidence"}
S7_MUTATIONS = (
    "unchanged_new_chat",
    "rewrite",
    "withdraw",
    "hide_in_h",
    "hide_in_x",
    "reorder",
)


def _pairs(parts) -> list[tuple[str, str | None]]:
    return [(m.role, m.content) for _, m in parts]


def _blocks(parts) -> list[list[str]]:
    return [
        [item["effect_key"] for item in json.loads(message.content or "")["execution_evidence"]]
        for name, message in parts
        if name in EVIDENCE
    ]


def _evidence_keys(parts) -> list[str]:
    return [key for block in _blocks(parts) for key in block]


def _single_variable(left, right, factor: str) -> bool:
    names = [n for n, _ in left], [n for n, _ in right]
    keys = _evidence_keys(left), _evidence_keys(right)
    if factor == "layout":
        # Blocks may move or split; no block may reorder the items it shares with another.
        rest = [
            sorted(map(repr, _pairs(p for p in side if p[0] not in EVIDENCE)))
            for side in (left, right)
        ]
        material = [
            {k: v for k, v in json.loads(m.content or "").items() if k != "execution_evidence"}
            for side in (left, right)
            for n, m in side
            if n == "material"
        ]
        return (
            rest[0] == rest[1]
            and material[0] == material[1]
            and sorted(keys[0]) == sorted(keys[1])
            and all(
                [k for k in a if k in set(b)] == [k for k in b if k in set(a)]
                for a in _blocks(left)
                for b in _blocks(right)
            )
        )
    if factor == "boundary":
        return keys[0] == keys[1] and [n for n in names[0] if n not in SHARED] == [
            n for n in names[1] if n not in SHARED
        ]
    if factor == "order":
        return names[0] == names[1] and sorted(keys[0]) == sorted(keys[1])
    small = set(keys[0])
    return (
        names[0] == names[1]
        and small <= set(keys[1])
        and [k for k in keys[1] if k in small] == keys[0]
    )


def _s7(caps) -> dict[str, Any]:
    """Simulated current projections over the captured plain-text H (A2) and X (A3).

    Hiding drops a message from the simulated projection; it is not a real ACL decision.
    """
    by = {c["label"]: c for c in caps}
    cap, old = by["A3"], by["A2"]
    old_h = [(n, m) for n, m in old["parts"] if n in {"system", "history"}]
    cur_h = [(n, m) for n, m in cap["parts"] if n in {"system", "history"}]
    x = cur_h[len(old_h) :]
    rest = [(n, m) for n, m in cap["parts"] if n not in {"system", "history"}]
    others = _text(m for _, m in rest)
    unique = [
        i
        for i, (n, m) in enumerate(old_h)
        if n == "history" and m.content and m.content not in others
    ]
    adjacent = next(i for i in range(len(old_h) - 1) if old_h[i][0] == old_h[i + 1][0] == "history")
    hidden = next(i for i, (_, m) in enumerate(x) if "CHAT_X" in (m.content or ""))
    rewritten = replace(old_h[unique[0]][1], content="S7_REWRITTEN current legal rendering")
    swapped = [*old_h]
    swapped[adjacent], swapped[adjacent + 1] = swapped[adjacent + 1], swapped[adjacent]

    def drop(sequence, index):
        return [p for i, p in enumerate(sequence) if i != index], [sequence[index][1].content]

    withdrawn, withdrawn_text = drop(old_h, unique[-1])
    hidden_h, hidden_h_text = drop(old_h, unique[1])
    hidden_x, hidden_x_text = drop(x, hidden)
    projections = {
        "unchanged_new_chat": ([*old_h, *x], True, []),
        "rewrite": (
            [*old_h[: unique[0]], ("history", rewritten), *old_h[unique[0] + 1 :], *x],
            False,
            [old_h[unique[0]][1].content],
        ),
        "withdraw": ([*withdrawn, *x], False, withdrawn_text),
        "hide_in_h": ([*hidden_h, *x], False, hidden_h_text),
        "hide_in_x": ([*old_h, *hidden_x], True, hidden_x_text),
        "reorder": ([*swapped, *x], False, []),
    }
    boundary = _pairs(old_h)
    rows: dict[str, Any] = {}
    for name in S7_MUTATIONS:
        projection, expected, removed = projections[name]
        assembled, valid, _ = _boundary_layout({**cap, "parts": [*projection, *rest]}, boundary)
        text = _text(m for _, m in assembled)
        rows[name] = {
            "boundary_valid": valid,
            "boundary_valid_expected": expected,
            "h_x_equals_projection": _pairs(p for p in assembled if p[0] in SHARED)
            == _pairs(projection),
            "removed_absent_from_other_segments": all(r and r not in others for r in removed),
            "removed_resurrected": sum(bool(r) and r in text for r in removed),
            "x_chat_messages": sum(n == "x_chat" for n, _ in assembled),
        }
    precondition = _pairs(cur_h[: len(old_h)]) == boundary and bool(x) and len(unique) > 2
    rows["ok"] = precondition and all(
        row["boundary_valid"] == row["boundary_valid_expected"]
        and row["h_x_equals_projection"]
        and row["removed_absent_from_other_segments"]
        and not row["removed_resurrected"]
        for row in rows.values()
    )
    rows["precondition"] = precondition
    return rows


def _items(parts, names=EVIDENCE) -> list[dict[str, Any]]:
    return [
        item
        for name, message in parts
        if name in names
        for item in json.loads(message.content or "")["execution_evidence"]
    ]


def _wire_size(units) -> int:
    return sum(len(unit.encode()) for _, unit in units)


def _r5(caps, transformed) -> dict[str, Any]:
    """R5: L_dyn_b as the order/boundary control of L_root_b; c_required as the fair c."""
    wakes = [(position, c) for position, c in enumerate(caps) if c["wake"]]
    order_bad, no_x, rows, window_mismatch = [], {}, {}, []
    moved = {"L_dyn": False, "L_root_b": False}
    for position, c in wakes:
        times = c["record"]["times"]
        dyn, dyn_b, root_b = (transformed[n][position][0] for n in ("L_dyn", "L_dyn_b", "L_root_b"))
        settled = [i["effect_key"] for i in _items(dyn_b, {"material"})]
        if (
            settled != sorted(settled, key=lambda k: (times[k][0], k))
            or sorted(settled) != sorted(i["effect_key"] for i in _items(dyn, {"material"}))
            or _items(dyn_b, {"pending_evidence"}) != _items(dyn, {"pending_evidence"})
        ):
            order_bad.append(c["label"])
        if not any(n == "x_chat" for n, _ in root_b):
            no_x[c["label"]] = _pairs(dyn_b) == _pairs(root_b)
        moved["L_dyn"] |= _pairs(dyn_b) != _pairs(dyn)
        moved["L_root_b"] |= _pairs(dyn_b) != _pairs(root_b)

        previous = next(p for p in reversed(caps[:position]) if p["root"] == c["root"])
        fair, changed = transformed["c_required"][position], transformed["c_changed"][position]
        current = [i["effect_key"] for i in c["material"]["execution_evidence"]]
        carried = _evidence_keys(fair[0])
        omitted = [key for key in current if key not in carried]
        text = _text(m for _, m in fair[0])
        # R5w: window misses equal the omissions whose key appears nowhere else.
        for name in ("c_changed", "c_required"):
            parts = transformed[name][position][0]
            kept, seen = set(_evidence_keys(parts)), _text(m for _, m in parts)
            missed = [key for key in current if key not in kept and key not in seen]
            if len(missed) != len(_window_missing(c, parts)):
                window_mismatch.append(f"{c['label']}:{name}")
        rows[c["label"]] = {
            "evidence_current": len(current),
            "carried": len(carried),
            "omitted": len(omitted),
            "restored_over_c_changed": len(carried) - len(_evidence_keys(changed[0])),
            "saved_wire_bytes_vs_cur": _wire_size(transformed["cur"][position][1])
            - _wire_size(fair[1]),
            # Only the key (e.g. inside U); the omitted receipt's state and evidence are absent.
            "omitted_keys_referenced_elsewhere": sum(key in text for key in omitted),
            "previous_on_other_chain": previous["request"].request_chain_id
            != c["request"].request_chain_id,
        }
    totals = {
        key: sum(row[key] for row in rows.values())
        for key in (
            "evidence_current",
            "carried",
            "omitted",
            "restored_over_c_changed",
            "saved_wire_bytes_vs_cur",
        )
    }
    return {
        "R5a": {
            "order_violations": order_bad,
            "no_x_equal": no_x,
            "precondition": all(moved.values()) and bool(no_x),
        },
        "R5c": {
            "wakes": rows,
            "totals": totals,
            "stale": sorted(
                f"{c['label']}:{name}"
                for position, c in wakes
                for name in ("c_changed", "c_required", "L_dyn_b")
                if any(i not in c["record"]["all"] for i in _items(transformed[name][position][0]))
            ),
            "precondition": any(r["omitted"] for r in rows.values())
            and any(r["restored_over_c_changed"] for r in rows.values()),
            "window_measure_mismatch": window_mismatch,
            "scope": "change is judged against the previous untrimmed same-root baseline "
            "(the reconstructed request), not against a previously trimmed request; "
            "an omitted receipt may never have been in any trimmed request sent. Its state "
            "and evidence are absent here. Whether the model works without them, and the "
            "extra lookup needed to know what changed, were not measured. Bytes are local "
            "proxies, not spend. Reported, not a gate.",
        },
    }


def _review(story: Story, caps, transformed, serializer: Serializer) -> dict[str, Any]:
    wakes = [(position, c) for position, c in enumerate(caps) if c["wake"]]
    by = {c["label"]: c for _, c in wakes}
    out: dict[str, Any] = {
        "scope": {
            "simulated": "S7 projections are edits of captured messages; hiding is not a real "
            "ACL decision and withdrawal is not the real recall path",
            "not_tested": ["real_permissions", "images_media", "cache_hints", "production_storage"],
            "metrics_are_not": ["upstream_cache_hits", "model_quality", "spend"],
            "F10": "normalized wire units; raw HTTP bytes are checked separately (R2b)",
        }
    }

    # R1a: without X, L_dyn and L_root are the same assembly.
    rows = {
        c["label"]: {
            "pending": len(c["record"]["pending"]),
            "l_dyn_equals_l_root": _pairs(transformed["L_dyn"][position][0])
            == _pairs(transformed["L_root"][position][0]),
        }
        for position, c in wakes
        if not any(n == "x_chat" for n, _ in transformed["L_root"][position][0])
    }
    out["R1a_no_x"] = rows
    out["R1a_ok"] = any(r["pending"] for r in rows.values()) and all(
        r["l_dyn_equals_l_root"] for r in rows.values()
    )

    # R1b: each compared pair changes exactly one factor.
    out["R1b_violations"] = sorted(
        f"{c['label']}:{left}->{right}:{factor}"
        for position, c in wakes
        for left, right, factor in REVIEW_PAIRS
        if not _single_variable(
            transformed[left][position][0], transformed[right][position][0], factor
        )
    )

    # R2b: offline httpx encoding against the actual HTTP bytes (measured, raw level).
    out["R2b_raw_http_equal"] = all(
        serializer.client.build_request(
            "POST", "/", json=serializer.adapter._build_payload(c["request"])
        ).content
        == story.raw[c["index"]]
        for c in caps
    )

    # R3: H + X concatenation equals the current projection, every wake and variant.
    out["R3_h_x_mismatch"] = sorted(
        f"{c['label']}:{name}"
        for position, c in wakes
        for name in VARIANTS
        if _pairs(p for p in transformed[name][position][0] if p[0] in SHARED)
        != _pairs(p for p in c["parts"] if p[0] in {"system", "history"})
    )
    notes = {label: by[label]["material"].get("context_note") for label in ("A15", "A16")}
    out["R3_note"] = {
        "A15_has_note_mark": notes["A15"] is not None and NOTE_MARK in json.dumps(notes["A15"]),
        "A16_note_is_null": notes["A16"] is None,
        "A16_variants_with_note_mark": sorted(
            name
            for name in VARIANTS
            if NOTE_MARK in _text(m for _, m in transformed[name][caps.index(by["A16"])][0])
        ),
    }
    out["R3_s7"] = _s7(caps)

    # R4b: key states, by the run_command receipt and by every projected item.
    own = {c["label"]: c["record"] for _, c in wakes}
    run_key = next(k for k in own["A7"]["times"] if k.endswith(":A5-run"))

    def item(label):
        (found,) = [
            i for i in by[label]["material"]["execution_evidence"] if i["effect_key"] == run_key
        ]
        return found

    out["R4b_run_receipt"] = {
        "pending_at_A6": run_key in own["A6"]["pending"],
        "settled_at_A7": run_key not in own["A7"]["pending"],
        "material_item_changed": item("A6") != item("A7"),
        "database_states": [own[label]["states"][run_key] for label in ("A6", "A7")],
        "database_pending_changed": own["A6"]["states"][run_key][1]
        != own["A7"]["states"][run_key][1],
    }
    out["R4b_projection_differs_from_facts"] = sorted(
        f"{c['label']}:{i['effect_key']}"
        for _, c in wakes
        for i in c["material"]["execution_evidence"]
        if i not in own[c["label"]]["all"]
    )

    # R4c: beyond F4 (each key is that call's own receipt), the calls belong to the
    # same root's previous activation.
    out["R4c_unobserved_not_original"] = [
        f"{c['label']}:{call_id}"
        for position, c in wakes
        for call_id, _ in _unobserved_calls(c["parts"])
        if not call_id.startswith(
            next(p for p in reversed(caps[:position]) if p["root"] == c["root"])["label"] + "-"
        )
    ]

    # R4d: no request of B carries A's private note.
    out["R4d_B_with_note_mark"] = sorted(
        str(index)
        for index, (item_, label) in enumerate(zip(story.sent, story.labels, strict=True))
        if (label == "startB" or re.fullmatch(r"B\d+", label))
        and NOTE_MARK in _text(item_["request"].messages)
    )

    # R4e: the snapshot taken before the request is the one its material projects.
    out["R4e_window_differs_from_material"] = sorted(
        c["label"]
        for _, c in wakes
        if c["record"]["window"] != [i["effect_key"] for i in c["material"]["execution_evidence"]]
    )
    out.update(_r5(caps, transformed))
    out["R6"] = _r6(caps)
    out["R7"] = _r7(story, caps)
    return out


def _r7(story: Story, caps) -> dict[str, Any]:
    """R7: unfinished subtask IDs in the material against the snapshot truth (counts only)."""
    order = {identity: index for index, identity in story.children.items()}
    rows = {}
    for c in caps:
        if not c["wake"]:
            continue
        record = c["record"]
        truth = record["unfinished"]
        # Presence is the key itself: an explicit null or [] with no truth still fails.
        live = _live(c["physical"])
        present = "unfinished_subtask_ids" in live
        listed = live.get("unfinished_subtask_ids")
        valid = isinstance(listed, list) and bool(listed)
        tools = _tools(record)
        started = sum(tools[key] == "start_subtask" for key in record["pending"])
        rows[c["label"]] = {
            "unfinished_truth": len(truth),
            "field_present": present,
            "ids_match_truth": (
                valid and sorted(listed) == sorted(truth) and len(set(listed)) == len(listed)
            )
            if present
            else not truth,
            "order_follows_creation": not present
            or (
                valid
                and all(i in order for i in listed)
                and [order[i] for i in listed] == sorted(order[i] for i in listed)
            ),
            "start_receipts_pending": started,
            # none: neither the field nor a pending start receipt; other traces may remain.
            "signal": "ids" if valid else "pending_start_receipts" if started else "none",
        }
    leaked = sorted(
        str(index)
        for index, (item, label) in enumerate(zip(story.sent, story.labels, strict=True))
        if (label == "startB" or re.fullmatch(r"B\d+", label))
        and any(i in _text(item["request"].messages) for i in story.children.values())
    )
    return {"wakes": rows, "B_requests_with_A_subtask_ids": leaked}


def _tools(record) -> dict[str, str | None]:
    return {item["effect_key"]: item.get("tool") for item in record["all"]}


def _r6(caps) -> dict[str, Any]:
    """R6: the window rebuilt from the snapshot alone (updated, effect_key, outcome.pending)."""
    rows = {}
    for c in caps:
        if not c["wake"]:
            continue
        record = c["record"]
        times, tools = record["times"], _tools(record)
        newest = set(sorted(times, key=lambda k: (times[k][1], k), reverse=True)[:32])
        pending = {key for key, (_, flag) in record["states"].items() if flag}
        window = [i["effect_key"] for i in c["material"]["execution_evidence"]]
        hold = [key for key in times if key.endswith(":" + HOLD)]
        rows[c["label"]] = {
            "window_matches_snapshot": set(window) == newest | pending
            and len(window) == len(newest) + len(pending - newest),
            "pending_outside_newest32": len(pending - newest),
            # F11 keeps start_subtask receipts out of this set, so every entry is real.
            "pending_tools": sorted(str(tools[key]) for key in pending),
            **(
                {
                    "hold_real_pending": len(hold) == 1
                    and hold[0] in pending
                    and hold[0] in record["pending"]
                    and tools[hold[0]] == "run_command",
                    "hold_in_newest32": bool(hold) and hold[0] in newest,
                    "hold_in_material": bool(hold) and hold[0] in window,
                }
                if c["root"] == "A"
                else {}
            ),
        }
    return rows


# --------------------------------------------------------------------------- scenarios

START_A = "PROJECT_A: compare the vendor quotes every hour."
START_B = "PROJECT_B: track the parcel delivery every few hours."
SAMPLE_STARTS = {"A": START_A, "B": START_B}
NOTE = {"next_steps": [{"text": NOTE_MARK, "refs": ["goal"]}]}
SCENARIOS = {
    "A1": ["A_first_wake"],
    "A2": ["L1_no_new_chat"],
    "B1": ["B_first_wake", "L6_A_to_B"],
    "A3": ["L2a_chat_X", "L6_B_X_to_A"],
    "B2": ["L6_A_to_B"],
    "A4": ["L6_B_to_A"],
    "A5": ["L4_one_receipt_window_open"],
    "A6": ["L4_one_pending_receipt"],
    "A7": ["L3_same_receipt_updated"],
    "A8": ["L4_bulk_fills_window"],
    "A9": ["L4_one_receipt_window_full"],
    "A10": ["child_return"],
    "A11": ["child_return", "L2a_chat_X"],
    "A12": ["child_return"],
    "A13": ["child_return", "L2a_chat_X"],
    "A14": ["child_return_after_child_wake"],
    "A15": ["L2b_supplement_correction"],
    "A16": ["authorization_revocation"],
    "A17": ["L5_public_compaction"],
    "A18": ["L1_after_compaction"],
    "A19": ["L7_long_interval"],
    "B3": ["L5_public_compaction", "L6_back_to_B", "L7_long_interval"],
}


def _start(label: str, goal: str) -> ChatResponse:
    return _calls(("manage_task", {"action": "start", "goal": goal}, f"{label}-begin"))


def _finish(index: int) -> ChatResponse:
    result = {"action": "finish", "result": f"CHILD_RESULT_{index}"}
    return _calls(("manage_task", result, f"child{index}-finish"))


async def _begin(story: Story, *, children: bool, hold: bool = True) -> None:
    await story.turn(
        "seed", 0, "Please record this.", _calls(("send", {"text": HISTORY}, "seed-history"))
    )
    spawn = (
        _calls(
            # R6: a real pending run in the existing batch (no extra model request).
            *((("run_command", {"command": "tail -f vendor.log", "tty": True}, HOLD),) * hold),
            *(
                ("start_subtask", {"goal": f"CHILD_GOAL_{i} inspect vendor {i}"}, f"startA-c{i}")
                for i in CHILDREN
            ),
        ),
    )
    await story.turn(
        "startA",
        0.1,
        START_A,
        _start("startA", "PROJECT_A compare vendor quotes"),
        _notes("startA", 6),
        _calls(("manage_task", {"action": "update", "note": NOTE}, "startA-note")),
        *(spawn if children else ()),
        story.wait(1, "startA-wait"),
    )
    rows = await story.works()
    (root,) = [row for row in rows if row["parent_work_id"] is None]
    story.roots["A"] = root["id"]
    workers = sorted(
        (r for r in rows if r["parent_work_id"] == root["id"]), key=lambda r: r["goal"]
    )
    story.children = {index: row["id"] for index, row in zip(CHILDREN, workers, strict=False)}


async def _story(story: Story) -> None:
    s = story
    await _begin(s, children=True)
    s.scripts["child1"] = [s.wait(15.5, "child1-wait"), _finish(1)]
    for index in (2, 3, 4, 5):
        s.scripts[f"child{index}"] = [_finish(index)]
    await s.child(1, 0.15)
    await s.turn(
        "startB",
        0.2,
        START_B,
        _start("startB", "PROJECT_B track the parcel"),
        _notes("startB", 3),
        s.wait(3, "startB-wait"),
    )
    s.roots["B"] = next(
        r["id"] for r in await s.works() if r["parent_work_id"] is None and r["id"] != s.roots["A"]
    )
    assert await s.wake("A1", 1, s.wait(2, "A1-wait")) == 1
    assert await s.wake("A2", 2, s.wait(4, "A2-wait")) == 1
    assert await s.wake("B1", 3, s.wait(5, "B1-wait")) == 1
    await s.turn(
        "X1", 3.5, "Anyone up for a hike this weekend?", _calls(("send", {"text": CHAT_X}, "X1"))
    )
    assert await s.wake("A3", 4, s.wait(6, "A3-wait")) == 1
    assert await s.wake("B2", 5, s.wait(1000, "B2-wait")) == 1
    assert await s.wake("A4", 6, _notes("A4", 1), s.wait(7, "A4-wait")) == 1
    run = _calls(("run_command", {"command": "python -i", "tty": True}, "A5-run"))
    assert await s.wake("A5", 7, run, s.wait(8, "A5-wait")) == 1
    assert await s.wake("A6", 8, s.wait(9, "A6-wait")) == 1
    VirtualClock.hours = 8.5
    await s.settle_run()
    assert await s.wake("A7", 9, _notes("A7", 24), s.wait(10, "A7-wait")) == 1
    assert await s.wake("A8", 10, _notes("A8", 1), s.wait(11, "A8-wait")) == 1
    assert await s.wake("A9", 11, s.wait(12, "A9-wait")) == 1
    for step, index in enumerate((2, 3, 4, 5)):
        await s.child(index, 11.5 + step)
        if step % 2:
            # Group chat keeps going while A works (more X behind the boundary).
            chat = f"CHAT_X{step} dinner menu and seating; " * 30
            await s.turn(
                f"X{step + 1}",
                11.6 + step,
                "Any dinner ideas?",
                _calls(("send", {"text": chat}, f"X{step + 1}")),
            )
        label = f"A{10 + step}"
        assert await s.wake(label, 12 + step, s.wait(13 + step + (step == 3), f"{label}-wait")) == 1
    await s.child(1, 15.5, deliver=True)
    assert await s.wake("A14", 17, s.wait(18, "A14-wait")) == 1

    def forward(request):
        event = _shown_event(request.messages, SUPPLEMENT)
        arguments = {"action": "resume", "id": s.roots["A"], "event_id": event}
        return _calls(("manage_task", arguments, "S1-forward"))

    await s.turn("S1", 17.5, SUPPLEMENT, forward)
    s.supplemented["A"] = s.requests_sent
    await s.drain("A15", 17.6, s.wait(19, "A15-wait"))
    await s.revoke(18.5)
    assert await s.wake("A16", 19, s.wait(20, "A16-wait")) == 1
    await s.command("compact", 19.5, "/ai compact")
    assert await s.wake("A17", 20, s.wait(21, "A17-wait")) == 1
    assert await s.wake("A18", 21, s.wait(741, "A18-wait")) == 1
    assert await s.wake("A19", 741, s.wait(5000, "A19-wait")) == 1
    assert await s.wake("B3", 1000, s.wait(5000, "B3-wait")) == 1


@pytest.mark.skipif(not hasattr(asyncio, "start_unix_server"), reason="Unix socket Manager")
@pytest.mark.parametrize("kind", PROTOCOLS)
async def test_wake_first_request_layout_story(database, tmp_path, kind, monkeypatch):
    """L1-L7, A/B, five staggered children, revocation, compaction; F1-F7, F9 (child), F10."""
    story = Story(database, tmp_path, kind, monkeypatch)
    await story.open()
    with tempfile.TemporaryDirectory(dir="/tmp") as folder:
        story.sandbox.socket = Path(folder) / "manager.sock"
        async with await asyncio.start_unix_server(story.manager, str(story.sandbox.socket)):
            try:
                await _story(story)
            finally:
                await story.close()
    analysis = await _analyse(story, SCENARIOS)
    run = RESULTS.setdefault(kind, {"scenarios": {}})
    rows = await story.works()
    meters = {
        name: {
            "model_requests": row["model_requests"],
            "requests_sent": sum(
                label == f"start{name}" or re.fullmatch(f"{name}\\d+", label) is not None
                for label in story.labels
            ),
            "tool_calls": row["tool_calls"],
            "business_calls_answered": sum(
                count
                for label, count in story.answered.items()
                if label == f"start{name}" or re.fullmatch(f"{name}\\d+", label)
            ),
        }
        for name, identity in story.roots.items()
        for row in rows
        if row["id"] == identity
    }
    keys = await story.effect_keys()
    duplicated = sorted(
        call for call in story.calls if sum(key.endswith(":" + call) for key in keys) > 1
    )
    child = [i for i, label in enumerate(story.labels) if label == "child1"]
    first, woken = (story.sent[i]["request"] for i in child[:2])
    child_units = [_wire_units(kind, story.sent[i]["body"]) for i in child[:2]]
    checks = analysis["checks"]
    checks.update(
        meters=meters,
        duplicated_receipts=duplicated,
        child_chain={
            "same_chain": first.request_chain_id == woken.request_chain_id,
            "messages_extend": woken.messages[: len(first.messages)] == first.messages,
            "wire_units_extend": child_units[1][: len(child_units[0])] == child_units[0],
            "appended_messages": len(woken.messages) - len(first.messages),
        },
        prev_close_equals_prev_root=all(
            w["prev_close"]["host"]["bytes"]
            == w["variants"]["physical"]["prev_root"]["host"]["bytes"]
            for w in analysis["wakes"]
            if "prev_close" in w
        ),
    )
    run["story"] = analysis
    labels = [w["label"] for w in analysis["wakes"]]
    for wake in analysis["wakes"]:
        run["scenarios"][f"wake:{wake['label']}"] = all(wake["invariants"].values())
    run["scenarios"]["F5_meters_and_receipts"] = not duplicated and all(
        m["model_requests"] == m["requests_sent"]
        and m["tool_calls"] == m["business_calls_answered"]
        for m in meters.values()
    )
    run["scenarios"]["F6_tool_declarations"] = checks["tool_declarations_digests"] == 1
    # F7 measured the compaction input only if one was actually captured.
    run["scenarios"]["F7_private_material"] = (
        not checks["private_material_leaks"] and checks["public_compactions_seen"] > 0
    )
    run["scenarios"]["F9_child_original_chain"] = all(
        checks["child_chain"][key] for key in ("same_chain", "messages_extend", "wire_units_extend")
    )
    run["scenarios"]["F10_offline_serialization"] = checks["offline_serialization_matches_wire"]
    # The previous chain only appended to its first request, so a prefix measured
    # against that first request is the prefix against its closing request.
    run["scenarios"]["previous_chain_appends_only"] = all(
        w["prev_close"]["messages_extend_first_request"]
        for w in analysis["wakes"]
        if "prev_close" in w
    )
    # The experiment measured each situation only if the situation actually happened.
    by = {w["label"]: w for w in analysis["wakes"]}
    run["scenarios"]["setup:L3_receipt_settled"] = [
        call["story_label"] for call in story.manager_calls
    ] == ["startA", "A5"] and (
        by["A6"]["events"]["evidence_pending"] == by["A7"]["events"]["evidence_pending"] + 1
    )
    run["scenarios"]["setup:L4_window_full"] = all(
        by[label]["events"]["evidence"] == 32 + by[label]["events"]["evidence_pending"]
        for label in ("A8", "A9")
    )
    run["scenarios"]["setup:child_result_cards"] = all(
        by[f"A{n}"]["events"]["current_inputs"] >= 2 for n in range(10, 15)
    )
    run["scenarios"]["setup:revocation_hides_note"] = by["A16"]["material_keys_changed"] == [
        "context_note"
    ]
    # F11: starting a subtask is a finished call. Its receipt neither stays pending in
    # the parent's evidence nor shows the Desktop step as running; the subtask's own
    # state is read through subtask_id.
    steps = await story.subtask_steps()
    started = {step["effect_key"] for step in steps}
    # Real subtask ids are compared in memory only; the artifact keeps the child index.
    owned = {
        index: [s for s in steps if s["effect_key"].endswith(f":startA-c{index}")]
        for index in CHILDREN
    }
    checks["subtask_steps"] = [
        {
            "child": index,
            "pending": step["pending"],
            "status": step["status"],
            "subtask_id_is_started_child": step["subtask_id"] == story.children[index],
        }
        for index, found in owned.items()
        for step in found
    ]
    run["scenarios"]["F11_started_subtask_settled"] = (
        len(steps) == len(CHILDREN)
        and all(len(found) == 1 for found in owned.values())
        and all(
            row["pending"] is False
            and row["status"] == "succeeded"
            and row["subtask_id_is_started_child"]
            for row in checks["subtask_steps"]
        )
        and not any(started & set(record["pending"]) for record in story.evidence)
    )
    run["scenarios"]["setup:compaction_breaks_old_H"] = not any(
        by[label]["variants"]["L_root"]["boundary_reused"] for label in ("A17", "B3")
    )
    review = analysis["review"]
    run["scenarios"].update(
        {
            "review:R1a_no_x_l_dyn_equals_l_root": review["R1a_ok"],
            "review:R1b_single_variable_pairs": not review["R1b_violations"],
            "review:R2b_raw_http_equal_offline": review["R2b_raw_http_equal"],
            "review:R3_h_x_equal_projection": not review["R3_h_x_mismatch"],
            # L_fix shares one session boundary, already renewed at A17; B3 then reuses it.
            "review:R3_compaction_breaks_every_old_boundary": not any(
                by[label]["variants"][name]["boundary_reused"]
                for label, names in (("A17", BOUNDARY), ("B3", BOUNDARY[1:]))
                for name in names
            )
            and by["B3"]["variants"]["L_fix"]["boundary_reused"],
            "review:R3_note_hidden_after_forget": review["R3_note"]["A15_has_note_mark"]
            and review["R3_note"]["A16_note_is_null"]
            and not review["R3_note"]["A16_variants_with_note_mark"],
            "review:R3_s7_matrix": review["R3_s7"]["ok"],
            "review:R4b_run_receipt_state": all(
                v for k, v in review["R4b_run_receipt"].items() if k != "database_states"
            ),
            "review:R4b_projection_equals_facts": not review["R4b_projection_differs_from_facts"],
            "review:R4c_unobserved_original_keys": not review["R4c_unobserved_not_original"],
            "review:R4d_B_without_A_note": not review["R4d_B_with_note_mark"],
            "review:R4e_snapshot_matches_material": not review["R4e_window_differs_from_material"],
            "review:R5a_l_dyn_b_order_and_pending": not review["R5a"]["order_violations"]
            and all(review["R5a"]["no_x_equal"].values()),
            "review:R5a_controls_measured": review["R5a"]["precondition"],
            "review:R5c_current_facts_only": not review["R5c"]["stale"],
            "review:R5c_fair_c_measured": review["R5c"]["precondition"],
            "review:R6a_hold_is_real_pending": all(
                row["hold_real_pending"]
                for row in review["R6"].values()
                if "hold_real_pending" in row
            ),
            "review:R6b_hold_crosses_window": review["R6"]["A1"]["hold_in_newest32"]
            and not any(
                review["R6"][label]["hold_in_newest32"]
                for label in ("A8", "A9", "A17", "A18", "A19")
            ),
            "review:R6c_hold_visible_outside_window": all(
                row["hold_in_material"]
                for row in review["R6"].values()
                if "hold_in_material" in row
            ),
            "review:R6d_window_by_snapshot": all(
                row["window_matches_snapshot"] for row in review["R6"].values()
            ),
            "review:R6e_real_pending_after_compaction": all(
                review["R6"][label]["pending_tools"] for label in ("A17", "A18", "A19")
            ),
            "review:R5x_no_losses_except_c_changed": not [
                name
                for w in analysis["wakes"]
                for name, row in w["variants"].items()
                if name != "c_changed" and row["losses"]
            ],
            "review:R7a_unfinished_ids_equal_truth": all(
                row["ids_match_truth"] for row in review["R7"]["wakes"].values()
            ),
            "review:R7b_unfinished_ids_creation_order": all(
                row["order_follows_creation"] for row in review["R7"]["wakes"].values()
            ),
            "review:R7c_B_without_A_subtask_ids": not review["R7"]["B_requests_with_A_subtask_ids"],
            "review:R7d_unfinished_situations": [
                review["R7"]["wakes"][f"A{n}"]["unfinished_truth"]
                for n in (8, 9, 10, 11, 12, 13, 14)
            ]
            == [5, 5, 4, 3, 2, 1, 0]
            and not any(
                review["R7"]["wakes"][label]["unfinished_truth"] for label in ("A17", "A18", "A19")
            ),
            "review:R5w_window_receipt_measure": not review["R5c"]["window_measure_mismatch"]
            and not any(w["variants"]["cur"]["window_receipt_missing"] for w in analysis["wakes"]),
            "review:R7g_every_variant_keeps_unfinished_ids": not any(
                row["unfinished_ids_missing"]
                for w in analysis["wakes"]
                for name, row in w["variants"].items()
                if name != "e_no_unfinished_ids"
            )
            and any(
                w["variants"]["e_no_unfinished_ids"]["unfinished_ids_missing"]
                for w in analysis["wakes"]
            ),
        }
    )
    # Registered last: every story scenario above was evaluated.
    run["scenarios"]["story_evaluated"] = labels == list(SCENARIOS)

    assert labels == list(SCENARIOS), labels
    failed = {k: v for k, v in run["scenarios"].items() if not v}
    assert not failed, (failed, review, checks, [w["invariants"] for w in analysis["wakes"]])
    assert checks["prev_close_equals_prev_root"], analysis["wakes"]


async def _replay_from(story: Story, snapshot: Path, label: str, hours: float, *script):
    shutil.rmtree(story.tmp_path)
    shutil.copytree(snapshot, story.tmp_path)
    story.database = Database(story.database.url)
    harness, story.router = _reopen(story.database, story.settings, story.provider, story.env)
    await story._bind(harness, harness.processor._chat._tools.social_service)
    raw = len(story.raw)
    try:
        await story.drain(label, hours, *script)
        index = next(
            i for i, item in enumerate(story.wire.sent) if oracle(item["request"]) == "main"
        )
        item = story.wire.sent[index]
        layout = story.layouts[item["request"].request_chain_id]
        physical = _physical_parts(story, item["request"], layout)
        return {"raw": story.raw[raw + index], "parts": physical, "body": item["body"]}
    finally:
        await story.close()
        await story.database.close()


@pytest.mark.parametrize("kind", PROTOCOLS)
async def test_identical_snapshot_replays_are_byte_identical(database, tmp_path, kind, monkeypatch):
    """L0, F8, R7f: same snapshot and frozen clock give the same first wake request, with
    five not yet started subtasks (no Manager here, so no hold run)."""
    story = Story(database, tmp_path, kind, monkeypatch)
    await story.open()
    try:
        await _begin(story, children=True, hold=False)
        assert await story.wake("A1", 1, story.wait(2, "A1-wait")) == 1
        delivered = await WorkWaitRepository(story.repository).deliver_due(now=story.t0 + 2 * HOUR)
        assert delivered == 1
    finally:
        await story.close()
    await story.database.close()
    snapshot = tmp_path.parent / f"{tmp_path.name}-snapshot"
    shutil.copytree(tmp_path, snapshot)
    replays = [
        await _replay_from(story, snapshot, "A2", hours, story.wait(3, "A2-wait"))
        for hours in (2, 2, 2 + 1 / 60)
    ]
    shutil.rmtree(snapshot)
    same, later = replays[1], replays[2]
    units = [_wire_units(kind, replay["body"]) for replay in replays]
    result = {
        "raw_body_sha256_equal": replays[0]["raw"] == same["raw"],
        "raw_body_bytes": len(same["raw"]),
        "host_equal": [(m.role, m.content) for _, m in replays[0]["parts"]]
        == [(m.role, m.content) for _, m in same["parts"]],
        "clock_plus_one_minute": {
            "host": _host_prefix(later["parts"], same["parts"]),
            "wire": _wire_prefix(units[2], units[1], later["parts"]),
            "host_bytes": sum(len((m.content or "").encode()) for _, m in later["parts"]),
        },
    }
    run = RESULTS.setdefault(kind, {"scenarios": {}})
    run["L0"] = result
    run["scenarios"]["L0_identical_replay"] = (
        result["raw_body_sha256_equal"] and result["host_equal"]
    )
    changed = [
        (name, before, after)
        for (name, before), (_, after) in zip(same["parts"], later["parts"], strict=True)
        if before != after
    ]
    result["clock_plus_one_minute"]["changed_segments"] = [name for name, _, _ in changed]
    run["scenarios"]["L0_only_clock_changes"] = (
        result["clock_plus_one_minute"]["changed_segments"] == ["runtime_context"]
        and _runtime_split(changed[0][1])[0] == _runtime_split(changed[0][2])[0]
        and units[1] != units[2]
    )
    # R7f: the replayed material names exactly the five subtasks (compared in memory only).
    listed = _live(same["parts"]).get("unfinished_subtask_ids")
    result["unfinished_subtask_ids_count"] = len(listed) if isinstance(listed, list) else None
    run["scenarios"]["R7f_replay_unfinished_subtask_ids"] = isinstance(listed, list) and sorted(
        listed
    ) == sorted(story.children.values())
    assert run["scenarios"]["L0_identical_replay"], result
    assert run["scenarios"]["L0_only_clock_changes"], result
    assert run["scenarios"]["R7f_replay_unfinished_subtask_ids"], result


@pytest.mark.parametrize("kind", PROTOCOLS)
async def test_unpaired_recovery_only_appends_to_the_original_chain(
    database, tmp_path, kind, monkeypatch
):
    """L8, F9: the paid response's calls run after reopen; its request bytes stay unchanged."""
    story = Story(database, tmp_path, kind, monkeypatch)
    await story.open()
    try:
        await _begin(story, children=False)
        assert await story.wake("A1", 1, story.wait(2, "A1-wait")) == 1
        coordinator = story.chat.runtime.runner._tool_coordinator
        execute = coordinator.execute_batch
        stopped: list[str] = []

        async def interrupt(*args, **kwargs):
            if story.label == "A2" and not stopped:
                stopped.append(story.label)
                raise LLMUnavailableError("fixture stop before the paid calls run")
            return await execute(*args, **kwargs)

        monkeypatch.setattr(coordinator, "execute_batch", interrupt)
        assert await story.wake("A2", 2, _notes("A2", 2), story.wait(3, "A2-wait")) == 1
        assert stopped == ["A2"]
        await story.reopen()
        await retry_due_now(story.database)
        await story.scheduler().drain_once()
    finally:
        await story.close()
    rows = await story.works()
    keys = await story.effect_keys()
    paid, recovered = (story.sent[i] for i, label in enumerate(story.labels) if label == "A2")
    original, resumed = paid["request"], recovered["request"]
    before, after = _wire_units(kind, paid["body"]), _wire_units(kind, recovered["body"])
    # Original messages stay as they are; the recovered pair follows as continuation items.
    appended = [
        type(item).__name__ + (f":{item.role}" if isinstance(item, ChatMessage) else "")
        for item in (*resumed.messages[len(original.messages) :], *resumed.continuation_items)
    ]
    (row,) = [r for r in rows if r["id"] == story.roots["A"]]
    result = {
        "same_chain": original.request_chain_id == resumed.request_chain_id,
        "messages_extend": resumed.messages[: len(original.messages)] == original.messages,
        "wire_units_extend": after[: len(before)] == before,
        "wire_units": [len(before), len(after)],
        "appended": appended,
        "appended_runtime_context": any(
            (m.content or "").lstrip().startswith("<runtime_context>")
            for m in resumed.messages[len(original.messages) :]
        ),
        "calls_once": [sum(k.endswith(":" + c) for k in keys) for c in ("A2-n0", "A2-n1")],
        "model_requests": row["model_requests"],
        "requests_sent": sum(
            label == "startA" or re.fullmatch(r"A\d+", label) is not None for label in story.labels
        ),
    }
    run = RESULTS.setdefault(kind, {"scenarios": {}})
    run["L8"] = result
    run["scenarios"]["L8_unpaired_exact_recovery"] = (
        result["same_chain"]
        and result["messages_extend"]
        and result["wire_units_extend"]
        and not result["appended_runtime_context"]
        and result["calls_once"] == [1, 1]
        and result["model_requests"] == result["requests_sent"]
    )
    assert run["scenarios"]["L8_unpaired_exact_recovery"], result


# --------------------------------------------------------------------------- review fixtures


def _fixture(name: str, ok: bool) -> None:
    RESULTS.setdefault("fixtures", {"scenarios": {}})["scenarios"][f"review:{name}"] = ok


def test_receipt_between_two_public_updates():
    """W5/W6: two old stable blocks, X1, a new batch, X2, another batch, X3."""
    system = ChatMessage("system", "S")
    head, x1, x2, trigger, followup = [ChatMessage("user", s) for s in ("H", "X1", "X2", "T", "I")]
    x3 = ChatMessage("user", "X3", cache_breakpoint=True)
    public = (system, head, x1, x2, x3, trigger)
    material = ChatMessage("user", '{"kind":"work_current_material"}')
    a, b, c = [
        ChatMessage(
            "user",
            json.dumps({"kind": "work_receipts", "execution_evidence": [{"effect_key": key}]}),
            cache_breakpoint=key == "c",
        )
        for key in ("a", "b", "c")
    ]
    runtime = ChatMessage("user", "<runtime_context>\n{}\n</runtime_context>")
    layout = (public, (material, a, b, c, runtime), (followup,))
    fork = (2, 2, 3, 4)
    transcript = TurnTranscript(public)
    transcript.finalize_initial(*layout, fork=fork)
    actual = transcript.request().messages
    expected = (system, head, material, a, x1, b, x2, c, x3, runtime, trigger, followup)
    marked = [m for m in actual if m.cache_breakpoint]
    ok = (
        actual == expected
        and marked == [head, c]
        and [m for m in public if m.cache_breakpoint] == [x3]
    )
    _fixture("W5_W6_receipts_between_updates", ok)
    assert ok, (actual, marked)
    request = ChatRequest(messages=actual, request_chain_id="example")
    parts = _physical_parts(SimpleNamespace(forks={"example": fork}), request, layout)
    assert [m for name, m in parts if name == "x_chat"] == [x1, x2, x3]


CLOCK = '<runtime_context>\n{"current_time":"2026-12-15T09:00:00+08:00","mode":"work"}'
TOKEN = '{"run_id":"' + "a" * 48 + "%s" + '","state":"running"}'


@pytest.mark.parametrize(
    ("case", "left", "right"),
    [
        ("clock_one_minute", CLOCK, CLOCK.replace("09:00:00", "09:01:00")),
        ("long_identifier", TOKEN % "b", TOKEN % "c"),
    ],
)
def test_review_r2a_first_offset_is_the_true_first_difference(case, left, right):
    """R2a: exact first difference and the reproducible conservative estimate, kept apart."""
    host = [[("runtime_context", ChatMessage("user", text))] for text in (left, right)]
    wire = [[("input[0]", json.dumps({"text": text}))] for text in (left, right)]
    truth = {
        "host": _first_difference(left.encode(), right.encode()),
        "wire": _first_difference(wire[0][0][1].encode(), wire[1][0][1].encode()),
    }
    measured = [
        {"host": _host_prefix(*host), "wire": _wire_prefix(*wire, host[0])} for _ in range(2)
    ]
    ok = measured[0] == measured[1] and all(
        measured[0][side]["first"]["offset"] == truth[side]
        and measured[0][side]["first"]["conservative_offset"]
        == measured[0][side]["bytes"]
        <= truth[side]
        for side in ("host", "wire")
    )
    _fixture(f"R2a_{case}", ok)
    assert ok, (truth, measured[0])


@pytest.mark.parametrize("kind", PROTOCOLS)
def test_review_r2b_normalized_units_cannot_see_raw_http_differences(kind):
    """R2b: the inherent limit of F10. Raw bytes differ (key order, spacing, cache hints)
    while the normalized units stay equal; raw HTTP bytes are checked separately."""
    if kind == "gemini":
        body = {"contents": [{"role": "user", "parts": [{"text": "hello"}]}]}
        other = {"contents": [{"parts": [{"text": "hello", "cache_control": {}}], "role": "user"}]}
    else:
        body = {"input": [{"role": "user", "content": "hello"}]}
        other = {"prompt_cache_key": "k", "input": [{"content": "hello", "role": "user"}]}
    raw = json.dumps(body).encode(), json.dumps(other, separators=(",", ":")).encode()
    measured = {
        "raw_equal": raw[0] == raw[1],
        "units_equal": _wire_units(kind, body) == _wire_units(kind, other),
    }
    ok = not measured["raw_equal"] and measured["units_equal"]
    _fixture(f"R2b_limit_{kind}", ok)
    assert ok, measured


def test_review_r4a_latest_is_judged_outside_the_window():
    """R4a: a newer receipt left out of the window must be the one F2 looks for."""
    record = {
        "window": ["k1", "k2"],
        "times": {"k1": (1.0, 1.0), "k2": (1.0, 2.0), "k3": (1.0, 3.0)},
    }
    measured = {"latest": _latest(record)}
    ok = measured["latest"] == "k3"
    _fixture("R4a_window_excludes_latest", ok)
    assert ok, measured


def test_review_r4e_capture_takes_its_own_snapshot():
    """R4e: two snapshots with the same key list; the capture belongs to the earlier one."""
    material = {"kind": "work_current_material", "work_id": "W", "instruction": "continue"}
    checkpoint = {"kind": "work_checkpoint", "task_material": {}}
    judgment = {"kind": "work_judgment", "context_note": None}
    live = {
        "kind": "work_live",
        "execution_evidence": [{"effect_key": "k1", "status": "running"}],
    }
    system, trigger = ChatMessage("system", "S"), ChatMessage("user", "wake")
    host = (
        ChatMessage("user", json.dumps(material)),
        ChatMessage("user", json.dumps(checkpoint)),
        ChatMessage("user", json.dumps(judgment), cache_breakpoint=True),
        ChatMessage("user", json.dumps(live)),
        ChatMessage("user", "<runtime_context>\n{}\n</runtime_context>"),
    )
    request = ChatRequest(messages=(system, *host, trigger), request_chain_id="c1")
    earlier = {
        "work_id": "W",
        "window": ["k1"],
        "times": {"k1": (1.0, 1.0)},
        "pending": ["k1"],
        "states": {"k1": "running"},
        "sent": 0,
    }
    later = {**earlier, "pending": [], "states": {"k1": "succeeded"}, "sent": 1}
    story = SimpleNamespace(
        sent=[{"request": request, "body": {}}],
        layouts={"c1": ((system, trigger), host, ())},
        forks={"c1": (1, 1, 1)},
        labels=["A6"],
        evidence=[earlier, later],
    )
    (cap,) = _captures(story, {"W": "A"})
    ok = cap["record"] is earlier
    _fixture("R4e_future_snapshot", ok)
    assert ok, cap["record"]
