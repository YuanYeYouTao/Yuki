# Memory 当前架构

事实和证据由 Memory 持有。改写入查[变更合同](memory-change.md)，改读取查[检索合同](memory-v2-retrieval.md)，改随请求提供的资料查[常驻记忆段](#常驻记忆段)、[人物画像](#人物画像)和[经历目录](#经历目录)。版本基线见[架构索引](README.md)。

## 所有权与记忆层次

一个数据库是一个永久 Yuki。Person、Space 使用内部 ID；接入层通过明确平台的 Binding
解析账号和群，已知主体沿调用链直接传递内部 ID。Presence/Provider 是传输身份，不划分记忆所有权。
同一 Person 的事实由其获准入口读取，Conversation 历史仍按各自实际入口隔离；
同一 Space 的多个 topic 也不合并 Conversation。更换网关实现或 Yuki 账号
不重建记忆或 Conversation 所有权，也不因账号切换重置聊天 generation；
Route 有独立的 `route_generation`，有效发送路由迁移、暂停或恢复可推进它。

事实、原事件和历史成员关系保留各自原 canonical 所有者。账号换人只影响新发生的事情，
历史平台选择器按原平台与事件所属时段解析；现代 canonical 作者/提及原件优先，包括明确的空提及。
同一人合并后，当前事实主体、private SELF 可见性、本人权限与共同群关系使用 Person 归并集合，
包括没有 Binding 的来源人物；SQL 直接查同一份 Person 事实，不复制事实或维护授权缓存。
原 subject 与 visibility 是两个独立角色，分别归并，不用证据作者替代第三方事实目标。
App/TG 主体不需要 QQ 投影才能查询、反思或写入获准事实。

SELF 主入口、Work 和保留的子任务沿实际发起来源解析分区：主动轮用原 initiative，定时任务用原 occurrence、版本和 execution。原主动轮结束、任务后来被编辑不单独阻止已接纳任务继续读取。仍核对真实 run 归属、当前 generation、Space、Presence 与 Binding，执行授权由原 Work 租约和领域入口核验；不重开祖先或把目标 Person 当作私聊授权。

终态 Work 清理明细时，已有 Memory evidence 实际引用的执行保留原来源身份，复用现有归档记录；不因工作结束删除永久事实的出处，也不保留整份公共运行资料。

| 分类 | 所有者与含义 |
|---|---|
| Person | 人物的结构化事实、持续偏好及有意义经历 |
| PersonGroup | 某人物在某 canonical Space 的事实与第三方报告 |
| Group | canonical Space 的共同事实与经历 |
| SELF | Yuki 的动态自我事实、偏好、经历；global/current-private/current-group 可见性 |

History 是不可变事件账本；公共 compact 检查点压缩当前上下文，不等于长期事实。
事实的版本、证据、来源、可信度、争议和 canonical 所有权保留在长期 Memory。
external_event 保持原事件类型，不伪装成人类聊天，不自动进入人物记忆。
插件的受控读取也不产生普通用户社会关系授权。

## 事实写入

长期记忆有三个来源：当场由 Main 写入（用户要求记住、纠正，或当场定下长期规则），自省写经历，
Dream 每晚从新经历里沉淀事实和偏好。聊天本身不触发任何提取，也不为记忆多发请求；原文一直在事件账本里，
可以按需查询。所有写入复用[变更合同](memory-change.md)，保留真实主体、实际来源引用和原 evidence，
没有内容时允许正常空输出。

事实正文使用真实身份或名片。历史引用继续匹配原实际来源，不用当前展示名改写旧 quote。
Yuki 的原生提及按 `@角色名` 渲染，新 quote 可以摘自入库原文，也可以摘自这份渲染文：
两者都属于同一事件；没有原生自提及的普通文字不会凭空多出 `@角色名`。
同 owner/key 可以创建独立 active 事实；纠正和撤回按实际 fact ID 执行。0102 只删除四个单 active
唯一索引，保留已部署 0101 的全部事实与历史回执。存量事实的 `category` 不改。

自省和 Dream 分别绑定 `memory_self_reflection`、`memory_dream`
任务，可各自选择 Profile，也可共享配置；Embedding 独立配置。结构化
输出沿 Profile 显式模式，不按 Provider 或 Memory 任务强制 JSON Schema。
Dream（沉淀、整理、常驻核心集、画像、经历挑选）与定时任务、SELF 等后台 Main 同用共享模型执行器的后台档：
已在等待的前台请求先拿到名额，全局并发大于 1 时非前台调用（含自省）给前台至少留一个名额；
后台调用不取消在途自省，也不刷新自省的安静间隔。自省是唯一的 best-effort 档，前台到达即让路。
自省生成结构与实际来源预算见 [自省](self-reflection.md)，Dream 运行见 [运维](../operations/memory-quality.md)。
自省只消费本批新事件、工具回执、核心人格与必要衔接上下文，不回灌正式旧事实或旧 Episode。
Dream 不接管历史 pending candidate，也不负责恢复失效事实。

SELF kind/category/key 不设固定标签白名单；私聊资料向 global 传播继续核验真实可见范围。

## 每晚的 Dream

定时增量规划每天一个时段，从 `memory_dream_timezone` 下的 `memory_dream_schedule_hour` 点开始，到次日同一时刻为止
（如 `2026-12-06:05`）。到点时电脑睡着或 Bot 没有运行，醒来后的第一次轮询就补上这一时段；更早错过的不补。
新部署启动后随即收尾一次。每个时段至多一次：该时段已有运行（不论完成、部分失败还是取消）就不再进入规划，
有运行中的任务时推迟到它结束后的下一次轮询；这次检查是对 `memory_dream_runs` 的一次索引查询，
在 embedding 对账与候选加载之前完成。规划期间另一写入方先占了该时段时，唯一约束冲突记
`memory_dream_loop_failed error_category=IntegrityError`，不静默吞掉。

一次运行分两步，之后才是常驻记忆、画像与经历目录的收尾：先[沉淀](#从经历沉淀)有新经历的会话，
再[整理](#整理已有记忆)包括刚沉淀出来的在内的相似记忆。两步共用
`memory_dream_max_clusters_per_run` 的增量规划名额（默认 48 组）。没有新经历的晚上直接整理。管理员手动发起的全量运行只整理。
第二步的计划在第一步全部结束后写入同一运行（`organize_planned_at`），中途重启按库里的状态接着做。

全局配置提交后，修改开关、时间、时区或轮询间隔会唤醒调度器。规划参数在下一轮规划时读取，已存的组和已付输出不变。输入、依据和输出预算用于后续请求。`memory_dream_max_model_calls_per_run` 限制每轮实际请求数（默认 48 次），包括传输和格式重试。每次派发前在同一写事务内按当前上限和原有 `model_calls` 记账，调低不撤销在途请求，调高不重置计数。收尾时的常驻记忆、经历目录和画像另取一批 `memory_resident_max_selections_per_run` 名额。

`resume` 用于继续已取消的任务。`retry` 与 `operation retry dream:<编号>` 在取得独占执行权的同一事务内，只重排原任务的失败和因预算延后的组，提交后才唤醒执行器。即使任务状态为 `completed`，也可能有 `skipped` 且错误为 `budget_deferred` 的组。补跑保留成功组、原快照、已用次数和发布位置。已发布的任务不会再领取一批全局挑选名额。

整理时的纠错、撤回、隔离、到期或同轮前组替换都可能使旧来源失效。预览与执行核对原 ID 和版本，执行写入前再次核对当前资格、证据与决定对应的来源。失效组保留 `stale` 和 `snapshot_changed`，不计入成功或失败，不重排、不改指后继。该轮其余组照常收尾发布。原组数量见 `stale_clusters`，它只记录当时失效的快照。后续增量规划照常从未读经历和有效变化事实中选择候选，旧组没有写入审阅点，也不会触发全量计划。

手动计划的待启动组看 `DreamHealth.planned_clusters`，运行中待处理的组看 `pending_clusters`。只读预览另看 `preview_ready` 和 `preview_stale`。实际仍待沉淀、审阅的来源看 `undistilled_episodes` 和 `unreviewed_facts`。新组覆盖后，原组的失效记录仍保留。

### 从经历沉淀

[`memory/dream/distill.py`](../../src/yuki/memory/dream/distill.py) 替代原来每小时的碎片提取。一个簇就是一个会话范围
（一个群，或与一个人的私聊）的未读经历，发一次请求。一次装不下的会话，等各会话都读过一轮后再排一个簇接着读，
后一次能看到前一次写下的记忆，直到读完或用完当晚上限；经历和当晚试过的那次完全相同，说明那次没成功，留到下一晚。
输出结构不合格时与整理一样带错误重试一次，计入同一预算。值不值得长期记住由模型按指令判断，程序不设次数、字数或类别门槛：
只写平时相处就该知道、等到搜原文就晚了的东西（身份和关系、长期要求与授权、稳定的喜好和做事方式、长期计划、
常用设备和环境），拿不准就不写，一条都没有是正常结果。

- **待沉淀的经历**在 `memory_distill_pending`，每条未读经历一行，随事实删除。只有新写入的私聊或群 SELF 经历进入，
  与写经历同一事务。`0182` 建表时为空，所以升级前的经历不补；经历被更正时，未读标记转给新版本，撤回的不再沉淀。
  已读的经历被更正、合并或回滚都不重新进入。
- **输入**是未读经历、它们引用的人和角色的原始消息、同一会话里相关的较早经历，以及已经记住的事实和偏好
  （涉及的人物、本群、SELF）。总长不超过 `memory_dream_max_input_characters`，每条消息至多
  `memory_dream_evidence_excerpt_characters` 字；已有记忆至多占一半，按与新经历的相似度取，没有向量时按文字；
  按时间顺序先装入整条经历和全部消息摘录，去重共享消息，再用剩余空间放已有记忆和较早经历。单条放不下时保留未读，继续试后面的经历。没有真人说话的经历可直接记为已读。没有可发送的材料就不发请求。
- **可见范围由来源决定。** 群的请求里只有群里本来就看得到的记忆，私聊的请求里只有该私聊看得到的，用的是常驻段和画像的同一套证据判定。
- **结果**只能引用输入里的消息别名。写某个人的事必须有这个人自己说的话，写入归真实发言人，转述不算；
  群成员的事默认归 Person，只对本群成立的归 PersonGroup；新的 SELF 内容沿用所在会话的可见范围。
  站不住的那条丢弃并记 `memory_dream_distill_dropped`（只有编号与原因），不影响其他条，也不再买一次。
- **更新已有的**通过 `updates` 走 correct，保留版本链。用户明确要求记住的、主人在核心集里锁定的、global SELF，
  以及在这个会话里改写会带到别处的，输入中标为 `locked`，写入时同样拒绝。
- **先存后写。** 模型输出连同别名对照先存为 preview，再在一个短事务里写入全部事实、回执和操作行并清掉未读标记。
  提交前中断沿用已存的输出，提交后中断不会再写。回滚沿 Dream 原有命令，回滚后经历不重新沉淀。
- **积压**看 `DreamHealth.undistilled_episodes`。当晚上限内读不完的留到下一晚，等得最久的会话先做。

人物遗忘会一并删除未读标记和提到该人物的已存输出。私聊里沉淀出来的 Person 事实不会自动出现在群聊、群的沉淀请求或公共画像里，
但仍受[历史共同群读取](#历史共同群读取)约束：有共同群关系的人显式查询时可以读到。

### 整理已有记忆

Dream 对已有正式记忆做去重、合并与重组。
增量规划跳过签名完全未变化的分区；有变化的分区里，取至少一方是变化事实（没有 checkpoint 或签名已变）的相似对，
从最相似的一对开始，按 complete-link 收入该分区剩余的邻居（变化或未变化都收），直到
`memory_dream_max_cluster_size`。这样最像重复的先处理，新写入的同义事实与已审阅的原事实同簇。
没有任何相似项的变化事实不占名额也不发请求，直接写 checkpoint，以后有相似的新事实时再一起看。
有相似项但这次没进簇的留到以后。同一簇之前处理过而没有变化的，排在没试过的后面。
每次运行至多用剩下的簇名额；active / 争议且没有 checkpoint 或签名已变的事实数由 `DreamHealth.unreviewed_facts` 报告。
全量规划每条事实都算变化。

merge 的 anchor 由模型选正文更完整的一条，一样完整就选更早的；有明确要求记住的事实时锚点固定是它。
较晚的一条说得更全时，保留的是它的正文。synthesize 的锚点仍是最早的一条。

模型引用了输入里没有的编号时，只丢弃那一个 action，同组其他结果照常写入，不再买一次。
供应商或执行失败只把对应组记为 `failed`。其余组继续，运行照常结束并发布。

没有 embedding 连接（未启用，或启用而没有可用的 Provider）时，Dream 照常沉淀、整理并发布常驻记忆、画像与经历目录；
分组相似度改由 `memory_key` 与正文的词项余弦给出（[`text_neighbors`](../../src/yuki/memory/lexical.py)，
分词同 `search_memory`，IDF 在同一分区内计），达到 `NEIGHBOR` 即视为相邻，是否同一件事仍由模型判断。
有连接时仍用已存向量，刚沉淀出来的先补向量再整理，当时缺向量的事实留待下次。
以后接上或断开 embedding 都不重审已有 checkpoint 的事实。
每个候选向量只归一化一次，相似度使用归一化向量点积；聚类计算在工作线程完成，避免阻塞共享事件循环。
精确两两比较仍有二次计算量，不以事实数量上限截断规划；每个 pair 只算一次原 fsum 分数，
仅保存达到阈值的边。稠密图内存仍可能二次，不将这项优化称为 ANN。

## 历史共同群读取

所有普通用户结构化读取使用后端 `MemoryReadScopeResolver`。设请求者 R，目标人物 P，
G(X) 为数据库记录的 X 整个 Person 归并集合的历史 canonical membership（同 Space 去重）：

| 目标 | 允许条件 |
|---|---|
| R 本人的 Person | 本人 |
| 他人的 Person | G(R) 与 G(P) 存在直接交集 |
| Group H | H 属于 G(R) |
| PersonGroup(P,H) | H 同时属于 G(R)、G(P) |
| SELF | 原有 global/current-private/current-group 规则，不按历史群扩权 |

**有共同群关系即可读取目标完整 Person 结构化事实，包括私聊来源的事实。**
这是明确接受的隐私取舍；在群聊里查询可能向其他成员展示这些事实。它不开放原始私聊、
本会话不可见的 evidence、其他人的 private SELF，也不是第三方写入授权。

成员关系不依赖实时网关群列表、群 enabled、路由 paused、Provider 在线或当前 Presence。
退群但历史记录仍在时关系仍有效；不做朋友的朋友等传递授权。forget 删除关系后下一次查询
依据剩余数据库记录重新判断，不缓存永久许可。当前在群 G，也可查历史共同群 H。
模型使用后端提供的内部主体引用；名称只是查找线索，不承担授权证明。
以上规则只决定按需可读的事实。群里的核心集、SELF 原则与经历目录要求全部证据直接来自本群。群成员的[公共画像](#人物画像)另用跨群的证据规则，逐条展示的证据摘录再按[当前会话](memory-v2-retrieval.md#按编号读取的证据)判断。

`search_memory` 和按 `fact_id` 读取单条事实复用相同政策（原 `read_memory` 已并入；evidence 视图已删除）；旧的“只凭当前群 evidence
投影 Person”授权路径已经删除。按 `fact_id` 读取时结果另附本会话可见的证据原文与隐藏条数，
可见范围按当前会话而非提问人，规则见[按编号读取的证据](memory-v2-retrieval.md#按编号读取的证据)；
它不改变哪些事实可读。其余 evidence 仍走本人/显式管理授权边界。
无真实用户主体的 Plugin、Automation、System 使用既有受控目标；不能伪造 actor 自行扩权。
Control Plane 仍要求 capability。

## 检索与使用

[检索合同](memory-v2-retrieval.md)定义 Query Plane、主动查询参数、检索与排序。
主 Agent 自动获得的资料见[常驻记忆段](#常驻记忆段)与[经历目录](#经历目录)。其余过去事实由模型调用统一
`search_memory`。无显式目标时，后端以本次真实主体的 canonical 身份和历史成员关系，
在数据库层筛选全部获准 Person、PersonGroup、Group 与当前可见 SELF；历史 owner 即使没有
活跃平台 Binding 仍可检索。词法和向量候选在授权范围内全局排序，不按 owner 截断。
全局候选或向量扫描触及工作预算时回执标记 `truncated=true`、`exhaustive=false` 和原因；
实际返回条数上限也另行标记。真实中文检索集校准和上线验收仍在
[search_memory 任务书](../history/2026-09/Yuki-search-memory-taskbook-2026-09-29.md)中跟踪。

新工具调用重新查询当前事实与 SQL 授权，不跨调用复用完整检索结果或 fact detail。
相同原调用的持久回执保留恢复语义；新的 call ID 即使参数相同也要重新执行读取。
纯 query embedding cache 只按 Profile 指纹和查询文本复用向量，后续事实、成员关系与证据权限仍按本次查询核验。
Embedding 请求、缓存命中、错误和已知 usage 分别记录，缺失的 Provider Token 字段保持未知，
不能由缓存计数推算模型前缀命中率。

## 常驻记忆段

**写入与发布分开。** 主 Agent 的 system 消息在 SOUL、记忆依据规则和核心合同之后，依次放[技能目录](skills.md)、已发布的常驻记忆
（`memory.resident`，含画像）和经历目录。普通聊天、换 Work、重启与压缩都不自动插入新记忆，也不在动态尾部补一份增量。
新事实提交后，`search_memory` 可按真实权限立即查询。消息历史和原工具回执保留本来内容。

**Dream 收尾是唯一发布点。** 群和 SELF 核心集、画像、成员名单与经历目录仍逐项维护。管理命令可查看最新写入，
主请求只用上次发布的版本。首次改动时保留原核心集编号、画像版本号、名单顺序、目录条目与统计、被改写的原标题。
在发布前再次编辑或回滚，保留的仍是同一份旧值。新建的列表或画像在首次发布前为空。
群成员旧名单只保存在有变更的群对应的 `memory_prompt_members` 行里。遗忘时移除相应人物，清掉两个版本的 SELF 核心集中已删除的事实编号，避免后续重用编号时误引。

Dream 正式收尾的事务同时清除这些旧值，并发布已提交的更新。四个 `prompt_before_*` 列各有部分索引，
无需扫描历史事实。某项挑选失败不抹掉其他成果，取消或中断的运行不发布。
只有进入正式收尾的运行（`completed` 或 `partial_failed`，含零簇）才在同一事务中把当前最大的
`memory_fact_state_events.id` 写入 `memory_dream_runs.published_state_event_id`。主键单调递增，收尾只取索引末项。`published_at` 同时记录发布时间，供没有状态事件的自然到期判断原来的位置。
常驻记忆、画像引用和经历目录统一检查事实最近一次创建或状态变更的审计编号。编号不超过历次发布的最大值才可显示。
合并或替换的每一步，旧编号到新编号的关系也要等发布，以免指向一条早已发布的记忆时提前切换。
单纯补充佐证不改变这一编号，可见范围仍按当前证据判断。旧库中没有状态事件的事实按发布首版时已存在处理。
取消、启动重试或重复调用终态收尾不会发布。重新运行的任务要等到再次正式收尾才发布。消息时间可能早于实际写入，规划阶段的
`snapshot_max_fact_id` 也只覆盖部分候选，二者都不能代表发布。未完成过 Dream 时两段都为空，未发布的条目不参与溢出计数。
迁移 `0181` 保留已有核心集、画像、名单与目录，按最近一次正式收尾时间和当时已写入的审计记录回填事实的初始发布边界。

每次新激活仍按当前身份、证据与有效性过滤。失效条目立即退出，纠正、合并后的新编号等发布再进入。
[ContextAssembler](../../src/yuki/services/context_assembler.py) 用同一个 SQLite 只读快照渲染常驻记忆和经历目录，避免同一请求混用发布前后的材料。
共享快照不可用时，本轮省略两段，记录 `memory_snapshot_read_failed`。单段渲染失败只省略该段。
变更不改写已付请求。渲染过程无模型调用、写入、运行时开关或额外缓存断点。
子 Agent 与插件轮不带常驻段。恢复合同哈希不含这两段。

**内容**。会话身份取自 `canonical_conversations` 的 `kind`、`person_id`（取人物根）与 `space_id`，
不按入口类型区分：

| 会话 | 小节（固定顺序） |
|---|---|
| 与 P 的私聊 | `[对方明确要求记住的]`：P 的 person / person_group 明确事实（`source_type` 或 `authority` 为 explicit），按 ID 升序，最多 30 条，超出时加一行“另有 N 条”；`[对方·公共画像]`、`[对方·私聊画像]`（见[人物画像](#人物画像)）；`[我自己的原则]` |
| 群 G | `[本群]`：G 的核心集；`[群成员画像]`：G 成员名单上每人的公共画像前 5 条；`[我自己的原则]` |

群聊不按当前发言人或被 @ 的人挑选内容。事实小节每行是事实正文（连续空白折成一个空格）加 `（fact:ID）`，
可用 `search_memory(fact_id=…)` 读取正文与本会话可见的证据原文；记忆依据规则写明这一点。没有条目的小节不输出；全部为空时整段不输出。
事实小节里同一 fact 只出现一次，先出现的小节保留。画像是概括，不参与这项去重。
明确事实按发布时的状态保留前 30 个位置。根据发布后第一次状态变更前的记录，撤回、纠正、过期或争议中的原条目只留空位，
超出上限的事实到下次 Dream 收尾再补位。新增事实不占位置、不增加计数。

**过滤**（每轮重新判定，核心集不需要随事实变化同步）：
- 共同条件：active、`conflict_state=clear`、未隔离、未过期；kind 为 fact 或 preference；
  人物事实的 authority 为 explicit 或 self_report，主人人物（原人物与根人物）enabled。
- 核心集条目必须属于该行的主人：群行只收该群的 group 事实，SELF 行只收 SELF 事实。
- 私聊中，任一证据（聊天事件或工具回执的触发事件）来自别人的私聊或无法追溯会话即排除。没有证据行的事实允许。
- 群聊：至少有一条证据，且每条证据都直接指向一条聊天事件、该事件所在会话的 `space_id` 是本群。
- SELF 原则：visibility 为 global，私聊里另含可见人物是对方的 private，群聊里另含可见群是本群的 group。
- 列表里的 ID 不再 active 时，沿 `supersedes_id` 指向它的最新事实、否则沿已提交 Dream 操作的输出，
  走到已发布且 active 的后继再套用全部条件。没有已发布后继就跳过。

**核心集**存于 `memory_resident_sets`（schema `0162`，`0164` 起只允许群与 SELF）：一行一个主人（群或 SELF），
有序 fact ID 列表最多 10 条、来源 `dream` / `owner`、挑选水位 `considered_through_fact_id`、
列表每变一次加 1 的 `revision`。表里没有记忆正文，是可删除重建的派生数据。写入先在 reader 里校验
条数、主人一致与共同条件，再用一个短写事务提交；SELF 行只由所有者写。
Dream 每日批次在全部簇处理完后对到期主人运行一次挑选步骤（候选为共同条件下、属于该主人且非明确事实的事实），
`source='owner'` 的行跳过；所有者通过 `yuki memory resident` 子命令查看、渲染、改写、锁定与解锁。
设计依据与验收见[记忆分层 P1 实施任务书](../history/2026-11/Yuki-记忆分层P1实施任务书-2026-11-21.md)。
人物核心集（原 `[关于对方]`）已由人物画像替代：迁移 `0164` 删除 `owner_kind='person'` 的行并收窄 CHECK，
挑选步骤、CLI `--person` 与人物合并时的水位清零一并删除。

## 人物画像

每个人物根至多两份画像（`memory/profiles.py`，schema `0164`）：公共画像与私人画像，每条有正文、可选小节和全部依据 fact ID。
每份还可有带依据 fact ID 的**可查话题**（schema `0166`）。这些话题来自画像正文未展开的事实，模型可按需用 `search_memory` 查阅。画像只引用该人物（按根，含并入的人物）的 **person** 事实，共同条件同常驻段；
person_group 事实与经历不进画像。

**可见条件**（`memory/resident.py`，每轮与每次维护重新判定）：
- 公共：至少一条证据直接指向任一群（不是私聊）的聊天事件，且没有任何证据来自别人的私聊或无法追溯的会话；
  本人私聊证据与群里的工具回执不排除（`public_profile_evidence`）。
- 私人：每条证据都来自本人私聊（直接事件或在那里触发的回执），没有证据行的事实也收；明确事实不进私人画像，
  它们照旧逐条常驻（`private_profile_evidence`）。
- 健康、性、财务类内容两份画像都不写，只靠维护指令与所有者过目，程序不校验。

**存储**。`memory_profiles` 一行一份画像（`(person_id, audience)` 唯一）：当前版本号（0 表示还没有）、
上次成功处理时可用事实集合的签名（升序 ID 用逗号连接后的 SHA-256）、上次尝试时间与所有者锁。
条目只存在 `memory_profile_versions`：每个版本一份全文快照（条目 `entries_json` 与话题 `topics_json`；
`0166` 之前的版本话题为 NULL），来源 `dream` / `owner` / `program` 与原因，只追加不改写。整人遗忘在同一事务里删除被遗忘者及其事实受影响（被删除、或证据来自其回执或被抹除事件）
的人物的整份画像与全部版本；单条事实失效只影响渲染，快照保留；人物并入另一根后，旧 ID 下的画像行留作历史，读写都按根解析，不渲染、不清理。`memory_space_members` 每群至多 5 行
（名额 1–5，人物外键级联），来源 `dream` 或所有者固定的 `owner`。三张表都是派生数据，删除不丢事实。

**渲染**（常驻段内、`[我自己的原则]` 之前）：私聊渲染对方两份画像的全部条目；群按已发布的名单顺序渲染，
每人一行名字 `· 主名（person:根 ID；同一人另有 person:旧 ID…）`（历史消息信封用事件当时的 Person ID），
再列公共画像前 5 条；没有可显示条目的人不输出。条目行 `- [小节] 正文（fact:a,b）` 只显示前 2 个编号。
渲染时逐个核对画像原本引用的编号及其当前可见性，后继由 Dream 维护时解析，**任一编号不通过整条不渲染**；
下一次激活起生效，同一激活内已组装的 system 消息不变。当前消息不放画像。
话题按同一规则逐个复核，通过的在该画像条目后合成一行 `- 可查话题：A、B、C`（不显示编号）：私聊里对方两份
画像各一行，群里每位名单成员只有公共画像一行；条目与话题都没有通过的成员不输出。私聊来源的话题因此只进本人
私聊。依据规则写明话题与当前话题相关时可以 `search_memory`。

**维护**（Dream 全部簇处理完、`finalize_run` 之前，与群核心集同一挑选步骤，`memory/profile_selection.py`）：
1. 名单：窗口为上一次已收尾运行（completed / partial_failed）的 `started_at` 至本次 `started_at`，
   没有时取之前 24 小时；一次只读查询按（群，作者人物根）计数窗口内的入站人物消息（keeper 的 message，
   排除 Yuki 与停用人物，合并人物按根合计），每群取前 5、同数按根 ID；窗口内没有消息的群与所有者固定的群不变。
2. 程序清理：每份有条目或话题的画像（含锁定的）按渲染规则校验，失效条目与话题整条删除、编号换成后继，
   写 `program` 版本（原因列出失效 ID），不调模型、不改签名。
3. 到期：公共画像维护名单上的人与窗口内有私聊的人，私人画像只维护后者；可用集合非空、未锁定，且签名变了
   或当前版本还没有话题（`topics_json IS NULL`，`0166` 之前写的版本，只到期这一次）即到期。
   群核心集先按 P1 顺序，再按上次尝试时间（从未尝试的在前）、人物 ID 排画像，同一人的私人画像紧跟其公共画像；
   每次运行至多 `MEMORY_RESIDENT_MAX_SELECTIONS_PER_RUN`（默认 24）个主人，每个一次 `memory_dream` 结构化调用；
   与 Dream 簇处理、群核心集挑选和经历比较相同，输出未通过结构校验时带校验错误重试一次（第二次请求同样计入
   `model_calls` 与模型请求记录，仍只占一个主人名额），程序不截断模型输出。
4. 调用：公共输入只有 `cur_N`（现有条目）、`current_topics`（现有话题）与全部公共可用事实 `f_N`；私人输入另有
   只作参考的 `ref_N`（本人明确事实与本轮之后的公共画像条目）。完整更新给出 `entries` 与 `topics`，理由可省略。小节自由命名，排版空白合并，条数与字数不影响写入。
   每项引用本次提供的 `f_N`，不能引用 `ref_N`。在 reader 复核来源可见性。部分来源无效或缺项时，只补充有效结果，
   保留原条目与话题，不推进整份已处理签名。两列都明确提交时可用空列表清空。整份无法使用时只记尝试。
   提交事务比对调用开始时的版本号与锁，所有者在调用期间改动或锁定时
   放弃写入（`memory_profile_abandoned`），保持到期。条目与当前相同只更新签名与尝试时间。
`DreamHealth.resident_pending_owners` 与 `resident_oldest_pending_at` 同时计入到期画像。

**读写代价**。画像按批读取。
名单按 `(space_id, position)` 一次取并解析到根，当前条目与话题按 `(person_id, audience)` 与 `(profile_id, version)`
同一条语句一次取，话题与条目在同一批复核里核验，被引事实按主键批量取、证据按 `fact_id` 一次取，名字与并入 ID 一次取；读的行数是
本轮条目与编号数。名单计数按 `ix_chat_events_scope_time (scope_type, occurred_at)` 只读窗口范围；
到期判定一次取全部被维护人的 person 事实（`ix_memory_facts_scope_status_updated`）与证据；程序清理对全部
画像一次批量校验。写事务只按主键 / 唯一索引写画像行与版本行；整人遗忘按 `person_id` 删除画像，不读版本 JSON。
规模实测与语句计划见 `tests/integration/test_memory_profiles_scale_e2e.py`（`YUKI_PROFILE_SCALE_E2E=1`）。
设计依据见[记忆分层 P4 人物画像任务书](../history/2026-11/Yuki-记忆分层P4人物画像任务书-2026-11-22.md)；可查话题见
[记忆意图召回评估](../history/2026-11/Yuki-记忆意图召回评估-2026-11-22.md)。

## 经历目录

system 消息末尾的“经历目录”（`memory.episode_index`，静态贡献，priority 5）只带已发布的目录。
当前消息不附近期新增经历。正文由模型按需调用 `search_memory(fact_id=…)` 获取。
`memory/episode_index.py` 的 `EpisodeIndex` 每轮只读渲染，不调用模型，不写库。子 Agent 与插件轮不带。
渲染失败时 `ContextAssembler` 记录 `memory_episode_index_render_failed`，本轮省略该目录。

**标题**存于 `memory_facts.title`（schema `0163`，只有 episode 使用）。由写这条经历的那次模型调用给出：
自省 `episodes[].title` 可选。Dream recompose
的 episode 按输出位置取可选的 `focus`，synthesize 沿用锚点标题；Main `save_memory` 不带标题。空标题按无标题存 NULL，
不会让整次输出校验失败（缺标题不是准入条件）。
标题不进入 FTS5 trigram 索引、Embedding 文档或 Dream 事实签名，但参与[短词扫描与词法打分](memory-v2-retrieval.md#词法打分)。

**可见范围**与常驻段同一套证据规则（`memory/resident.py` 的 `evidence_origins`、`private_evidence_visible`、
`space_evidence_visible`）；长期印象的候选、比较输入与渲染三处都先过这套判定：
- 共同条件：kind=episode、active、`conflict_state=clear`、未隔离、未过期、authority 不是 third_party，
  person／person_group 经历的主人人物（原人物与根）enabled。
- 与 P 的私聊：P（按根）的 person／person_group 经历与 visibility 为 private、可见人物根为 P 的 SELF 经历；
  任一证据来自别人的私聊或无法追溯的会话即排除，没有证据行的允许。
- 群 G：G 的 group 经历、主题群为 G 的 person_group 经历、visibility 为 group 且可见群为 G 的 SELF 经历；
  至少一条证据，且每条都直接指向 G 的聊天事件（工具回执证据不算）。群里不列 person 范围的经历。

**存储**：`memory_episode_indexes`（schema `0165`）每个会话受众一行（私聊按对方人物根，群按 space；两条部分唯一索引），
存“最近”列表（按排序键升序）、长期印象（展示前 10 条，超出部分计入月份，`fact_id`、进入时间 `since`、来源 `dream`／`owner`）、
按月计数、`through_fact_id`（这一行整理到的最大 fact ID）、`locked` 与每次写入加一的 `revision`。
行是派生数据，只存 fact ID；删掉整张表不丢事实，下一次 Dream 收尾或 `generate` 可重建。
私聊行随人物遗忘级联删除；人物合并后按根取行，被并入者的旧行不再读到，其早于 `through` 的经历只计入月份。

**格式**：日期取 `coalesce(valid_from, created_at)` 的部署时区（`memory_dream_timezone`）日期，排序键为
`(日期, fact_id)`。目录首行写“截至 MM-DD 的每日整理”（行的 `as_of`），其后三节：`[长期印象]`（按排序键）、
`[最近的经历]`（“最近”列表的最后 15 条，按排序键）、`[其余]`（行里存的按 `YYYY-MM` 计数，即本受众可见、
不在前两节的经历）；某节为空不输出，三节都空时没有目录。与 `as_of` 同年的日期显示 `MM-DD`，否则 `YYYY-MM-DD`。
同一条经历只出现一次，长期印象优先。标题折叠连续空白，不截断，为空时显示“（未命名经历）”。

**每轮渲染**先按受众读取目录行，无行直接返回空。仅按主键读取长期印象及已发布窗口列出的经历和相关证据，
不扫描整理后新增的事实。失效、被替代、不再可见的原条目立即隐藏，后继由 Dream 的目录整理步骤决定。
窗口中最近 15 条经历与当日尚未发布的新记忆分开处理。

**Dream 收尾**（`memory/episode_selection.py`，在 `ResidentSelection.run` 里群核心集之后、画像之前，三者共用
`memory_resident_max_selections_per_run`）：
- 只读准备：全部行、最大 fact ID、`id > min(through) AND kind='episode'` 的主键范围（判断新经历：沿 `supersedes_id`
  回到根，根大于这一行 `through` 才是新经历，改写出来的新版本不是）、全部 active 经历及其证据（两条语句，
  按受众分组判定可见并重算月份）。候选准备按受众分组，写入逐个受众核对。
- 每个受众：`S` = “最近”列表（后继按根处理：自身改写接替原位；并入或与别条合成的直接删除；证据不再合本受众、
  过期或没有 active 后继的删除）∪ 新经历，两者都去掉已在长期印象里的 ID，按排序键排；最后 15 条留下，其余是离开者。
  争议、隔离与主人停用是可恢复的隐藏：这样的条目（长期印象与“最近”里的，以及此时写入的新经历）留在行里原位，
  不渲染、不计入月份、不进候选池；隐藏的离开者留在列表前部，恢复可见后再比较一次；隐藏的长期印象原样保留。
- 有可进池的离开者且未锁定：一次 `memory_dream` 结构化调用（温度 0.1；结构校验失败时带错误重试一次）。候选池 `c_N` = 现有可见长期印象 ∪ 可见离开者，
  按排序键编号，每条只有 `ref`、`title`、`content`、`date`，不标新旧、不给 importance、进入时间或任何次数；
  超过 `memory_dream_max_input_characters` 时离开者只给放得下的前缀（至少一条），其余留在列表前部、不渲染、计入月份，
  下次再比。输出 `selected` 与可选的 `reason`。别名未知、重复时整次作废，
  这一行完全不动（记 `memory_episode_memorable_rejected`）。池里没选上的都归档，以后不再进任何比较输入；
  新选上的 `since` 为本次，留任的不变。空位不从归档回填。
- 锁定的受众不调模型，离开者直接归档；没有离开者的不调模型。需要调用而没轮到的受众这一轮完全不变。
- 写入：每个受众一个短写事务，按主人取行、比对读到的 `revision` 与 `locked`（所有者在调用期间改过即放弃），
  写入两个列表、月份计数、`through`（本次读到的最大 fact ID）、`as_of`、`revision+1`；内容没变的行只把 `through`
  推进（按主键的 UPDATE，不加 `revision`，目录字节不变）。事务内不等模型、不查证据、不扫描历史。
- 被想起不等于更重要：聊天提到、`search_memory` 读到都不写任何东西；归档的经历不会回到窗口；Dream 把重提
  合并回原条时原条 ID 不变（merge 与 resolve 使用模型指定的来源锚点，显式记忆仍受原保护。synthesize 和 recompose 不要求提供锚点，分别取参与合成或每项重组的来源中 ID 最小的一条），合并出的新版本按根判断不算新经历。
  Dream 指令写明“后来重提、回忆或复述一件已有记忆的经历……merge 到原条”，比较指令写明重提不因此更值得记得。

所有者通过 `yuki memory episodes` 子命令渲染、检查、查看／改写／锁定长期印象、生成与写入首版、回填与改写标题、
查看状态（见[Memory 质量运维](../operations/memory-quality.md)）。设计依据与验收见
[记忆分层 P2 经历目录任务书](../history/2026-11/Yuki-记忆分层P2经历目录任务书-2026-11-22.md)与
[P2.1 经历目录精简任务书](../history/2026-11/Yuki-记忆分层P2.1经历目录精简任务书-2026-11-23.md)。

## 维护与变更边界

维护只根据事实自身 valid_until 处理到期失效，不按年龄、固定置信度权重或 scope 容量淘汰历史。
模型审计、重复合并治理队列、归因与强化运行链已退休；管理权限和真实 SQL 来源审计保留。

- 证据明细及 readable evidence count 共用同一 SQL 来源谓词，按 canonical event、普通
  tool receipt 或无事件 SELF 执行的原回执核验来源、owner、隐藏状态及 SELF 可见范围。
  明细、证据新增与既有 SELF 运行的 Memory 依赖核验共用同一 SQL 来源条件，不逐 evidence 查来源。
  `self_initiative_fact_condition`（`read_self_initiative_revisions` 与参与续接核验共用）只用于明确 fact ID，
  核验 active、verified、有效时间、当前群或可见 SELF 范围，并要求至少一条当前可读证据；
  不以最新 32 条证据或 32 个 fact ID 判断可读性。
  后台 Memory 种子扫描、分页游标和无 ID 候选枚举已删除，主 Agent 的按需查询、自省、Dream 与真实 SELF 来源解析保留。
  内部证据聚合读取全部可读来源，不以固定条数截断历史尾部；原始 confidence/authority
  和来源资格保留。无消费者的完整 lineage 装配入口已删除，原 operation/result/source 账本保留。
  Memory mutation 与 Dream 先用 `Database.read_session()` 的只读快照
  准备实际证据、复制目标和两跳关系，再关闭 reader，进入统一 FIFO 的 `immediate_session()`。
  writer 在取得连接前排队，不把 reader 升级为 writer，也不再由 Memory 自己重试 BUSY。
  关系查询沿来源和目标两个方向扩展，每一跳保留此前所有端点。端点集合没有扩大时，
  下一跳已由本次查询覆盖。写入时按最后一次查询的端点集合重新读取全部相连关系，
  逐项核对关系 ID、来源、目标与类型，覆盖前一跳。原证据 ID 和字段、来源资格、复制目标
  仍在当前事务核验，关系条数相同或 fact.updated_at 未变都不足以证明来源有效。
  不相关的数据库提交不会使准备自动失效；实际来源、选择或权限改变仍拒绝原变更。
  同一归并集合用于当前人物权限，原 raw owner、来源和指纹保持原件。
  事实、证据、状态事件与原 mutation/operation/request 回执一次提交；未知提交先读原回执，
  不重跑模型或外部效果，取消继续传播，embedding 调度在提交后。
  偏好按键删除、到期维护只依赖当前小列与关系 SQL，直接在短 writer 处理；不准备证据正文。
  到期候选写时仍须处于 active/contested 且已到期，不能覆盖发现后形成的 superseded 状态。
  Dream 操作失败先核对原 cluster 的 committed operation 或 applied preview 回执，
  空 actions 同样按已应用的原结果恢复，保留实际提交计数和累计预算。
  已保存的 ReflectionCheckpoint 与匹配来源指纹的 Dream ready preview 可继续纯数据库收尾；
  模型额度只约束新的实际 Provider 请求，不阻止原已付结果提交。没有保存的输出不能凭 usage
  重建；未决提交不授予重放资格。
  原来源隐藏、擦除或当前授权、执行 generation 实际失效时拒绝旧计划，不能写入一个无证据事实。
  账号换绑本身不改写原 canonical owner，也不单独增加旧计划的拒绝条件。
  Dream 将实际模型输入、选中证据身份与内容及 canonical 分区纳入输入指纹，持久 preview
  复用同一指纹；读阶段核模型输入，writer 复核对应实际来源，证据数量不变不能证明原来源有效。
  正常运行的新模型输出也先写入现有 ready preview，再按原输入提交；准备或写入失败后复用
  该原件，不重新购买模型结果。应用精确对应原 preview 身份，与事实变更一起标为 applied。
  临时工具回执清理保留现存 ReflectionCheckpoint 的 tool_map 实际引用，未写完的普通自省
  不会因回执到期丢掉已付输出的来源；解除引用后按原到期规则清理。
  准备材料仅供本次领域提交消费，提交或回滚后释放，不增加持久 revision 或事实源。
  后续写入只累计实际新增证据；版本复制同时批量核验原来源与新目标资格，批量插入后
  更新临时计数，写入期间不重新扫描历史。必要的主键、状态、来源／owner 最终
  复核及两跳关系短查询保留，不以 writer 内零 SELECT 作为验收条件。
  共享事务调用者在 reader 准备完整批次，通过 `prepare_write` / `use_prepared_write`
  将领域证据交给同一个 writer；供给的 session 一直复用，writer 不另开 reader 扫描历史。
  Control 的确认／隔离保留原能力判定；revision 核验、savepoint、审计和回执仍共用
  同一事务，证据准备早于本次首写，不拆分提交。旧管理入口和偏好入口通过 Memory
  mutation 提交事实与原变更回执，完成后不另写一笔管理审计。MemoryAdmin 构造必须提供
  mutation 与原 ledger，不再保留第二套事实写入模式；不存在的事实沿原接口返回 None/False。
  新版本先登记本次已验证证据，再复制其他原来源；同一事件的多次独立修改各认原调用 ID，
  不用旧版本的 evidence confidence/关系覆盖新版本的真实修改。原事实与原证据保持原件。
  新自省结果以实际 run ID 原子登记，不从旧 delegation_mode 字符串反推归属。
- 永久证据不按样本数压缩删除。Evidence compaction 的新任务、装配和配置已退出运行链；
  原表、run/item 和删除回执仅保留真实历史诊断。Dream 的模型输入可按请求预算选择证据摘录，
  合并或重组事实时仍复制全部当前获准原证据。显式隐私删除与未引用临时回执清理按各自权限和引用规则处理。
- 不用 /ai new、清空事实或重建 embedding 掩盖队列/召回问题。
- 管理入口按真实消费者调用领域服务；元数据、正文与修改分别授权，secret 不返回。
- [第三方事实写入](memory-v2-third-party-facts.md)、
  [质量架构](memory-v2-quality.md)仍是对应领域合同。
  历史验收记录不覆盖本页。

Memory mutation 的来源与候选可并行准备，不使用进程全局锁跨外部查证串行所有变更。
提交使用主库统一 writer、当前来源/owner 复核与原 mutation receipt；重查必要身份关系复用当前 session，embedding 在提交后。

Hygiene 因缺少有效来源失效的 fact 使用 `invalid_provenance`，与状态事件一致。
原历史原因仍可读，不回写旧事件。

人物遗忘在同一 WAL 读快照准备完整人物族、原账号时段和实际相关源，再进入短 writer 核对来源后清退；
包含新匹配行的复核，不以全库隐私 token 或无关 run 变化拒绝写入。
删除覆盖无 Binding 的归并人物，跨平台同号或账号后来的其他真人不扩大删除范围。
Sandbox 的原私有任务和 continuation 随实际来源清退；其他作者的引用断开但正文保留。
退役的 SELF 候选保留历史读取；显式遗忘按实际事件和证据引用清退相关候选正文，
不会只删除 evidence 留下父候选，也不按旧外部数字标签扩大到其他平台同号人物。
群自省检查点中的实际被擦来源及旧事实/候选副本同样清退：首写前按内部来源准备 run ID，
短 writer 只清其 checkpoint JSON，保原请求、运行状态、累计预算及已提交结果，不清同群无关原件。
主动任务的实际被擦除来源及其敏感回执清退；只有 target_person_id 命中时置空目标，保留其他群 SELF 原经历、证据与反馈。

Dream 新预览指纹使用实际模型输入、canonical fact 与原证据。旧已付预览的传输标签只通过原主体历史绑定重建旧编码，并精确匹配完整指纹；真实证据变化仍使原预览失效。收尾不重置预算或重复购买模型结果。

当前检索结果按归并后的人物组织展示与排序，原 fact/evidence 对象及 ID 保留。名称只是当前查找与展示资料，不参与原已付模型输入的证明。自省仍按原 raw Person/Space 的源水位独立扫描和恢复，Main、工具和 Dream 的当前可见 Memory 读取使用归并语义；不拼接已执行 batch、游标或回执。
