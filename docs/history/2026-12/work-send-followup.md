# 任务书与复审 · 工作中的发送、等待与收尾

2026-12-30，基线 `a6e5aaa2`。依据[共同合同](../../architecture/development-contract.md)、[主循环结算](../../architecture/main-agent-runtime.md#结束决定与结算)和[显式结束实验](work-explicit-finish.md)。

## 现象与方案

本次线上采样中，普通发送已经能当轮结束，带工作根的十轮发送后仍各有一次空响应。长任务中还常见汇报和登记等待分两次请求。单看轨迹不能断定后一步是否依赖回执。先做相同决策的同批与分批对照，核查真实请求中的主合同、固定工具声明和自动接纳增量，再整理指引和手册。

- 可独立决定的发送、结束或等待，展示怎样在同一份响应中一起给出。无需额外请求来确认一条空正文。保留两种调用顺序。
- 等待某次运行取原执行回执。若必须检查送达、读取问题事件编号或再决定下一步，保留分轮能力。
- 不把发送、目标是否为空、消息内容或回合数当作工作结束依据。不增加工具参数、等待条件、额外查询或接纳门槛。

## 先行列出的失败情形

1. 把首次请求的无工作状态沿用到自动接纳后，或将单纯答复、被拒的控制调用错误接纳。接纳时没有显式目标也要显示真实归属，原前缀和工具配对不变。
2. 已知运行编号时同批等待被吞掉、先等待就丢掉汇报、用错误编号订阅，或已登记等待后仍购买空响应。分轮等待也要保留原运行。
3. 提问要等本次消息的回复，却提前使用平台消息编号、旧问题或虚构事件代替原发送回执。送达失败、部分送达、未确认不能伪造成功。
4. 已有工作只汇报进度或临时答复，`end_turn` 被解释成完成整个目标，丢掉后续操作。反之，主动决定结束后又索要一次正文。发送失败不能改写独立的结束决定或隐去失败。
5. 压缩、恢复、未读子项结果或新输入改变结算，或因引导模型同批调用丢失原先可见的事实。

## 验证计划

使用隔离的 Chat Completions 与 Responses HTTP 夹具、模拟 OneBot、实际主循环和临时 SQLite。新对照取本次子项及本次提问的真实工具回执，比较请求数、投递事件和已登记的等待。沿用原有自动接纳、结束、投递异常、压缩和恢复 E2E。产物存于 `test-results/work-explicit-finish/`，只记录合成数据。脚本化决策只验证执行路径及可节省的请求，模型选用率需另看后续线上数据。

## 改前实验

两种协议的八个新增对照在原运行时即通过。每个场景实际发送一次，初次读取或委派也算一次主请求。按同一协议下的文件名后缀对照。

| 场景 | 主请求数 | 已持久化事实 |
| --- | ---: | --- |
| `send_wait`、`wait_send` | 2 | 根等待，条件指向本次委派创建的子项 |
| `later_wait` | 3 | 同类子项等待，汇报和等待分开 |
| `question` | 3 | 根等待回答，问题编号等于本次已送达事件 |
| `send_finish`、`finish_send` | 2 | 自动接纳的根完成，内部结果保留 |
| `late_finish`、`still_waiting` | 3 | 同样调用 `send(end_turn=true)`，后续分别决定完成或等待 |

后两行来自原有对照。`end_turn` 在已有工作中不携带完成整个目标的决定。直接截断会同时丢掉有效的等待或内部结果。已知的发送和控制决定用已有同批路径即可省一次请求，给新提问登记等待仍必须先看到其回执。

## 复审与改动

1. 实际请求中的自动接纳增量已经带有当前作用域、真实工作编号和空目标。保留原请求的无工作状态和工具配对。固定合同明确看最新的本轮状态，区分普通回复、整项完成和等待，给出同批调用的例子。发送结果会影响下一步时先取回执。确认委派和等待执行可同批给出。
2. 整理 `send`、`manage_task` 和 `wait` 描述，删除唤醒材料中重复的泛化等待要求。说完无需再调发送，空发送仍在平台调用前拒绝。原测试对指定句子逐字断言，改查固定合同只装配一次，保留运行效果的验证。同步手册与现行架构说明。
3. 回放重复验证两种顺序、独立结束决定、待观察子项、压缩与恢复。持久等待只绑定真实执行或问题编号。未确认的发送保留未知，已完成的工作不据此推导消息送达。未修改执行、权限、存储和结算路径。

## 复现

```sh
YUKI_COMPLETION_DIR=test-results/work-receipt-wait .venv/bin/python -m pytest -q \
  tests/integration/test_send_end_turn_e2e.py \
  tests/integration/test_work_explicit_finish_e2e.py \
  tests/integration/test_send_turn_end.py \
  tests/integration/test_send_hint_e2e.py \
  tests/integration/test_current_material_main_contract.py \
  tests/integration/test_handbook_e2e.py \
  tests/integration/test_work_receipt_wait_e2e.py \
  tests/integration/test_compact_delivery_e2e.py \
  tests/integration/test_unread_subtask_result_e2e.py \
  tests/integration/test_foreground_finish_recovery_e2e.py \
  tests/integration/test_delegation_progress_e2e.py
```

分组运行共 166 个不同用例通过。手册初版把字段当作独立工具名标记，改用“内部事件编号”后通过工具目录校验。重点核对 `test-results/work-explicit-finish/{chat_completions,responses}-*.json` 中的请求数、实际发送、事件和等待条件。上线后的观察应区分送达前耗时、送达后收尾耗时与确有后续动作的轮次，不把本次合成对照算成线上提速。
