# #898 已执行的插话转交后不再重做

基线 `c4b2f7f0`。现行规则见[主 Agent](../../../architecture/main-agent-runtime.md)中插话一节。

## 问题

根 A 在处理自己的目标时收到前台插话 E。A 没有显式接收或转交 E，直接用 `run_command` 做了 E 要的操作 R1，然后 `wait(run=R1)`。A 停在非计时等待、E 仍开放时，前台修复把 E 转给新根 B。B 看不到 R1，于是重做一次。

运行时缺少的事实是：R1 开始时 E 已展示给 A 且仍开放。所以后续处理者分不清“尚未回复”和“尚未执行”。

## 改动

- 派发时记录。插话已展示且仍开放时，发送和写操作在派发的同一个 writer 事务里，把这些插话的内部 ID 和原参数写进自己的回执（`invocation.open_event_ids`、`invocation.arguments`）。
  - 读、`wait`、`get_tasks`、`manage_task` 不记。
  - 这条记录不答复、不归属、不阻止转交。
- 转交后展示。新根的工作材料多一项 `handover`，列出这些原执行的当前回执、原参数、`effect_key` 和 `run_id`，最多 32 条。
  - 只在新根本来就能用 `get_tasks(id=A)` 读到 A 时展示。
  - 由模型核对请求是否已经做到。已做到只需答复；未决或结果未知时按 `run_id` 读取原执行，或查 A 的回执。
- 没有新表、没有迁移、没有新的付费调用。展示过输入的激活里，发送和写操作的派发在 writer 内多一次带索引的读；只有前台转交的新根每次激活多两次带索引的读，查询计划见下。

## 先写下的失败情形

| 编号 | 情形 | 不允许的结果 |
| --- | --- | --- |
| F1 | R1 在 A 登记等待前已结束，前台修复先于等待 tick（事故顺序） | B 看不到 R1，重做（2 次写入） |
| F2 | R1 在登记等待后结束，前台修复或等待 tick 任一方先发生 | 重做，或丢掉回复 |
| F3 | 前台修复时 R1 仍在运行 | B 找不到原执行去核对，只能重做 |
| F4 | A 停放后、前台修复前重启 | R1 与 E 的关联丢失 |
| F5 | R1 失败，没有写入 | B 被告知已成功，或被阻止重试 |
| F6 | R1 提交结果未知 | B 无法查证原执行，重做或凭空报成功 |
| F7 | 等待先唤醒 A，A 自己答复 E | 仍出现第二个根，或答复归属错误 |
| F8 | A 不带 `reply_to` 答复后结束 | B 重做；或运行时把这次发送当成答复而吞掉转交 |
| F9 | E 开放期间 A 发起参数很长的无关写操作（审查补充） | 回执存全文，B 的每个请求都重复这段原参数，长度没有上限 |
| C1 | A 看到 E 后跑了自己的无关命令 | E 不再转交，或 B 不做 E 的操作 |
| C2 | A 只做了查询 | 查询被当成答复 |
| C3 | A 根本没处理 E | B 拿到无关的交接事实 |
| C4 | 两条同文但独立的请求 | 第二条被按文本去重 |
| C5 | 第一次已答复后，明确要求“再做一次” | 第二次被去重 |
| C6 | 群内直接委托 | 与私聊结果不同；另一成员的执行被展示给 B |

C6 的另一成员情形在入口处就不会发生：`chat.stage_work_input` 只让同一 Person 的直接输入暂交活动 Main。`handover` 另外沿用 `get_tasks` 的读取范围。

## E2E

`tests/integration/test_foreground_exec_handover_e2e.py`：

- 走真实的 Processor、Main、Work、调度器、等待和 SQLite。
- 只替换 Manager 传输。替身后面是一个非幂等计数器，每次执行成功的 `switch-plan 2` 写一次。
- 模型由脚本扮演，只按本次请求展示的内容决定。运行时不按命令文本做判断。
- 各情形单独控制以下事件的先后：命令完成、A 登记等待、前台修复、等待 tick、重启。

每个情形都断言运行时事实：

- 哪些派发记了哪条插话。
- 每条输入最终的处理结果。
- 新根数量。
- B 实际看到的 `handover`。
- 实际写入次数、执行次数和回复。

## 结果

`summary-baseline.json` 是同一套 E2E 在基线源码上的输出，`summary-fix.json` 是本分支的输出。两份都不含随机 ID，可以逐字节对照。

| 编号 | 情形 | 基线 写入/执行 | 修复 写入/执行 | 修复 新根 | 修复 E 的处理结果 | B 看到的原执行 | 修复 回复数 |
| --- | --- | ---: | ---: | ---: | --- | --- | ---: |
| F1 | `incident_done_before_wait` | 2/2 | 1/1 | 1 | E=transferred | run_command(running) | 1 |
| F2 | `done_after_wait_repair_first` | 2/2 | 1/1 | 1 | E=transferred | run_command(running) | 1 |
| F2/F7 | `done_after_wait_tick_first` | 1/1 | 1/1 | 0 | E=answered | 无 | 1 |
| F3 | `running_at_handover` | 2/2 | 1/1 | 1 | E=transferred | run_command(running) | 1 |
| F4 | `restart` | 2/2 | 1/1 | 1 | E=transferred | run_command(running) | 1 |
| F5 | `failed` | 1/2 | 1/2 | 1 | E=transferred | run_command(running) | 1 |
| F6 | `unknown` | 2/2 | 1/1 | 1 | E=transferred | run_command(None) | 1 |
| F8 | `bare_answer_then_finish` | 2/2 | 1/1 | 1 | E=transferred | run_command(succeeded), send(succeeded) | 1 |
| F9 | `long_arguments` | — | 1/1 | 1 | E=transferred | run_command(succeeded)，原参数只展示前 400 字符 | 1 |
| C1 | `own_command` | 1/1 | 1/1 | 1 | E=transferred | run_command(running) | 1 |
| C2 | `query_only` | 1/1 | 1/1 | 1 | E=transferred | 无 | 1 |
| C3 | `unhandled` | 1/1 | 1/1 | 1 | E=transferred | 无 | 1 |
| C4 | `same_text_twice` | 2/2 | 2/2 | 1 | E=answered, E2=transferred | 无 | 2 |
| C5 | `explicit_again` | 2/2 | 2/2 | 1 | E=answered, E2=transferred | 无 | 2 |
| C6 | `group_direct` | 2/2 | 1/1 | 1 | E=transferred | run_command(running) | 1 |

- 基线有 7 个情形写了两次：F1、F2（修复先于 tick）、F3、F4、F6、F8、C6。
- 本分支每条请求只写一次。C4、C5 是两条独立请求，各写两次，没有按文本去重。
- F5：原执行失败，没有写入；B 读到失败后自己执行一次。
- F2/F7：等待先唤醒 A，A 自己答复 E，不产生新根。
- C1：B 看到 A 的无关命令，仍转交并自己执行 E 的操作。
- C2、C3：B 拿不到任何原执行。
- F9 是审查后补的情形，`summary-baseline.json` 里没有它。修复前回执存下 2045 字符的全文并原样展示给 B；修复后只存前 400 字符，截断时标 `arguments_complete: false`，其余 14 个情形的输出不变。
- 修复后的“B 看到的原执行”多为 `running`，因为 A 的回执只在 A 自己结清等待时才更新（见遗留）。这时 B 按 `run_id` 读取原执行，确认后才答复。
- 基线在新断言下有 12 个情形失败：上面 7 个重做；另 5 个（F2/F7、F5、C1、C4、C5）的行为与修复版相同，只是回执里没有归属事实。

查询计划（`EXPLAIN QUERY PLAN`，迁移 head 0179）：

- `handover`：`SEARCH runtime_work_effects USING INDEX ix_runtime_effects_work_updated (work_id=? AND updated>?)`，再对候选行做 `json_each`，按 `created` 的临时排序只作用于该范围。
- 派发时的开放插话：`SEARCH runtime_work_inputs USING INDEX ix_work_inputs_work_id (work_id=?)`，与 `send` 已有的答复归属同一个查询。

## 复跑

```bash
uv run pytest -q tests/integration/test_foreground_exec_handover_e2e.py
# 产物：test-results/foreground-exec-898/<case>.json 与 summary.json
```

基线对照：在 `c4b2f7f0` 的 `src/` 上运行同一测试文件，预期 12 个情形失败。两边的 `summary.json` 应分别与 `summary-baseline.json`、`summary-fix.json` 逐字节一致（各连续运行两次核对过）。

## 遗留

- A 的回执在 A 自己结清等待或读取之前保持“运行中”，即使 Manager 的完成通知已经入库。所以 B 常要多读一次原执行。付费请求数与基线 B 重做时相同（读一次 + 回复 + 结束，对比重做一次 + 回复 + 结束）。
- A 是同一人的自动化或插件来源时，读取范围不同，B 看不到 A 的执行，重做风险仍在。
- B 接手后 A 醒来，仍可能就同一结果再说一次。动作不会重复，回复可能重复。
- 能否不重做，取决于模型是否按 `handover` 判断。E2E 证明的是事实已经交到模型面前，不证明真实模型一定会照做。
