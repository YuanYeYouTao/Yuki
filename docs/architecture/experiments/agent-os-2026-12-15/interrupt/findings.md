# F13 结论：委派卡片与父项等待（离线实测）

基线为工作树检出的 `3fa9ef63`。两轮探针由独立导出的同一基线再跑一次，共 17 项通过。
夹具：TLS 设备 WebSocket、`NativeComputer` 协议替身、真实 SQLite、真实 `wait`/`message_task`
工具和 `deliver_due`。父项结束激活时按现有测试的做法直接置 `waiting_external`；场景 8 走真实
`settle`。8 个场景最近连续 4 次全部通过，`ruff` 通过。

复现：先把 `probe_interrupt.py` 原样复制为 `tests/integration/test_research_interrupt.py`，再执行
`python -B -m pytest tests/integration/test_research_interrupt.py -q --basetemp=test-results/os-interrupt/tmp -p no:cacheprovider`。
产物写在 `test-results/os-interrupt/<场景>.json`，只含 A/B/P 标签和状态，不含 ID 或正文。

## 代码事实

- `_tell_parent`（`delegation.py:485-534`）在同时满足下面三条时，会把父项的 active wait 改为
  `cancelled`（`:521-525`），把父项置为 `queued`，`reason=delegation_requires_action`，并删除 `accepted_control`：
  1. 卡片按 source_key 是首次写入；
  2. `wake=True`；
  3. 父项处于 `waiting_external` 或 `waiting_user`。
  撤销前不检查该 wait 是否引用这个子项，也不看 any/all、部分满足或截止。每个 Work 最多一条 active
  wait（`uq_runtime_work_wait_active`），所以“其他等待”实际是这一条 wait 的全部条件。
- 会走到 `_tell_parent` 的情况：子项权限或提问（`settle` `:266-282`，去重键含 request_key）、
  执行者丢失或结果未知（`:306-315`，键为 `lost:{operation}`）、未受理会话的等待（`unowned`
  `:399-436`）、设备离线（`:438-457`，键按连接计）。
- 正常结果不走这条路径：`_publish_result`（`:317-379`）调用 `deliver_notices`/`wake_unwaited`
  （`work_repository.py:117-158`），存在 active wait 时不唤醒；`owned_run` 由 `deliver_due` 轮询判定
  （`work_wait.py:883-935`）。
- 读码，未实测：非委派的外部 run 走 `signal_external_action`（`work_wait.py:450-477`），只在 wait
  引用该 run 时以 `delivered`、`reason=requires_action` 交付，不撤销。委派路径与它不对称。
  `wake_for_request`（`:429-448`）对 `waiting_user` 的根项同样会撤销。

## 实测分组

| 场景 | 结果 | 判定 |
| --- | --- | --- |
| any[A,B]，A 完成 | wait `delivered`，条件为 [A succeeded, B 未满足]；B 仍是 `waiting_external`；再轮询一次交付 0 | 符合 |
| all[A,B]，A 完成 | wait 仍 `active`，A 部分满足被保留；B 的进展不交付；B 完成后 `delivered` | 符合 |
| all + 截止，A 完成后到期 | `expired`，signal 的 reason 为 `deadline`，B 不计满足；再轮询 0 | 符合 |
| A、B 普通进展 | 父项无输入，wait 不变 | 符合 |
| 终态回执重放（同 event_id 或新 event） | 只有一份 worker-result，新 wait 仍 `active` | 符合 |
| all[A 已满足]，B 提权限 | wait 被 `cancelled`（A 的匹配只留在撤销行），B 卡片作为独立业务输入，不改任何条件；同一请求重放不再写卡；未答复前重登返回 `run_waiting_for_you`；答复后重登，A 经 `native_terminal` 立即记为满足，B 完成后 `delivered`；答复后再重放请求，新 wait 不受影响 | 中断与结果分列；整条 wait 被撤销 |
| 只等 A，截止 600 秒；B 执行者丢失 | wait 被 `cancelled`，过截止轮询交付 0；`describe` 能看到撤销行里的原截止，但只到重登为止 | 绑定被撤销；后果见第二轮 |
| 重登 any[A, seconds=600]；同一 operation 再次丢失 | 不写卡，新 wait 仍 `active`（每个 operation 只告知一次） | 符合现有 F14 设计 |
| 同上，B 发出一个新的权限请求 | 新 wait 被 `cancelled`，其中的 time_due 不会再触发 | 绑定被撤销；后果见第二轮 |
| all[A,B] 时设备离线 | A、B 各一张卡，wait 只撤销一次；两个子项都保持 `waiting_external`，未被结算；重连不再唤醒；重登后两者完成即 `delivered` | 不结算正确；整条 wait 被撤销 |
| 父项运行中先收到 B 丢失卡，随后只等 A 并 settle | 卡片没有被搁置，父项转为 `queued/work_input_arrived`；新 wait 保持 `active`，延续到下一次激活 | 不睡死；见边界 |

没有出现误交付：卡片的 child_id 都对应正确的子项，一个子项的请求、丢失或离线从未被记成另一个子项的
满足或终态。无意义进展不会唤醒父项。

## 第一轮判定（已由第二轮修正）

- 任务书第 72 行描述的“其中一个回报后 `_tell_parent` 取消其他等待”，如果“回报”指正常结果，则
  **不复现**。结果按 any/all 和截止正确判定。
- 第一轮只证明了持久绑定被撤销。由此推出“原截止或复查被错过、属于缺陷”，以及“删掉 `update(waits)`
  即可”，都不成立。原因：
  1. 被唤醒的 Main 仍能读到原截止；
  2. W5 要求等待指向正在等父项授权的同一 run 时必须解开；
  3. 第二轮实测显示，删掉这条撤销后，主动复查并不会因此延续。
  这两条第一轮结论撤回，以下面第二轮为准。

## 第二轮：真实 Main 激活（`probe_action.py`、`action-plan.md`）

夹具：真实群聊入口和 Main，`WorkScheduler` 激活父项，脚本模型，同一协议替身设备上的委派 A、B，
没有任何手写父项状态。仓库里的 `_drain` 用的是空 `WorkDeployment`（没有 external agents），会让
`message_task` 返回 `external_agent_unavailable`，所以探针改为传入 chat 的真实 deployment，与容器
装配一致。复现：把 `probe_action.py` 复制为 `tests/integration/test_research_action.py`，执行
`python -B -m pytest tests/integration/test_research_action.py -q --basetemp=test-results/os-interrupt-action/tmp -p no:cacheprovider`。
9 个场景连续 2 次全部通过（加入 `rewait_at` 前的 8 个场景另跑过 2 次），`ruff` 通过。产物：`test-results/os-interrupt-action/*.json`。

| 场景（之后 Main 都先 `get_tasks(自己)`、再允许 B） | 原时间 | 之后 |
| --- | --- | --- |
| any[A, 600 秒] / 只有 600 秒 / any[B, 600 秒]（W5），最后一步是无工具 final | 交付 0，再轮询 0 | 状态为 `waiting_external/work_owned_execution_pending`，accepted `complete`；A、B 完成后 `completed`，模型请求不再增加 |
| 同上三种，最后一步原样 `wait` 重登 | 交付 0 | 新计时为“醒来时刻 + 600”（比原时间晚 0.3 秒，即中断间隔），交付 1 次、Main 再醒一次 |
| 只有计时，用 `at`=原到期时间重登 | 原时间交付 1 次，再轮询 0 | Main 醒一次，之后正常完成 |
| 探针 `candidate`：只在测试里把未引用 B 的 wait 恢复为 active（等价于删掉撤销），最后一步是 final | 原时间交付 1 次，再轮询 0 | 落在已接纳 complete 的 Work 上：不调模型、状态不变；完成后留下一条未消费的 signal |

另外两项观察：
- 被唤醒的请求里有 B 的卡片，也能看到自己上次的 wait 调用（含 600）；`get_tasks(id=自己)` 返回
  `status=cancelled`，并带原 `time_due` 的到期时间。
- 九个场景里，`completed` 之后远期轮询都交付 0，模型请求数不再增加，状态始终是 `completed`。

## 第二轮判定

- “Main 回答了 B，却既不完成也不重登”的状态，在正常激活里**不可达**。被卡片唤醒的那次激活只有两种
  结尾：控制调用（如 wait），或无工具 final。后者按合同就是完成（`main-agent-runtime.md:275`），
  所属执行未结束时停在 `work_owned_execution_pending`。最接近的可达情形是“隐式完成”。
- 三种时间语义分开看：
  1. **明确最晚时间**：Work 已被卡片提前唤醒，上限已经起过作用。
  2. **主动复查**：按合同只用一次，唤醒即结束（`:729`）；它只对插话有“交付后保留原定时信号”的明文
     （`:656`、`turn_execution.py:373-376`），对子项卡片没有。
  3. **当前 Work 已醒**：模型要重新决定。要保住原时间，可以用读到的到期时间登记 `at`（已实测可达，
     只触发一次）。
- 删掉撤销（`candidate`）后，原 timer 只会落到已决定完成的 Work 上，没有可观察的好处，还会留下一条
  悬空 signal。等待指向 B 的情形（W5）本来就必须解开。因此 F13 以“取消其他等待”定义的缺陷，在可达
  路径上**未成立**。没有发现完成后复活，也没有一项被记成另一项的成功。
- 风险（不判缺陷）：模型回答 B 后用一句普通 final 结束，就等于决定完成。之后 A 的结果和原定复查都
  不会再经模型处理，这是合同允许的模型决定。真实模型会不会这样收尾，离线无法验证。

## 复审建议与实验边界

- 不修改 `_tell_parent` 的撤销，不在 #844 里另做 F13 修复。把任务书第 72 行的“典型失败”改成可达表述：
  “等待指向正在等父项授权的 run 时没有解开（W5），或一项被当作另一项的成功”。
- 如果产品上要求“无关子项的卡片像插话一样保留主动复查”，这是合同变更，不是最小修法。至少要同时做到：
  保留 accepted wait；final 只结束这次处理而不完成目标（同 `complete_final`）；W5 情形仍要解开。
  本轮保留一次性等待。
- 验收产物：`test-results/os-interrupt-action/*.json`，以及上面的复现命令。

本组绝对时间对照使用数据库里的原 due 换算到带时区的 ISO 时间。它证明重新登记绝对时间能工作，没有证明模型可以直接复制工具结果。基线的查询只给出 Unix 秒数。重新登记相对秒数时，产物中的 due_offset 含真实处理耗时，多次运行数值会有差异。

## 尚未测到的边界

- `question` 类请求与 `unowned` 路径：只读码，与 permission 共用同一函数。
- 同一 operation 恢复后再次真实丢失：现行设计不再告知，是否合理未判。
- 换一个连接 ID 再次离线（每次新连接都会撤销一次）。
- 场景 8 中延续到下一次激活的 active wait 后来怎样处理。
- 第二轮没有覆盖：显式改目标（只读了 `work_repository.py:916-921` 撤销 wait 的代码）、`deadline`
  参数本身、提问类卡片、执行者丢失或离线卡片，以及“插话保留计时”的现有路径（只读合同和代码）。
- `waiting_user` 根项、重启或恢复中途、真实 Claude/Codex 驱动、真实并发。
- 条件命中值的写法不统一：轮询命中记为 `succeeded`（run 回执），重登绑定记为 `completed`（Work
  状态）。两者都是真实成功，只记录，不判定。
- #844 的 after_result 版本语义不在基线内，未测。
