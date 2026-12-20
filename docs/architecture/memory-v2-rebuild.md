# Memory V2 受控历史重建

Yuki 可以从永久事件账本 `chat_events` 重新提取历史事实。重建是管理员主动发起的
离线工作流，不是启动任务：Alembic、应用启动、Bot 重启和 Worker 启动都不会创建或恢复 run。
`MEMORY_REBUILD_ENABLED=true` 只开放入口，仍需当前真实消息发送者属于 `SUPERUSERS` 并显式
执行 start 或 resume。

## 数据与状态

- `memory_rebuild_runs` 固定 selection、事件 ID 快照、提取契约指纹、扫描/提交 checkpoint 和
  run 状态，并累计持久化 extraction 请求数、供应商返回的 token 数和延迟。
- `memory_rebuild_items` 保存每个真实事件的 source hash、提取状态、尝试次数和错误类别。
- `memory_rebuild_proposals` 只保存已通过后端主体与 Claim 校验的 canonical claim，不保存模型
  原始输出或完整上下文。
- `memory_jobs.status=done` 仍是一个事件已完成记忆处理的唯一 receipt；`processing_source` 标明
  live 或 rebuild。没有第二套事实表或 receipt 表。
- 回执收尾只处理 staged/no_claims 的 item；已 committed/skipped 的 item 不重扫、不重写，
  同一 run 的已提交 receipt 不会被再次解释为实时任务冲突。重复收尾保留原状态、item/job ID 和回执。

状态流为：

```text
planned → extracting ⇄ extraction_paused → review
review → committing ⇄ commit_paused → completed
非 completed 状态可 cancel；不可恢复错误进入 failed，必须显式 retry
```

进程启动只把遗留的 `extracting` / `committing` 改成相应 paused，并记录 `process_restart`。
Worker 只轮询已由管理员置为执行态的 run。

## 安全处理链

plan 只规范化 selection、固定 `snapshot_max_event_id` 并用 SQL 统计，不调用任何模型，也不创建
item、proposal、事实、证据或向量。扫描使用 `(occurred_at, event_id)` keyset，不使用大表
OFFSET，也不会读入全部账本。

实时与重建共享提取器、主体解析和 Claim 校验，执行路径分开。

- [实时 Worker](../../src/yuki/memory/worker.py) 按批提取，校验后交给 `MemoryMutationService.mutate_validated_claim`。
- [历史重建](../../src/yuki/memory/rebuild/service.py) 按事件调用 `ModelTask.MEMORY_EXTRACTION`，只暂存 proposal。批准后由 `MemoryClaimProcessor` 解析，再在提交事务里应用到 `MemoryFactService`。

当前事件是唯一证据。[校验器](../../src/yuki/memory/validation.py) 检查非空 `evidence_quote` 逐字来自当前事件原文或同一事件的角色名渲染，并核对目标、字段和时间范围。引文匹配不证明结论在语义上成立，审阅时须对照原意。同会话较早事件只提供消歧，不得独立产生事实。

实时与重建提取共用 Person、PersonGroup、Group 三种声明，不提供 SELF subject/scope，
不生产 SELF 待裁决候选。旧候选历史、旧提取结果和原执行回执保留；不会改写成普通提取直接创建的 SELF 事实。

`third_party_mode=trusted_metadata` 优先接受原持久 canonical 作者和提及；明确保存的空提及不会回退到平台段。
旧 `yuki_context` 平台账号及 OneBot 数字 at 段只按原平台和事件 `observed_at` 对应的历史 Binding 时段归属，
不查今日同号账号的持有人。回复使用同一原 Conversation 的内部 reply 事件作者；不从正文猜测引用关系。`disabled` 在 [`_adapt_event`](../../src/yuki/memory/rebuild/service.py) 中清空提及列表与回复发送者字段。另一路 [`named_member` 解析](../../src/yuki/memory/subjects.py)可在群内核对唯一姓名匹配。模式本身不能证明每个第三方目标都有原生提及，审阅时核对实际 canonical 目标和来源。

## 审阅与提交

提取结束进入 review。proposal 默认 pending，可按 ID、scope、operation、kind、authority、
group、subject 和 confidence 范围批准或拒绝。批准的是 claim，不是预先计算的数据库 action。
已批准子集可以先 commit；未决 proposal 保留，子集提交收尾后回到 review，不要求本轮全部闭合。

commit 按 `source occurred_at → event_id → claim_index` 串行执行，并重新：

1. 加载真实 source event 并验证 SHA-256 指纹；
2. 验证事件资格、Bot 身份和 live/rebuild receipt；
3. 运行 SubjectResolver、Claim Validator 与 Temporal Resolver；
4. 按当前有效主体、来源与批准记录构造事实；
5. 通过共享 MemoryFactService 原子写事实、证据、状态事件和 proposal 提交回执。

上述正文解码、校验、指纹与来源补全在 reader 完成；提交时同一 writer 核原 proposal/item 内容、实际 selection、来源字段、当前 owner 和 live job 的缺席条件。最终 run 状态也在 writer 根据当前待处理项选择，不沿用较早的计数。

CREATE 创建独立事实，不按同 key 搜索旧值、调用 consolidation 或强制合并历史；
纠正和失效沿真实 fact ID。过期 claim 默认 skipped；`stage_invalidated` 可以保存
带 expired 原因的历史事实。来源和回执复核防止越权或重复提交，不增加 active 容量淘汰。

FTS 由现有触发器同步；active 新事实只排队现有 Embedding job。Embedding 故障不会回滚事实，
run completed 也不表示异步向量已经生成完毕。

每批 proposal 提交后，仅收尾该批涉及的 item，并额外处理一页可以收尾的 item，页大小不超过
`MEMORY_REBUILD_COMMIT_BATCH_SIZE`。额外扫尾覆盖全部拒绝和 no_claims 的事件，不新增持久 cursor。
只读准备批量加载 proposal 状态计数、事件与 canonical owner、已有实时回执；短写事务重新核验，
再按真实回执结果更新 item。pending、processing、done 的实时任务不得被覆盖；只有 selection
明确包含 failed live jobs 时才允许接管 failed。
来源正文和指纹也在只读阶段按候选页核验；`trusted_metadata` 继续复用既有主体补全，
可能增加只读查询，不在 writer 内补全或解析正文。没有候选或重复收尾时不申请 writer。
旧平台选择器核原始账号时段及原 owner，内部 reply 核原事件身份；现代 canonical 提及直接保留原件。
人物改名、同人合并或账号后来的换绑不单独使已批准结果失效；原来源、时段归属或 reply 证明真实变化时，
该 item 下一轮重新准备。
单项主体失效只将该 item 标记为来源变化，不阻塞其他 item，也不清空引用或改写来源哈希。

已批准子集提交后，失败 proposal 进入 commit_paused，未决 proposal 回到 review；
可重新准备的异常保留原 item/proposal 为 pending，按配置等待间隔继续，不按尝试次数封口。
提交准备后的异常先核对原 proposal 的持久回执，已确认提交不重复写事实；历史失败记录保留。
仍有待提取、失败或提取中的 item 时进入 extraction_paused。只有剩余提取、审核、提交和
item 回执都已收尾，run 才能进入 completed。
单轮返回值仍是处理的 proposal 数；只有回执扫尾的轮次可以返回 0 并继续保持 committing，
后续轮询继续处理剩余页。中途暂停或重启按已有 run、item 与 receipt 恢复，不重新执行已提交事实。

## 管理命令

```text
/ai admin memory rebuild list
/ai admin memory rebuild plan <selection-json>
/ai admin memory rebuild start <run_id>
/ai admin memory rebuild status <run_id>
/ai admin memory rebuild pause <run_id>
/ai admin memory rebuild resume <run_id>
/ai admin memory rebuild cancel <run_id>
/ai admin memory rebuild review <run_id> [page]
/ai admin memory rebuild approve <run_id> <all|proposal-ids|filter-json>
/ai admin memory rebuild reject <run_id> <all|proposal-ids|filter-json>
/ai admin memory rebuild commit <run_id>
/ai admin memory rebuild retry <run_id>
/ai admin memory rebuild purge <run_id>
```

示例：只规划某个人物的历史入站消息，不会调用模型：

```text
/ai admin memory rebuild plan {"person_ids":["72f050da-6580-42ec-a067-bf8b742418eb"],"third_party_mode":"disabled"}
```

身份筛选只接受内部 `person_ids`、`presence_ids`、`space_ids`、`conversation_ids`。
人物筛选覆盖当前合并家族，Presence、Space 和 Conversation 沿原事件资料匹配。
`event_ids` 可指定精确的内部事件集合：省略时不附加此项筛选，空数组明确匹配空集。
旧请求的账号筛选在一次离线升级时按原快照固化为事件集合，原选择正文和 hash 留作只读证据；
运行时不再接收裸平台账号过滤或解析旧选择格式。

只有 completed/cancelled/failed run 可 purge。purge 只删除 staging；已提交事实、证据和事件
receipt 保留。cancel 只停止后续处理，不回滚已提交事实。

重建通过 `/ai admin memory rebuild` 调用原领域服务，按真实授权操作并保留 review。

## 配置

[配置默认值](../../src/yuki/config.py)使用 `MEMORY_REBUILD_*`。默认关闭，提取并发默认 2，提交始终串行。
selection 可用 `maximum_events` 指定本次范围的数量边界；留空时沿冻结的历史快照分批处理。

## 隐私、运维与排障

日志、health 和普通 status 不记录事件正文、claim 正文、selection JSON、QQ、群号、模型完整
输入输出或密钥。review 是超级管理员主动请求的有界审阅页。`/ai forgetme` 会由事件外键级联
清理 staging，删除以该整个人物归并集合为 canonical subject/visibility 的 proposal，取消仅针对该人物的非终态 run，
并按真实平台与原持有时段处理其余 selection；已提交人物事实继续按现有 forgetme 规则删除。
第三方事实目标独立于原作者，跨平台同号不扩大范围。
整族账号时段、JSON selection 重写与 hash 在同一 WAL 读快照准备；关闭 reader 后使用主库统一 writer。
共享隐私 writer 必须传入 prepared，提交时核实际相关集合及原 selection/original-selection JSON，包含新匹配行；
不比较全库 catalogue token，不在 writer 重解析 JSON。来源真实变化时保留原 staging，稍后按原 run/proposal 再准备；
不重买模型结果、不改原 run/proposal/operation ID，
不通过 LIKE 匹配平台 ID，也不将多个别名拆为独立提交。


`status` 的 token 数仅累计供应商实际返回的 usage；供应商不返回时保持 0，不做字符数伪估算。
原 extraction 指纹保留为历史说明；换模型、Prompt 或 Schema 不封死原 run 的恢复，
提交仍核验已存 proposal 的原 canonical 目标、source hash、真实来源、批准状态与实际回执；当前同人权限单独按归并集合核验。
延迟以累计毫秒记录，Embedding 任务数按本 run 提交后实际关联的新任务统计。

常见状态：

- `process_restart`：这是预期的安全暂停，检查状态后显式 resume。
- `source_event_changed`：事件在审阅后被修改或兼容主体元数据变化，proposal 会跳过。
- `live_job_active` / `already_processed`：实时 Worker 正在处理或已经完成，Rebuild 不抢占。
- `historical_claim_expired`：selection 使用默认 skip，过期历史不会成为 active。

升级按生产手册停止写入并保存一致性数据库与配置备份，schema 以当前包的 Alembic head 为准。
代码回退核对相应迁移的降级能力与镜像要求，不能覆盖上线后新增的消息、事实和回执。
