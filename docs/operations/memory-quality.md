# Memory 来源审计与维护

以下命令必须指向明确的数据库。来源 audit 只读，不自动修复历史缺链，也不将同 key 独立事实当成冲突。

```bash
yuki memory audit --database-url <database-url>
yuki memory stats --database-url <database-url> --hours 24   # 含按周的自动写入新增与当次任务口径条数、自省每 100 条消息经历数
yuki memory hygiene scan --database-url <database-url>
yuki memory hygiene apply <fingerprint> --database-url <database-url>
yuki memory hygiene rebuild-fts <fingerprint> --database-url <database-url>
```

执行 apply 或全量 FTS 重建前，先查 scan，再核对原指纹和备份。不要通过清库、重置预算或重新调用模型掩盖已提交效果和历史缺链。

向量补排按当前部署启用的连接、模板和文本长度匹配索引指纹。回退配置会沿用原索引，即使数据库中另有更晚创建的索引。当前未启用、凭据缺失或尚未建立匹配索引时，维护命令跳过向量补排。切换索引后须重新 scan。

自省和 Dream 的请求登记发生在实际 HTTP 派发前。payload 构造失败不产生请求计数，HTTP 重试逐次登记，累计请求账本不因重启重置。
自省只从本批新事件和工具回执写经历，不加载旧事实或裁决 SELF 候选；
Dream 先从新经历沉淀事实和偏好，再沿既有正式记忆、证据和分区做整理。历史候选行和原检查点不自动清空、解隔离或重跑。
额度只约束真实新派发：自省已有 ReflectionCheckpoint、Dream 已有来源指纹匹配的 ready preview 时，
直接沿原 run 和原 mutation/operation 回执完成纯数据库收尾，满额不要求重新调用模型。
未保存的输出不能由 usage 重建，来源失效或提交未决仍按真实事实处理。
新自省检查点不含旧版必填的 payload/fact_map/candidate_map；镜像回退前核对未完成的原已付输出及可用 reader，
不恢复旧数据库覆盖新事实，也不重新购买输出。显式隐私擦除会按实际来源清退敏感 checkpoint JSON，
保原 run、请求账本、已提交结果和预算；迟到返回不能将已擦正文写回。
未选择事实不自动写处理 checkpoint。

Dream 模型以本簇的局部事实别名、正文、scope/visibility/kind、事实元数据与证据摘录作判断。
模型请求移除 `subject_user_id`、`group_id`、`visibility_user_id`、`visibility_group_id` 四个外部定位字段；
原 DreamInput、来源指纹与持久 preview 的历史 codec 保留，不因这次模型输入调整重算旧 preview 指纹或重写原来源证明。

维护只按事实的 valid_until 处理到期；不按来源、置信度、年龄或 scope 容量隐式遗忘。旧的归因、强化、Activation 和按相似度自动注入已退出。主 Agent 仍按[常驻记忆与经历目录](../architecture/memory-v2.md#常驻记忆段)装配资料。统计或健康检查不证明模型实际使用或自然聊天质量。

永久证据抽样删除服务及其新任务、配置和装配已退役；旧 compaction 表与历史回执继续可读。
模型输入按预算抽取摘录不删除永久来源。显式隐私删除、失效事实的状态更新与未引用临时回执清理各沿原权限和引用规则处理。

查来源、facts 与后台任务时使用原内部 Person、Space、Conversation、event/run ID；
App/TG 无 QQ 投影不构成缺失主体。新查询每次执行当前 SQL 授权和事实筛选，
纯 query embedding cache 只复用向量。查询请求、向量缓存命中、失败和实际 usage 分别看待，
缺 Token 字段不算零，也不能当成 Main 模型缓存命中率。

Embedding 的可恢复失败按原任务重新领取，
沿配置的重试等待间隔保留累计尝试，不按次数转 FAILED，也不因提交准备完成就第一次封口。

## 常驻记忆核心集

**模型调用与写入。** `resident select`、`episodes generate`、`episodes backfill-titles` 和 `profile generate` 均可能调用部署配置的真实模型。[CLI](../../src/yuki/cli.py) 使用共享数据库记录模型调用。生成计划与 `--dry-run` 不提交对应的记忆修改，仍可能产生费用。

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
  与 Dream 簇处理相同，输出未通过结构校验（如条目缺少来源编号）时带校验错误重试一次，两次请求都计入调用次数，
  每次运行共享 `MEMORY_RESIDENT_MAX_SELECTIONS_PER_RUN` 个名额（默认 24）。先按已看水位与群 ID 处理群核心集，再让需要[经历比较](../architecture/memory-v2.md#经历目录)的受众占用名额，剩余名额按上次尝试时间等顺序用于[人物画像](../architecture/memory-v2.md#人物画像)。
  没轮到的留到下次。调用次数单独计数写进 `memory_resident_selection_finished` 日志（同时记名单窗口、
  更新名单的群数、程序清理版本数、到期与作废画像数及按 code 的作废计数、推迟的画像），不占 Dream 簇的
  `model_calls` 预算。每个群的换入、换出 fact ID 写进 `memory_resident_selected` 日志；画像写入、作废、
  放弃与清理分别记 `memory_profile_maintained`、`memory_profile_rejected`、`memory_profile_abandoned`、
  `memory_profile_cleaned`。
- `select` 在 CLI 进程内按 bot 启动时的同一方式装配模型运行时（环境变量、模型档案与已生效的配置覆盖），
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
yuki memory episodes set <会话> --facts 1203,4012   # 改写长期印象并锁定（source=owner），显示前 10 条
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
- `backfill-titles`：Dream recompose 有非空 focus 的经历按原输出位置直接取标题。其余按 fact ID 升序、按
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
  `--person` 省略 `--audience` 时两份都生成。可用事实为空的画像不调用，列在 `skipped`；无可用结果的错误输出列在 `rejected`，退出码 1。部分结果只补充有依据的内容。
- 计划文件每份画像记录 `base_version`（生成时的当前版本号）、`signature`（可用事实签名）、`reason`、
  `generated` 与 `entries`、`generated_topics` 与 `topics`（可查话题）与 `complete`（是否完整）；所有者直接改
  `entries` / `topics`（或删掉整份）后再 `apply`。计划含正文派生内容，只在部署环境内
  查看与编辑，不贴进仓库或 issue。
- `apply` 逐份校验：当前版本号变了拒绝 `version_changed`，可用事实签名变了拒绝 `signature_changed`，结构或
  编号校验不过拒绝（列出失效编号）；其余照常写入，一份被拒不影响其他份。写入是 `source=owner` 的新版本，完整提案才记下已处理签名；
  `entries` 与 `generated`（或 `topics` 与 `generated_topics`）不同的那份自动锁定，相同的不改锁定状态；与当前条目相同的不加版本。有拒绝时退出码 1，
  重新 `generate` 后再 `apply`。同一份计划再次应用时，上次写了新版本的那份拒绝 `version_changed`，与当前条目相同的那份仍是空操作。
- `members --pin` 写所有者名单（`source=owner`，最多 5 人，按根去重），Dream 收尾不再重算该群；`--unpin`
  改回 `dream`，名单不变，下一次 Dream 收尾重算。
- `check` 对全部有条目的画像做渲染时校验，输出每份画像的条目编号（`rendered`）与违规（失效条目的位置与编号、
  后继映射）。只读，不写库；版本快照里的历史条目不在检查范围。
- `status` 输出最近一次窗口、各群显示名单、维护集合、到期画像（维护集合内、未锁定、可用事实非空，且签名与上次
  处理时不同或当前版本还没有话题）、各群名单行与每份画像的版本号、当前版本来源、锁定、上次尝试时间与签名是否最新。
  作废次数不入库，看 `memory_profile_rejected` 日志。

## 每晚的沉淀与整理

合同见[每晚的 Dream](../architecture/memory-v2.md#每晚的-dream)。一晚的请求上限是
`MEMORY_DREAM_MAX_MODEL_CALLS_PER_RUN`（默认 48），沉淀和整理共用簇名额
`MEMORY_DREAM_MAX_CLUSTERS_PER_RUN`（默认 48），常驻核心集、画像与经历比较另计。

超级管理员可让 Yuki 用 `yuki` 工具改上限，或直接执行 `/ai admin config set memory.dream_max_model_calls_per_run 80`。下一次真实请求就按新上限和原计数检查。若原任务已经收尾，用 `/ai admin memory dream show <编号>` 查各组，按需用 `/ai admin memory dream retry <编号>` 补跑失败和因预算延后的组。需要继续已取消的任务用 `resume`。增加今后增量规划的组数用 `memory.dream_max_clusters_per_run`。

- `stale_clusters` 记录当时来源已经变化的组。原组不再补跑，仍有整理价值的当前版本由后续增量规划选择。无需手动建全量计划。
- `DreamHealth.planned_clusters` 是手动计划中待启动的组，`pending_clusters` 才是运行中待处理的组。
- `DreamHealth.undistilled_episodes`：还没沉淀过的经历数。连续几晚只增不减，说明新经历超过了当晚上限，或同一会话一直失败。
- `DreamHealth.unreviewed_facts`：active / 争议、且没有 checkpoint 或 checkpoint 签名已变的事实数。
  需要更快消化时可临时调高上面两个配置几天再改回，请求也相应变多。
- 日志 `memory_dream_distill_dropped` 只有运行、簇、序号与原因：`subject_did_not_say_it` 是引用里没有本人的话，
  `memory_locked` 是想改锁定的条目，`unknown_evidence`、`unknown_memory` 是引用了不存在的别名。
- 沉淀结果是普通的 Dream 操作，沿原有的运行与操作回滚命令撤销。

升级到 `0182` 后的第一晚没有积压：只处理升级后写下的经历。

## 按计划清理事实

由计划文件指定要失效的事实，所有者审阅后执行，可撤销，不调用模型：

```bash
yuki memory hygiene task-scoped show --plan plan.json [--content]   # --content 只在部署环境内使用
yuki memory hygiene task-scoped apply --plan plan.json
yuki memory hygiene task-scoped revert --plan plan.json
```

- 计划文件只有 fact ID、Dream `fact_signature` 与生成时间，没有正文；日志只有 ID 与计数。
- `apply` 只认文件里的 ID。任一条已不 active 或签名变了，
  整批拒绝（退出码 1，列出变化的 fact ID），需要重新生成计划；全部一致时逐条以
  `administrator_invalidated` 失效，每条一个短写事务，写时再核一次签名。预检后发生变化的条目列入 `skipped`，不回滚已处理项。执行后核对 `rejected`、`invalidated` 与 `skipped`，不能单凭退出码断定全部生效。
- `revert` 只恢复计划里仍以 `administrator_invalidated` 失效的事实；用户撤回等其他原因失效的不动。
  单条也可用管理入口的 `restore_fact`。
- 被清理的事实若在常驻核心集里，下一轮渲染自然不再出现。
