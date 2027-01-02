# 看门狗运维说明

看门狗周期性只读检查运行事实，发现新问题时由 Yuki 经超管的主动消息入口私聊说明；任务因运行时异常停住时，也私聊告诉发起它的人。设计与决定见[任务书](../history/2026-11/Yuki-看门狗与主动私聊任务书-2026-11-20.md)。

## 谁会收到

- 全部问题：有超管资格、启用且未被合并的 Person。
- 自己的任务停住：用消息发起这个任务的人（见下文）。超管自己发起的任务只在上一种通知里说，不重复。
- 只走本人在 Desktop「主动消息发送入口」里设置的路由（`person_active_routes`），包括它设置的那个 Presence。没设置、已暂停或该 Presence 不可用时不发送，回合保持 pending，健康里显示 `route_none`／`route_paused`／`route_presence_unavailable`。恢复后，下一次检查会送达。
- 遗忘（删除）某人时，他的通知回合和问题行一并删除。
- 失去超管资格后不再收到；新超管会在下一次检查时被告知当前仍开放的问题（每个一次）。

## 汇报时模型不可用

如果看门狗重试时模型仍报错，且这批问题没有成功、部分送达或结果未明的报告，系统通过原超管私聊入口发一条简短运维通知。内容只含模型错误类别和本批问题数。对方发来新消息、收件资格变化或入口暂停时让出，不切换其他入口。普通对话和给任务发起人的提醒都不插入这条运维通知。

运维通知走 Social，回执单列在原主动轮的 `result_json.model_alert`。它只说明模型请求失败，不代表这批问题已汇报。恢复进程时按同一个发送标识查证。连续故障期间，已经发出或投递结果未明的运维通知不会因另一个批次到来而重复发送。

如果模型错误耗尽了该批次的尝试，后续检查会查找失败之后当前聊天链首下的 Main 成功记录，包括该链备用的成功。看到成功后，即使没有新问题，也会按原通知间隔重查超管和个人两类未送达的报告。已经解除或告知的问题排除，部分送达或结果不明的报告不重发。旧任务用其他链首取得的成功、只保存了新配置或单独试连都不证明当前聊天已恢复。没有成功记录时仍可随下一批新问题一起报告，不另发付费探测。

## 怎样认出是哪件事

Yuki 在每件事的首句说明任务和状态。子任务名太笼统时，带上所属任务。超管需要排查的内部 ID 放在末尾。普通发起人仍只收到自己的任务说明，不带内部编号。

- 有名称时，例如「整理项目文档」已于 04:08 手动暂停，不会自动继续。
- 子任务重名时，例如「核对安装包」里的「复审」已因存储空间不足暂停。
- 没有名称时，按可见目标简述。只知道时间和动作时，例如「03:52 开始的任务中断了，最近一次操作是查聊天记录」。最近动作不一定是失败原因。
- 记录已不可用或没有可展示的资料时，说明无法取得任务名，保留可核对的状态、时间和排查编号。

发送前按接收者的当前 Person 读取个人任务卡，父项与子项分别核对。超管会收到全局问题的状态，其他人的私人任务内容不会因此进入通知。委派只取登记目标，不读取完整委派说明、命令或原生请求。定时安排用失败那次执行的版本名，尚无执行时用定义名。标题不会写进 `watchdog_issues`，也不额外调用模型生成。

## 夜间记忆整理

最近一次收尾的 Dream 有执行失败时，按最后失败的组、执行尝试和错误类别识别这次组件异常。同一接收者沿原主动回合和发送回执结算，重复检查不会再开一份通知。补跑后再次失败会产生新的尝试，即使错误类别相同也能区分。普通私聊的发送回执没有对应的事故编号，不能由发送时间或正文相似度推断已通知。

快照变化、预算延后和手动预览不触发此告警。实际积压与当前有效版本见[夜间整理](memory-quality.md#每晚的沉淀与整理)。

## 节奏（热配置，全局）

| 键 | 环境变量 | 默认 | 说明 |
|---|---|---|---|
| `watchdog.check_interval_seconds` | `WATCHDOG_CHECK_INTERVAL_SECONDS` | 300 | 检查间隔，也是批次窗口；`0` 关闭看门狗（之后每 60 秒重读一次该值） |
| `watchdog.no_progress_seconds` | `WATCHDOG_NO_PROGRESS_SECONDS` | 900 | 卡住多久才说；清除后在此间隔内重现算同一次，不再说 |
| `watchdog.notify_min_interval_seconds` | `WATCHDOG_NOTIFY_MIN_INTERVAL_SECONDS` | 1800 | 同一人两次激活（含重试，两种通知合计）的最小间隔；期间的新问题合并到下一次。最坏每人每天 48 次激活 |
| `watchdog.protocol_storage_warn_ratio` | `WATCHDOG_PROTOCOL_STORAGE_WARN_RATIO` | 0.8 | 协议存储达到总容量此比例时提醒一次；达到上限再提醒一次 |

以上只是汇报节奏，不改变任何执行、准入或容量。

## 运行时异常停住的 Work

根 Work 因不可重试的运行时异常进入 failed（例如原生搜索请求回复传到一半断开得到的 `LLMNativeToolError`、进程被强杀时在途请求留下的 `work_response_not_persisted`）时，那一轮没有任何交付，看门狗开 `work_failed:{work_id}:{revision}` 告诉超管停在哪一步（`stage`、`code`）、能否沿原执行链恢复（`resume_blocker` 为空表示可以）。模型自己用 `manage_task(fail)` 结束的、子任务和委派记录都不报；管理端 fail 的通常不报，但若原因文本恰好等于该 Work 之前的失败码（例如 resume 后、尚未有新响应时被结束），会被误报为运行时失败。处理方式：本人的任务可以让 Yuki 继续；也可以放弃恢复（#666/#673）。上线后第一次检查会把当时所有这样的 failed Work 合并成每人一次通知；之后只报新出现的失败，同一 Work 恢复后再失败会再说一次。

### 告诉发起人

同一次失败，超管照常收到上面的通知；如果这个任务是普通用户用消息（私聊或群聊）发起的，另开一行 `own_work_failed:{work_id}:{revision}`，单独告诉本人一次：

- 只说哪件事停了、什么时候停的、能不能接着做，以及在哪个聊天里说“继续”。群里发起的任务只能在原来的群里接着做。没有内部 ID、错误代码、其他问题、别人的任务或管理建议。
- 内容在回合开始时从原任务读取。已经继续或放弃的不再说；同一批停住的几件合成一条。`watchdog_issues` 不保存任务内容。
- 模型自己结束的、SELF、插件、定时任务和自主群聊的都不发给个人；定时任务不能靠说“继续”接上。
- 对方没有主动消息入口、已暂停或不可用时，与超管一样保持 pending、不调模型，也不改发到群里。通常和 Yuki 私聊过的人已经有这个入口。
- 升级前已经报告过的失败不补发。
- 每次通知是对方私聊里的一次 Main 激活，通常 2 次模型请求（开口一次、收尾一次），发送失败最多重试一次；没有失败时不增加请求。

只读核对哪些 failed Work 会被报告：

```sql
SELECT w.id, w.revision, r.stage, w.reason, datetime(w.updated, 'unixepoch')
  FROM runtime_work w JOIN runtime_work_recovery r ON r.work_id = w.id
 WHERE w.state = 'failed' AND w.parent_work_id IS NULL AND r.exit_reason = 'failed'
   AND w.reason = json_extract(r.failure_json, '$.code');
```

## 看状态

- `yuki admin health` 或 `GET /admin/v1/health` 的 `watchdog` 行：`running`、`last_check_at`、`error_category`、`check_errors`（哪项检查读取失败）、`open_issues`、`open_turns`（pending／running／可重试 failed 的数量与原因）、`last_turn`。
- `/healthz` 的 `watchdog` 只给内存字段（不含 ID）。
- 只读 SQL：

```sql
SELECT person_id, issue_key, datetime(opened, 'unixepoch'), turn_id FROM watchdog_issues;
SELECT id, person_id, state, reason, attempts, datetime(started, 'unixepoch')
  FROM proactive_turns ORDER BY created DESC LIMIT 20;
```

## 回合状态

每次 `send` 依原计划和各段回执单独结算，明细在 `proactive_turns.result_json` 的 `deliveries`。独立发送有一条完整送达即算告知，另一条的部分送达或失败仍保留。通知回合运行资料末尾的 `reply_hint` 和本轮指令都要求用 `send` 告诉对方；模型只写最终正文时对方收不到，记 `no_delivery`。

| state | 含义 |
|---|---|
| pending | 等待送达：路由缺失／暂停、会话正忙或未到最小间隔（`reason` 说明） |
| running | 正在运行；进程中止后启动时按 Social 回执结算 |
| finished | 已结束；`reason=cleared_before_start` 表示问题在开口前已恢复，没有发消息；`recipient_not_superuser`、`recipient_disabled` 表示收件人已不符合条件，没有发消息 |
| failed | 模型或网关失败，或回合结束却没有投递且无未知结果（`no_delivery`）。`attempts=1` 时在一个检查周期后且满足最小间隔时重试一次。再次失败后等新问题合批，因模型失败受阻的报告也可在当前聊天链路恢复后重新安排 |
| unknown | 正常或中断后结算时，仅有部分送达（`partial_delivery`）或结果不明（`delivery_unknown`），不重发 |

## 它不会做的事

- 不执行任何管理动作；通知回合里除 `send` 外的非只读调用都返回 `report_only_source`，Work 控制工具返回 `work_control_unavailable`，`send` 只能发到当前私聊（带 `target` 返回 `permission_denied`）。告诉发起人的回合连读取也不执行。处理由主人在普通对话里同意后进行。
- 不用原始聊天、插件或 SELF 的执行指令给超管通知补标题。
- 不检测 Bot 自身宕机（Bot 无法报告自己的死亡）。
- 不替任何人自动继续停住的任务。
- 不发每日摘要。没有新问题，也没有恢复后待处理的报告时不说话。
