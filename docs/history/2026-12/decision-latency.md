# 发送决定和等待登记的成本

2026-12-30，基线 `34c62452`。接续 [#985](https://github.com/YuanYeYouTao/Yuki/issues/985)、[上一次发送与等待回放](work-send-followup.md)和[等待唤醒复核](work-wake-followup.md)。依据[共同约束](../../architecture/development-contract.md)、[工具合同](../../architecture/tool-kernel.md)、[执行与结算](../../architecture/main-agent-runtime.md#结束决定与结算)、[等待](../../architecture/main-agent-runtime.md#等待条件与唤醒)及[出站回执](../../architecture/provider-output-boundary.md)。

## 问题与取舍

观察中同一长任务有两种决策。一次响应同时汇报并等已有子项，或先发送再由下一份响应决定等待。两种路径都已有线上样本。额外模型时间发生在进度消息确认之后。登记的等待使用已知执行编号，只能证明编号已存在，不能证明决定与发送回执无关。分别量模型调用、发送前后衔接、等待登记和整个激活。保留已付响应的每个调用和次序，不自动把分轮改为同批，也不把分轮时间算成首响收益。

## 两轮架构复审

1. **决定归属**。沿主合同、实际工具声明、协议响应、整批配对及结束出口核对。同批 `send` 和 `wait` 已有两种顺序，自动接纳后追加当前根的状态。`end_turn` 只用于无当前工作的一批普通发送。新问题依据送达回执中的内部事件订阅，需要先看到回执。显式等待已有执行不要求再调模型。只在真实请求中出现阻碍时改装配，保持自主选择、固定工具声明、所有来源和已付输入。
2. **登记归属**。等单个执行时，[WorkControl](../../../src/yuki/runtime/work_control.py) 先解析命令的工作来源，否则用给出的工作编号。原查询为每个条件展开当前工作全部后代再查成员资格。已有[父子关系](../../../src/yuki/runtime/work_tree.py)允许从目标沿父链反查，遇到当前工作即可停止。预期工作量从每次随整棵子树增长变为随实际核对的祖先数增长，单次查找仍有索引代价。保留本会话同代次下可接续委派的同人授权分支。保留终端读取，它可能取得并登记原完成回执。等待登记事务中的消息水位只供本会话消息与插件事件使用，按需要在原事务读取，不能提前到准备阶段。

## 先验失败矩阵

| 场景 | 排除的失败和验证依据 |
| --- | --- |
| 同批发送与等待，发送在前或在后，先发再决定，提问后按事件等待，显式完成与普通结束 | 吞调用、重发、把工作提前结束或买空响应、用推测的问题编号。用原 HTTP 双协议回放核对实际请求、网关确认、工作和等待。 |
| 仅一个目标，增加已完成同级工作与子树，或增加目标深度 | 语句数不变却扫描旧子项，在同一入口记录实际参数化只读查询、查询计划与 SQLite 虚拟机步数。先记录基线，再对同一输入重放。 |
| 子项、孙辈、工作自身、命令指向本人或后代、指向外部根、目标不存在 | 漏掉目标本身、只认直接子项、允许自己等自己或把命令编号误当任务身份。用真实等待工具和持久绑定核对，核查子查询与递归锚点的关联范围。 |
| 非本人、跨会话、不同代次、原委派换父、退出或结果未知、已读后继续、当前子项等父答复 | 以树归属覆盖委派授权或跳过待答检查、把旧终态当新结果。沿现有本机委派同意、拒绝和交接用例复核。 |
| 仅运行、时间、问题，混入消息或插件事件，任一和全部等待 | 无关等待占用写事务读取会话历史，或漏水位、误取旧消息、覆盖已有提问答复、首项命中提前结束。核对 SQL 读取、原绑定、后续事件与信号。 |

## 验收

在临时 SQLite 使用工具入口与既有委派和发送 E2E。对新增历史引起的实际扫描做前后对照，不把固定连接次数、索引名或毫秒数当产品规则。只保留合成标识、行为及成本。计时样本和真实调用分列，任何真实外部操作只查已有回执。

### 改前和改后

[新增回放](../../../tests/integration/test_decision_latency_e2e.py)沿真实等待工具登记全部四个运行，取直接子项、孙辈、根的命令和孙辈的命令。对登记时的归属查询，保留 SQL 及原绑定参数于测试进程，随后固定这四个目标，增加同根已完成子项，重放相同读取。用独立连接查看查询计划，再按每条 SQLite 指令计数。只公开合成结果和统计，不把指令数当作毫秒。

| 增加无关子项 | 原归属查询 VM 步数 | 改后 VM 步数 |
| ---: | ---: | ---: |
| 0 | 550 | 411 |
| 64 | 7,206 | 411 |
| 512 | 53,798 | 411 |

基线先出现两例失败，一例通过。新增一个已结束旁支会让本组四个目标多运行 104 条 SQLite 指令，纯计时等待也会在写事务里查询最新事件。现沿目标及其祖先核实归属。执行计划从物化后代集合变为按工作主键逐层查父，判断中不需要按深度排序。命令来源子查询在递归起点依原运行编号取得 Work。跨根原生委派仍独立核验。消息与插件条件首次用到水位时才读一次，纯计时等待不再查会话事件。新消息仍能命中混合等待，登记前的消息不命中。对照[委派回放 X4](../../../tests/integration/test_delegation_wait_ownership_e2e.py)，同一人物有 1 或 402 个可见委派时，登记一次运行等待的语句数均从 23 降到 22，调度检查仍为 10。X4 现在按该次工作与委派的两个真实编号定位核权语句，不绑定递归查询名。

### 复审结论

[主循环](../../../src/yuki/services/turn_execution.py)给请求完整声明并允许自主调用，接纳的等待在整批配对后结束该激活。发送与控制按实际次序执行。同批提交与工具能否并行执行分开处理，不能让登记绕过前面的发送。实测无需改动模型参数、主提示、工具声明或控制出口。对只等一次新提问的场景，仍要先取本次送达事件。此前分轮是否需要看回执缺少独立依据，本轮没有改变模型调用数，也没有把确认后可能节省的模型时间计作本次收益。

### 复跑

```sh
YUKI_COMPLETION_DIR=test-results/decision-latency/receipts .venv/bin/python -B -m pytest -q \
  tests/integration/test_decision_latency_e2e.py \
  tests/integration/test_delegation_wait_ownership_e2e.py \
  tests/integration/test_work_nested_ownership_e2e.py \
  tests/integration/test_plugin_wait_entry_e2e.py \
  tests/integration/test_wait_time_view_e2e.py \
  tests/integration/test_waiting_foreground_e2e.py \
  tests/integration/test_work_receipt_wait_e2e.py \
  tests/integration/test_work_reply_wait_scope_e2e.py \
  tests/integration/test_send_end_turn_e2e.py \
  tests/integration/test_work_explicit_finish_e2e.py \
  tests/integration/test_work_reply_ownership_e2e.py \
  tests/unit/test_work_wait_supervision_regression.py \
  tests/unit/test_subagent_result_checkpoint.py::test_original_sandbox_completion_keeps_remaining_all_wait_conditions \
  --junitxml=test-results/decision-latency/suite.xml
```

`test-results/decision-latency/{ownership,timer,message}.json` 保留查询计划、分组步数与事件水位读取。对照时将两份新增和调整的 E2E 放入基线源码运行，用同一版 SQLite 对比。X4 数据在 `test-results/delegation-wait-ownership/query_cost.json`，同批与分批请求和等待结果在 `test-results/work-explicit-finish/`。

本地上述 193 项通过。Chat Completions 与 Responses 的合成回放都得到以下结果。含第一轮的委派或读取，同批发送和等待两种顺序各用 2 次请求，先发再等待与等提问答复各用 3 次请求，同批发送和完成两种顺序各用 2 次请求。每个样本仅一次实际模拟投递。三条 SQLAlchemy 建表依赖环警告来自已有临时库建表。以上没有通过真实模型重放，也不说明线上采用率发生变化。
