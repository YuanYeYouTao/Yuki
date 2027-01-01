# 聊天记录读取

Main 用 [`read_chat`](../../src/yuki/social/tools.py) 检索和定位原事件。Social、个人入口、Client、Plugin
共用 [`EventLedgerRepository.query_history/history_around`](../../src/yuki/persistence/event_repository.py) 和原事件事实提取，各接口只组自己的信封。
查询使用同一只读快照，没有 DML；原作者、Conversation、授权与已发生回执沿共同开发约束。
公共上下文里事件只按内部 ID 互相指向（`回复:#T`、`转达:#C`），模型要看被引用或原因事件的原文时用
`read_chat(around=123)` 按内部整数 ID 查（显示为 `#123`）；账本外引用的平台文本是该事件自身的快照，以 `quote` 字段返回。

## 范围与页

显式查询读取 Yuki 实际参与并已入账、当前真实来源获准读取的完整原账本，覆盖各平台。
目标认内部 ID，Binding、Person、Space 和 Conversation 使用同一读取授权，不要求 App/ACP 来源。
当前 actor、委托范围、插件批准、keeper 及隐私沿原合同；每条结果保留原 Conversation、平台和作者来源。
`/ai new` 只清理聊天上下文，不删除永久账本或截断显式查询；自动上下文的 starts_after、
FrozenFragments 与 generation 继续沿原上下文和原执行合同管理。
未给 target 且不带筛选时浏览当前 Conversation；带 query、author（Person ID 或 `yuki`）、has、platform、
scope、since 或 until 任一筛选时，未给 target 即一次检索所有当前获准的已入账 Conversation，不按平台名单枚举。
platform 为真实平台标识，scope 可选 private/group；所有来源条件与 target 取交集，
未知或无交集时返回空结果，不回退到当前会话或全局。target 是恰含一个内部 ID 的对象
（person_id／space_id／conversation_id／binding_id／operation_id）。
显式 Person、Space 或 Binding 可选择多个真实入口，直接在该集合内
查询，不要求模型逐个挑选候选。around 由内部事件 ID 定位原 Conversation。
结果的 sources 给出可读会话名与来源目录（conversation_id、platform、scope、name、thread_id 及主体 ID）；
事件只保留一套名字、不输出 null，结果跨多个会话时才逐条带 conversation_id。只返回消息事件，插件外部事件不在
模型结果中；附件以 `attachment` 标序号。
跨入口命中作为有来源的工具证据返回，不拼接各 Conversation 的自动上下文。
人物筛选使用原作者 Person 的当前同人族；账号转移、改名、解绑或无账号不改写旧作者。

普通用户轮、群 SELF 与定时轮的显式检索范围由 Yuki 的已入账会话和当前来源决定。群里的请求也可能读到其他人与 Yuki 的私聊。委托读取（`read_target_id`）和插件后台轮另按授权范围收窄。能检索到消息不改变原作者、当前委托或发送权限。
依据见[长期在意与跨会话感知调研](../history/2026-11/Yuki-长期在意与跨会话感知调研-2026-11-23.md) §8；自动出现的常驻段和经历目录另见 [Memory](memory-v2.md)。

`find_contacts(name?, account?, target?, type?, platform?, limit?, cursor?)` 查询人物（type=person）或群（type=group）
主体，每项返回当前可联系入口（binding_id、platform）与真实历史 Conversation（原 find_conversations 已并入）。
名称、平台账号、内部 ID 与会话是不同信息（#884）：name 按人物显示名、全局别名或群名包含查询，人物只含曾有真人入站的；
account 按平台原生账号或群号精确匹配，人物取该账号当前 active 的 AccountAssignment 所属 Person（合并后取当前根），
群取 active SpaceBinding，已结束的归属不产生候选，也不按昵称或旧绑定重建归属；platform 与 type 只收窄范围。
空页附 `note` 说明只覆盖已观察的人物和群、不代表对方不存在或不是好友，并给出可换用的参数；非空页不附。
已知内部 ID 用 target 直接读取，停用的人物和已结束的入口仍可发现。不存在的 Person、Space 或入口返回 `target_not_found`。
普通群候选只发现启用的群，跨群管理和实时账号列表见[管理目录](control-plane-foundation.md#聊天中的管理)。
原 subject_ref、current_speaker 等人物引用选择器已删除。来源按原入口事实读取，legacy 缺失时保未知，
不按今日主动发送路由猜测。历史入口不要求目标现在启用、Binding active 或曾有真人入站；
当前 actor、实际委托与插件批准仍在读取处核验，发送沿自己的当前资格执行。
目录先人物后群、各以内部 ID 升序分页，同一不透明 cursor 续页；limit 为缺省页大小而非总数上限；来源筛选先于分页。
委托读取的 `read_target_id` 只开放该主体，其他目标返回 `history_scope_denied`。
不要求先查询主体或选择平台、群私聊和话题层级。没有 view 切换，不注册旧执行别名。

`target.operation_id` 沿原发送回执定位。`SocialOperation.event_id` 是存活 FK，原事件和 Conversation 另存永久事实；
原件删除后返回 missing 与原效果状态，不能用 recent 或后来消息代替。回执继续核原来源归属，
另传锚点按其真实 Conversation 和当前读取授权定位，不借回执扩大委托范围。
查询分条发送的父操作时，`receipt_status` 按原计划和每段回执汇总。`send` 的即时结果与回执查询共用
同一段落投影（`part_views`，#876）：按原计划顺序给出 `index`、`kind`（text、image、file、同条带文字时如
`file+text`）、`status`、`operation_id`、`event_id` 与 `error`。模型侧状态只有四种：succeeded 已确认、
failed 明确失败、unknown 已交给平台但结果未知（原 uncertain/executing）、not_sent 未交给平台（原 prepared
或缺失的子回执）；not_sent 的段没有可核实的尝试，不给操作号。投影不复制聊天正文。异步表情是独立结果，
即时结果与按原操作查询都放在 `sticker`，不并入正文段落。
未确认的段落可查原操作，不推测事件号、不重发。

单会话与跨会话页均按内部整数事件 ID 排序，用 N+1 真实命中证明还有更多，next_cursor 指最后返回的命中，
没有更多时省略。order=recent 向较小 ID、oldest 向较大 ID 前进；删除页尾不妨碍续读。页间实时变化可改变后页，不另设
签名、epoch 或静态导出协议。SQLite 原生 AUTOINCREMENT 保证事件 ID 在删末尾或清空后仍不复用。
limit 为正整数，没有 50/100 条经验上限；`CONVERSATION_HISTORY_AROUND_CONTEXT`（默认 6）只作 around 邻文缺省值，不截断显式请求。

邻文沿各锚点原 Conversation 和读取授权，按锚点 ID 分别有界读取。邻文不继承
关键词、作者、日期和媒体筛选；与匹配结果去重后标记 context，不扫描远隔锚点之间的整段。
列表与检索的 `context` 邻文默认 0，给出时前后各取该条数；已核实结果不重查中心，
两侧直接读取所需数量，不为侧页多探测N+1。
limit 只计命中结果，邻文不计入。around 先定位实际中心，中心仍与 target 取交集；around 唯一的命中就是锚点，
所以任何正整数 limit 都不改变结果，可随 target 与 context 一起给出（#879）；加其他筛选、cursor 或 order
返回 `around_with_filters`；结果按事件 ID 升序呈现。锚点自身带合并转发时
结果另附第一层 `forwards`，见[工具内核](tool-kernel.md#合并转发读取)。
`read_result` 的 cursor 只翻阅一次调用已经保存的载荷，聊天 cursor 才查询下一批原事件。

## 字面匹配与索引

完整字段按 NFKC、casefold、NFKC、Unicode 空白折叠处理；基础表示与完整 OpenCC t2s 表示
分别匹配。正文和每个 current ASR 片段独立，不匹配回复 ASR、JSON 键或拼接片段。
模型的 `query` 按空白拆词、全部命中（原 match=all 的缺省语义；模型工具不再提供 match、exclude 与
event_kind）；共用内核的 all/any/phrase 与 exclude 均为字面语义，最终精确核验。原文、原提及、两种时间和稳定附件编号
原样呈现；ASR-only 命中返回实际转录证据。附件过期不删消息元数据，也不重新下载或调用模型。

唯一 `chat_history_fts` 使用 Conversation 前缀的完整 1/2/3-gram、contentless-delete、detail=none。
每事件最多追加两个稳定原作者词元（Person、author_kind），不复制 gram，不存当前 root、权限
或 generation。文本和作者条件合成一次 MATCH；人物族只在本页读快照解析一次，原 SQL 再核真实作者。
日期、媒体与文字共同组成候选SQL，不因附带元数据关闭FTS。一个请求只执行一次候选语句，
同一只读快照显式分块读取，精核到N+1真实命中或EOF后关闭游标；假候选不提前解析完整事件JSON。
没有文字/exclude精核时SQL行即真实命中，SQL直接限制N+1；需要精核时不截断候选。
有全文候选时媒体用事件ID相关EXISTS；无全文候选时保留媒体IN集合，避免稀疏媒体逐聊天探测。
没有逐rowid重启MATCH、常态补缺查询、扫描预算、缓存结果旁路或运行时索引就绪服务。

ID 页可 seek 后早停；全文成本取决于真实倒排与精核文字，日期窗口可能需要局部排序。
仅 exclude、全部 gram 假阳性，或很宽的日期/媒体范围叠加稀有词，最坏仍核完整合法候选集合。
应用层分块不能消除SQLite首fetch前的引擎排序，单SQL不独立证明更快。
原测量见[查询及维护测量](../history/experiments/chat-history-448-2026-10-22/README.md)，
新定位索引/候选流对照见[来源与查询执行测量](../history/experiments/history-source-query-2026-10-22/README.md)，合成读数不冒充线上延迟。
CPU转换退出事件循环；SQL启动和每次fetch取消会中断同一SQLite driver并等待操作退出、关闭游标。
重复取消继续等待这次原操作和游标关闭，保留首个异常，不另开查询或结束供给者的事务。
调用者提供session时不代提交/回滚，原快照由事务拥有者结束；独立OpenCC本机调用不能硬抢占。

## 写入与升级

真实入站、出站、外部事件、编辑、ASR 和遗忘在首次写入前准备非命名 gram，按实际裁定的
Conversation 在原事务中同步替换 FTS。纯资料、视觉摘要与当前路由变化不重建文字索引；删除由
固定触发器清退。准备退出只读快照后进入统一 writer，按当前原始字段复核来源，再与账本同提交；
来源改变只重新准备纯数据库部分，提交未知沿原回执处理。writer 内不做 OpenCC 或历史扫描。

升级需停业务 writer。0144 准备最终结构、原回执来源和原生事件序列，0145 发布完成版本。
两者之间锁外分页转换、短事务直接装载最终索引。中断时只重建未完成派生结构；完成后正常启动
不扫全库、不再回填。`init-db` 与支持的 Alembic upgrade 目标复用该入口；`--sql` 无法执行数据
转换，不能伪造完成 head。部署镜像要求真实 SQLite contentless-delete 能力，冻结旧桥和 Memory FTS 保留。

## 复制结果与隐私

Host 用实际 source_event_ids 与读取时隐私代次跟踪复制结果，独立于模型载荷及激活事件集合。
组合调用、Work 证据、Memory 工具回执和 Artifact 保同一来源；遗忘按这些原事件清退跨会话副本，
并沿各消费者原提交边界核验，迟到发布不能复活正文。查询不加入 Main 的输入依赖，也不新增跨消费者锁。
旧已付请求、旧调用键、预算和真实发送回执保持原事实；退役工具只读原 accepted receipt，不注册新执行别名。
