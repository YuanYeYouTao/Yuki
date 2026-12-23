# Memory 来源审计与维护

以下命令必须指向明确的数据库。来源 audit 只读，不自动修复历史缺链，也不将同 key 独立事实当成冲突。

```bash
yuki memory audit --database-url <database-url>
yuki memory stats --database-url <database-url> --hours 24   # 含按周的自动提取新增与当次任务口径条数、自省每 100 条消息经历数
yuki memory hygiene scan --database-url <database-url>
yuki memory hygiene apply <fingerprint> --database-url <database-url>
yuki memory hygiene rebuild-fts <fingerprint> --database-url <database-url>
```

apply 和全量 FTS 重建是明确的维护动作；先查 scan，再核对原指纹和备份。不要通过清库、重置预算或重新调用模型掩盖已提交效果和历史缺链。

自省和 Dream 的请求登记发生在实际 HTTP 派发前。payload 构造失败不产生请求计数，HTTP 重试逐次登记，累计请求账本不因重启重置。
自省只从本批新事件和工具回执创建 SELF 资料，不加载全量旧事实或裁决 SELF 候选；
Dream 沿既有正式记忆、证据和分区做整理。普通提取不再生产 SELF 候选，历史行和原检查点不自动清空、解隔离或重跑。
额度只约束真实新派发：自省已有 ReflectionCheckpoint、Dream 已有来源指纹匹配的 ready preview 时，
直接沿原 run 和原 mutation/operation 回执完成纯数据库收尾，满额不要求重新调用模型。
未保存的输出不能由 usage 重建，来源失效或提交未决仍按真实事实处理。
新自省检查点不含旧版必填的 payload/fact_map/candidate_map；镜像回退前核对未完成的原已付输出及可用 reader，
不恢复旧数据库覆盖新事实，也不重新购买输出。显式隐私擦除会按实际来源清退敏感 checkpoint JSON，
保原 run、请求账本、已提交结果和预算；迟到返回不能将已擦正文写回。
未选择事实不自动写处理 checkpoint，批准的 Rebuild 子集可提交，未决项保持 REVIEW。

Dream 模型以本簇的局部事实别名、正文、scope/visibility/kind、事实元数据与证据摘录作判断。
模型请求移除 `subject_user_id`、`group_id`、`visibility_user_id`、`visibility_group_id` 四个外部定位字段；
原 DreamInput、来源指纹与持久 preview 的历史 codec 保留，不因这次模型输入调整重算旧 preview 指纹或重写原来源证明。

维护只按事实的 valid_until 处理到期；不按来源、置信度、年龄或 scope 容量隐式遗忘。旧的归因、强化、Activation 和按相似度自动注入已退出。主 Agent 仍按[常驻记忆与经历目录](../architecture/memory-v2.md#常驻记忆段)装配资料。统计或健康检查不证明模型实际使用或自然聊天质量。

普通提取任务按失败类别处理，不设次数阈值。传输、限流、鉴权等失败沿原 job 整批退避重排，保留累计 attempts 和错误。上游已回答但结果不可用（输出截断、结构不合法、安全或复述拦截）时，再买同一批只会得到同样结果：多条的批次在同次运行里对半拆开各自重提，单条以 `failed` 结束并记录类别（如 `StructuredTaskError:output_budget_exhausted`、`LLMInvalidResponseError`），不再自动重买；健康检查的 `failure_categories` 按类别计数，Rebuild 的选择项 `include_failed_live_jobs` 可显式纳入它们（#764）。
无事实结果正常完成；历史失败记录不因本次策略调整改写。
完成阶段的可信 SQLite BUSY 只重备原数据库收尾，不重新执行刚完成的提取。
普通提取未新增通用的跨进程模型输出检查点，不能把该收尾修复当作所有已付输出都可恢复。

永久证据抽样删除服务及其新任务、配置和装配已退役；旧 compaction 表与历史回执继续可读。
模型输入按预算抽取摘录不删除永久来源。显式隐私删除、失效事实的状态更新与未引用临时回执清理各沿原权限和引用规则处理。

查来源、facts 与后台任务时使用原内部 Person、Space、Conversation、event/run ID；
App/TG 无 QQ 投影不构成缺失主体。新查询每次执行当前 SQL 授权和事实筛选，
纯 query embedding cache 只复用向量。查询请求、向量缓存命中、失败和实际 usage 分别看待，
缺 Token 字段不算零，也不能当成 Main 模型缓存命中率。

Embedding 的可恢复失败与 Rebuild 的未提交失败按原任务、item 或 proposal 重新领取，
沿配置的重试等待间隔保留累计尝试，不按次数转 FAILED，也不因提交准备完成就第一次封口。
Rebuild 已提交事实与 proposal 回执共同核对，确认已提交不再次写入；历史失败状态保留。

## 常驻记忆核心集

**模型调用与写入。** `resident select`、`episodes generate`、`episodes backfill-titles`、`profile generate` 和 `hygiene task-scoped scan` 均可能调用部署配置的真实模型。[CLI](../../src/yuki/cli.py) 使用共享数据库记录模型调用。生成计划与 `--dry-run` 不提交对应的记忆修改，仍可能产生费用。

每轮 system 消息只自动携带已发布的常驻条目。新事实提交后可直接检索，Dream 收尾时再更新常驻段。
迁移 `0181` 沿最后一次已完成或部分失败的 Dream 回填发布位置。未运行过 Dream 的库须等首次收尾，主请求才自动带入常驻记忆与经历目录；首次收尾在 Bot 启动后随即进行，不需要 embedding。
管理命令的 `show` 查看当前编辑结果，按会话 `render` 查看主请求实际使用的版本。手工设置核心集、改写经历标题、
应用计划、回滚画像或固定群成员都要等下一次 Dream 收尾才一起进入主请求。停用 Dream 后，这些更新保持待发布。
撤回、失效、遗忘或失去权限的内容从下一次激活起隐藏。
人物不再有核心集（由人物画像替代，迁移 `0164`）。
下面的命令默认使用当前配置的数据库，也可加 `--database-url`。

```bash
yuki memory resident show --space <space-id> [--content]     # 或 --self
yuki memory resident render --conversation <conversation-id>
yuki memory resident set --space <space-id> --facts 12,34      # 写入并锁定（source=owner）；--facts '' 清空
yuki memory resident unlock --space <space-id>                 # 交还挑选步骤
yuki memory resident select --space <space-id> [--dry-run] [--content]
yuki memory resident status
yuki memory resident check > check.json
python scripts/verify_resident_check.py --database <sqlite-file> --check check.json
```

- 挑选沿用 `memory_dream` 模型路由。[挑选流程](../../src/yuki/memory/resident_selection.py)为需要模型判断的每个主人发起一次结构化调用。
  与 Dream 簇处理相同，输出未通过结构校验（如画像条目超过 40 字）时带校验错误重试一次，两次请求都计入调用次数，
  每次运行共享 `MEMORY_RESIDENT_MAX_SELECTIONS_PER_RUN` 个名额（默认 24）。先按已看水位与群 ID 处理群核心集，再让需要[经历比较](../architecture/memory-v2.md#经历目录)的受众占用名额，剩余名额按上次尝试时间等顺序用于[人物画像](../architecture/memory-v2.md#人物画像)。
  没轮到的留到下次。调用次数单独计数写进 `memory_resident_selection_finished` 日志（同时记名单窗口、
  更新名单的群数、程序清理版本数、到期与作废画像数及按 code 的作废计数、推迟的画像），不占 Dream 簇的
  `model_calls` 预算。每个群的换入、换出 fact ID 写进 `memory_resident_selected` 日志；画像写入、作废、
  放弃与清理分别记 `memory_profile_maintained`、`memory_profile_rejected`、`memory_profile_abandoned`、
  `memory_profile_cleaned`。
- `select` 在 CLI 进程内按 bot 启动时的同一方式装配模型运行时（环境变量、模型档案与已激活的重启覆盖），
  不需要 bot 在跑。锁定的群先 `unlock`，没有候选时不调用模型。SELF 原则由所有者手动设置。
- 群核心集的挑选结果只写 `memory_resident_sets`，不改事实，不产生 Dream 操作行，也不参与 Dream 回滚；失败记日志，
  该主人不变、留到下次，Dream 运行照常收尾。`DreamHealth.resident_pending_owners` 与
  `resident_oldest_pending_at`（`status` 同样输出）持续增长说明挑选长期没跑或一直轮不到。
- `check` 只对全部会话各渲染两次，输出渲染出的 fact ID 和两次不一致的会话；可见范围的独立复核在
  `scripts/verify_resident_check.py`，用自己的只读 SQL 逐条核对，违反条数应为 0。

## 经历目录

每轮按会话受众的 `memory_episode_indexes` 行渲染长期印象、最近 15 条与按月计数，
尚未发布的经历按需检索，当前消息不附增量；行只在 Dream 收尾与下面的所有者命令时写入（合同见
[经历目录](../architecture/memory-v2.md#经历目录)）。`<会话>` 指 `--conversation <conversation-id>`，由它解析出受众
（私聊按对方人物根，群按 space）。命令默认使用当前配置的数据库，也可加 `--database-url`。

```bash
yuki memory episodes render <会话>              # 已发布的目录、各部分 fact ID 与 through
yuki memory episodes show <会话> [--content]    # 长期印象：编号、经历日期、进入时间、来源；锁定与修订号
yuki memory episodes set <会话> --facts 1203,4012   # 改写长期印象并锁定（source=owner），至多 10 条
yuki memory episodes lock <会话>                # 不调模型，离开者直接归档，窗口照常前进
yuki memory episodes unlock <会话>              # 交还 Dream 比较
yuki memory episodes generate --all --out plan.json   # 从历史生成目录计划，暂不修改目录
yuki memory episodes generate <会话> --out plan.json
yuki memory episodes apply plan.json            # 修订号仍一致的受众写入；改过长期印象的自动锁定
yuki memory episodes status                     # 每个受众：落后、待比较、近 7 天换入、最早印象月份
yuki memory episodes backfill-titles --dry-run --limit 50
yuki memory episodes backfill-titles            # 只写 title IS NULL 的 active 经历
yuki memory episodes set-title --fact <fact-id> --text <标题>
yuki memory episodes check > episodes.json
python scripts/verify_episode_check.py --database <sqlite-file> --check episodes.json
```

- **首版播种**（部署 `0165` 之后）：`generate --all --out plan.json` 对每个有可见经历的受众，取全部可见经历按
  `(日期, fact_id)` 排序，最后 15 条作“最近”，其余按输入预算分批走同一个比较调用，折叠成至多 10 条长期印象；
  计划文件每个受众一项：`owner_kind`、`owner_id`、`base_revision`、`through_fact_id`、`recent_fact_ids`、
  `generated`、`memorable`、`reasons`。在部署环境内过目，不合适的直接改 `memorable`（fact ID 列表），再
  `apply plan.json`：行的修订号变了的受众拒绝（`revision_changed`，重新 generate），列出的 ID 此刻不可见的拒绝
  （`unavailable_fact`）；改过 `memorable` 的受众写入后自动锁定（想交还 Dream 就 `unlock`），未改的保持原锁定状态。
  新目录在 `apply` 后首次 Dream 收尾时发布。不播种时由 Dream 自动建行，按每天一次调用逐日折叠。
- `status` 每个受众一行：`through_fact_id` 与 `behind_watermark`（落后最近一次已收尾 Dream 快照多少，作废或没轮到的
  行会落后）、`recent`／`pending`（待比较：超出输入预算留到下次的离开者）、`memorable` 与 `locked`、`swapped_in_7d`
  （此刻仍在列表里、7 天内进入的条数；一周内换入又换出的不计，后继接替不计，是下界，精确值看日志
  `memory_episode_memorable_selected` 的 `added`／`removed`）、`earliest_memorable_month` 与其进入时间。
  某个受众连续几周换入 0 条、每天又有离开者（日志 `offered` 不为 0）、最早印象月份不动，说明现有印象在霸占。
- 连续作废（日志 `memory_episode_memorable_rejected` 的 `code`）时先 `lock` 解卡（不调模型、离开者直接归档），
  查明后 `unlock`。不加自动降级。
- `render`、`show --content`、`--dry-run` 与计划文件含记忆派生内容，只在部署环境内查看，不贴进仓库或 issue。
- `backfill-titles`：Dream recompose 产生的经历直接取 focus，不调模型；其余按 fact ID 升序、按
  `MEMORY_DREAM_MAX_INPUT_CHARACTERS` 分批走 `memory_dream` 模型路由，模型只能引用本批别名。修改 `title` 时以 `prompt_before_title` 保留发布前的标题，
  不改 `updated_at` 与正文，所以不会把这些事实重新排进 Dream。`--dry-run` 也会真实调用模型。
- `check` 只对全部会话各渲染两次，输出列出的 fact ID 和不稳定的会话；可见范围的独立复核在
  `scripts/verify_episode_check.py`，违反条数应为 0。
- 比较指令的离线重放（调用生产 `memory_dream` 模型，不写库）：`scripts/replay_episode_memorable.py`，三组虚构
  输入各跑正序、倒序，输出写 `test-results/memory-episode-memorable/replay/`（见 P2.1 任务书 §14.1）。

## 人物画像

每个人物根至多一份公共画像和一份私人画像。当前规则见[人物画像](../architecture/memory-v2.md#人物画像)，设计背景见[P4 任务书](../history/2026-11/Yuki-记忆分层P4人物画像任务书-2026-11-22.md)。版本表只追加。
回滚生成新版本，常规维护内容不变时可只更新尝试时间与签名。`<画像>` 指 `--person <person-id> --audience public|private`，
人物 ID 按根解析（并入的旧 ID 落到根人物的画像）。命令默认使用当前配置的数据库，也可加 `--database-url`；
输出都是 JSON。

```bash
yuki memory profile show <画像> [--content]          # 版本号、当前版本来源与原因、锁定、签名、条目小节与编号、可查话题
yuki memory profile history <画像>                   # 全部版本：来源、原因、时间、条目数、所在 Dream 运行
yuki memory profile diff <画像> --from N --to M [--content]   # 按条目：新增、删除、改写（共用 fact）、不变数
yuki memory profile rollback <画像> --to N           # 以 vN 的条目与话题生成新版本（source=owner）并锁定
yuki memory profile lock <画像>                      # Dream 挑选跳过；程序清理照常
yuki memory profile unlock <画像>
yuki memory profile generate --displayed --out plan.json        # 或 --person <id> [--audience …]
yuki memory profile apply plan.json
yuki memory profile members --space <space-id> [--pin <id1,id2,…> | --unpin]
yuki memory profile check                            # 有违规时退出码 1
yuki memory profile status
```

- `rollback`：先按[维护流程](../../src/yuki/memory/profile_admin.py)分别复核 vN 的条目与话题。任一编号沿后继解析后不再可引用的条目整条删除，
  输出的 `dropped` 列出位置与失效编号；后继可引用的换成后继（`replaced`）。新版本原因写
  `owner rollback to vN`，画像自动锁定，要交还 Dream 维护就 `unlock`。版本不存在时退出码 1，不写库。
- `generate` 生成计划文件，暂不改画像。对每份有候选的画像，在 CLI 进程内沿 `memory_dream` 模型路由调用结构化任务
  （装配方式同 `resident select`）。`--displayed` 取最近一次已收尾 Dream 运行的窗口（上一次已收尾运行的
  `started_at` 至该次 `started_at`；只有一次时取其前 24 小时）里的维护集合：各群名单（所有者固定的群用固定名单，
  窗口内没人发言的群沿用已存名单）与窗口内私聊过的人都生成公共画像，私聊过的人另生成私人画像，同一人公共在前。
  `--person` 省略 `--audience` 时两份都生成。可用事实为空的画像不调用，列在 `skipped`；输出违反 §8.4 的
  （未知别名、引用 `ref_N`、超长、空正文等）整份作废，列在 `rejected`，退出码 1。
- 计划文件每份画像记录 `base_version`（生成时的当前版本号）、`signature`（可用事实签名）、`reason`、
  `generated` 与 `entries`、`generated_topics` 与 `topics`（可查话题，至多 4 个、每个至多 8 字）；所有者直接改
  `entries` / `topics`（或删掉整份）后再 `apply`。计划含正文派生内容，只在部署环境内
  查看与编辑，不贴进仓库或 issue。
- `apply` 逐份校验：当前版本号变了拒绝 `version_changed`，可用事实签名变了拒绝 `signature_changed`，结构或
  编号校验不过拒绝（列出失效编号）；其余照常写入，一份被拒不影响其他份。写入是 `source=owner` 的新版本并记下签名；
  `entries` 与 `generated`（或 `topics` 与 `generated_topics`）不同的那份自动锁定，相同的不改锁定状态；与当前条目相同的不加版本。有拒绝时退出码 1，
  重新 `generate` 后再 `apply`。同一份计划再次应用时，上次写了新版本的那份拒绝 `version_changed`，与当前条目相同的那份仍是空操作。
- `members --pin` 写所有者名单（`source=owner`，最多 5 人，按根去重），Dream 收尾不再重算该群；`--unpin`
  改回 `dream`，名单不变，下一次 Dream 收尾重算。
- `check` 对全部有条目的画像做渲染时校验，输出每份画像的条目编号（`rendered`）与违规（失效条目的位置与编号、
  后继映射）。只读，不写库；版本快照里的历史条目不在检查范围。
- `status` 输出最近一次窗口、各群显示名单、维护集合、到期画像（维护集合内、未锁定、可用事实非空，且签名与上次
  处理时不同或当前版本还没有话题）、各群名单行与每份画像的版本号、当前版本来源、锁定、上次尝试时间与签名是否最新。
  作废次数不入库，看 `memory_profile_rejected` 日志。

## 提取收紧与当次任务指令清理

[实时提取与 Rebuild](../../src/yuki/memory/event_extractor.py) 共享 `memory-v2-extraction-v8` / schema 8。实时提取按批使用 `BATCH_EXTRACTION_INSTRUCTION`，重建逐事件使用 `EXTRACTION_INSTRUCTION`。两种指令均要求当次任务指令
不提取、同一批同义只出一条，提取输出不带 `category`，写入时 `category` 取 kind（fact / preference / episode），
经历的 `title` 照常给出。Rebuild 运行在规划时把合同版本记进 `extraction_fingerprint`。合同不影响主 Agent
提示词、恢复哈希与工具清单，存量事实的 `category` 不改。

Dream 每次运行的簇上限 `MEMORY_DREAM_MAX_CLUSTERS_PER_RUN` 默认 24，与调用预算
`MEMORY_DREAM_MAX_MODEL_CALLS_PER_RUN` 相同（每簇至少一次调用），P1 挑选步骤另计。积压看
`DreamHealth.unreviewed_facts`：active / 争议、且没有 checkpoint 或 checkpoint 签名已变的事实数。
需要更快消化时可临时调高这两个配置几天再改回。

存量清理用同一条提取规则分类，所有者审阅计划后才失效，可撤销；不按时间、重要度或使用次数选：

```bash
yuki memory hygiene task-scoped scan --output plan.json [--limit N]
yuki memory hygiene task-scoped show --plan plan.json [--content]   # --content 只在部署环境内使用
yuki memory hygiene task-scoped apply --plan plan.json
yuki memory hygiene task-scoped revert --plan plan.json
```

- `scan` 不改事实。候选是 active、`source_type=automatic`、非经历、Person / PersonGroup / Group、
  `authority` 不是 explicit 的事实，按 fact ID 升序每批 40 条交给 `memory_dream` 模型路由（CLI 进程内
  装配，与 `resident select` 相同；结构化输出只引用 `item_N` 别名）。明确事实、SELF 事实与经历不进候选。
  计划文件只有被判为当次任务指令的 fact ID、Dream `fact_signature` 与扫描时间，没有正文；日志只有 ID 与计数。
  每批在读会话里读完再调模型，不持有写事务。
- 所有者可直接删掉计划里不想失效的条目；`apply` 只认文件里的 ID。任一条已不 active 或签名变了，
  整批拒绝（退出码 1，列出变化的 fact ID），需要重新 `scan`；全部一致时逐条以
  `administrator_invalidated` 失效，每条一个短写事务，写时再核一次签名。预检后发生变化的条目列入 `skipped`，不回滚已处理项。执行后核对 `rejected`、`invalidated` 与 `skipped`，不能单凭退出码断定全部生效。
- `revert` 只恢复计划里仍以 `administrator_invalidated` 失效的事实；用户撤回等其他原因失效的不动。
  单条也可用管理入口的 `restore_fact`。
- 被清理的事实若在常驻核心集里，下一轮渲染自然不再出现。

当前合同的离线重放（不写库，调用生产提取模型）：
`python scripts/replay_extraction_tightening.py --source <sqlite-file> --events sets.json --self-name <角色名> --output replay.json`。
源库只读打开并备份到临时文件，结果只有事件 ID、claim 条数、kind 与正则口径计数。

当前合同见 [Memory](../architecture/memory-v2.md)与[来源审计](../architecture/memory-v2-quality.md)。
