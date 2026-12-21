# S2 终态续接与 S3 隔离的离线验收计划

2026-12-15，基线 `3fa9ef63`，写于测量之前。所用部件：真实 processor、Main、Host 接纳、Work、调度器和 SQLite 回执。模型由脚本代替，搜索由内存 provider 代替，网关是假的。不调用真实模型、网络或外部账号。

## 3fa9ef63 现有覆盖的空缺

- `test_next_private_turn_reads_previous_execution_facts` 只验证私聊下一轮能读到 recent_work。没有核对原 completed 是否被改写、是否被重开、是否重买调用、预算有无变化、新 Work 的来源，也没有覆盖群内直接委托。
- `test_superuser_abandon_failed_work_e2e` 拒绝的对象是 failed Work 和跨会话超管放弃，不包括终态 completed 后同一人的新事件。
- 三组已复跑的 E2E（group attribution、mixed admission、handoff resume）不涉及下面两类情形：私有笔记和搜索结果进入群请求，以及账号转出后同一个群里出现新人物。

## 先列失效情形

S2：终态 completed 之后，同一人发来新事件 E2。

1. **原 completed 被改写。** A 的 state、revision、updated、checkpoint（含 note）、source 或计数发生变化。
2. **原执行被重开。** 带 event_id 或不带 event_id 的 resume 对 A 被受理。E2 进入了 A 的 inputs。扫描调度器或用同一数据库重建运行时之后，A 重新排队，或者新增了 journal、effect、wait。
3. **已付调用被重买。** E1 的搜索在 E2 或扫描中再次执行。模型请求数超过脚本步数。
4. **预算清零或串账。** A 的预算行变化。B 继承了 A 的计数，或漏计接纳之前已付的请求。
5. **新请求没有可信来源。** B 的 trigger 不是 E2 的内部事件 ID，actor 不是原 Person，或者 origin 不是 user_message。
6. **语义承接中断。** E2 的首个请求看不到 A 的 ID、状态和原步骤。在原会话用 get_tasks(A) 读不到 note 和结束文本。B 无法在不改动 A 的前提下用自己的来源记下承接。

S3：私群隔离与跨会话隔离。

1. **自动装配泄漏。** 私聊里仍在等待的 P 带有笔记和搜索结果。在同一人的群请求中，recent_work 或 available_work 出现了 P，或者请求正文里出现了 P 的笔记或搜索结果。
2. **旧 ID 查询越权。** 在群里执行 get_tasks(P)，返回了 steps、context_note、completion_text，或者 progress_available 不为 false。
3. **旧 ID 改动越权。** 在群里对 P 的 resume 或 forward 被受理，P 的事实因此发生变化。
4. **旧 refs 被接受。** 群 Work 的笔记引用 P 的 effect 或 P 的触发事件，却被接受。或者拒绝之后，新旧笔记混写。
5. **同名材料串线。** 群里出现同一句话，复用了 P，或者搜索去重到 P 的回执。群 Work 的 note 或外发内容带有私有标记。
6. **撤回不对未来生效。** 把账号 10001 转给另一个人 Q。Q 在同一个群里，仍能自动看到 P 在群里的 Work G、它的笔记或进度，或者对 G、P 的 resume 被受理。也可能出现另一种失败：转移改写了 G 原有的来源。

## 判定口径与限制

- 每个情形只记录布尔事实和错误码，先写产物，再整体断言。某一项失败时记下反例，其余项照常执行。
- 脚本模型不能证明真实模型会这样决策。这里只验证写入、回执、授权和装配行为。
- 转移之后，Q 的 Person 由夹具直接给出（与 ingress 转移后的解析结果一致），没有重跑 ingress。ingress 的解析见 `test_ingress_person_observation`。
- 不做协议交叉（P0 已经覆盖五种协议），也不模拟断电。

## 复现

```bash
cp docs/history/experiments/agent-os-2026-12-15/continuation/continuity.py tests/integration/test_research_continuity.py
python -B -m pytest tests/integration/test_research_continuity.py -q -p no:cacheprovider --basetemp test-results/os-continuation/tmp
rm tests/integration/test_research_continuity.py
diff -r test-results/os-continuation/facts docs/history/experiments/agent-os-2026-12-15/continuation/results
```

产物只保存布尔值、计数、状态和错误码，不含 ID、时间和正文，可以与 `results/` 逐字节比对。

## 结果（测量后补记，3fa9ef63 本地离线）

本次跑了 3 项：s2-private、s2-group、s3-isolation，全部通过，检查项分别是 23、23、28 个。连跑两次，产物逐字节相同。没有出现反例，所以本轮没有需要停下来的失败。正向对照证明以下几项检查能看到它们声称不存在的东西：自己会话的请求里带有标记、运行资料块存在、原人物在群里能读到 G 的笔记。

本组未改产品代码。复审核对了以下边界：

1. 同样是对 completed 的 resume，不带 event_id 返回 `precondition_failed`，提示文字是"检查参数后再试"；带 event_id 返回 `resume_work_not_authorized`，提示文字是"已结束或无权恢复"。两者都拒绝了，A 的事实也没有变，但前一种提示可能诱导模型做无效重试。
2. 跨会话用户和转移后的新账号持有人 Q 按 ID 调用 get_tasks 时，能拿到 goal、creator、creator_person_id、usage 和 wait 登记，拿不到 steps、note 和 completion_text。这符合 [主 Agent](../../../../architecture/main-agent-runtime.md) 规定的全局安全目录。本例的 goal 由 Host 接纳生成（`处理请求 event:N`），不含正文。如果是模型用 `start` 写下的 goal 文字，按 ID 就能跨会话读到。原人物的 Person ID 也对 Q 可见。本组仅验证现行授权范围。
3. B 只能用自己的 note 文字加上自己的 event ref 来表达对 A 的承接，没有指向 A 的结构化 ref。这样做能表达承接，也不需要改写 A。
4. 夹具中 effect ref 用的是派发时的 `session.call_key`，没有验证模型在真实回合里如何得知自己的 effect key。
