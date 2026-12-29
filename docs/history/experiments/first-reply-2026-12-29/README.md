# 首次模型、工具与回执 · 同机交替实测

## 对照边界

基线 `c6832396`。macOS ARM64，Python 3.12，同一虚拟环境和依赖锁，每组新进程、临时 SQLite。运行[多人脚本](../../../../tests/integration/test_active_chat_cost_e2e.py)的 1、4、8 人三项，每项都完成 16 名不同 Person 的设备鉴权和 SSE 初始同步。按相同顺序同时投递独立私聊，模型替身先写便笺、再发送、最后交回内部结果。走真实前台、工具、工作日志、Outbox、确认入库和预算，平台用模拟接收器。SSE 初始订阅有效，积累唤醒后再排空，因此未把真实页面渲染、网络推理和连续重拉计时混在其中。

[逐轮数据](arrival.csv)中 pairs 为第一轮三对，driver 为第二轮六对。后者按旧新、新旧反序交替。每对的计时起点均为创建同批入口任务之前，首模型是脚本响应入口，回执是 Social 从原记录取回结果，最后是处理返回。每行一条会话，SQL 和借连接是整批累计数，不能按人数再次相加。检查每个账号恰有一次投递、原 Work 完成、三次模型两次工具、无关订阅零唤醒、关闭后无遗留订阅。样本来自同一台机器，含冷启动和调度抖动。不能据此预测外网绝对耗时。

## 复审改变了什么

第一轮仅减少重复 checkout、候选和重复装配。8 人时总借用 929→905，SQL 3630→3598，首回执中位数 906.5→934.9 ms。减少查库次数未能证明提速。逐条跟踪发现缓冲读取的游标创建、执行、取数、关闭分别唤醒同一线程。于是增加第二轮，仍以原基线为对照，同时合并每条缓冲语句内部的线程往返。下表单位毫秒，中位数取中间两项均值，P95 按最近秩。每组总共 6 次进程测量，8 人的 48 条观测共享 6 个并发批次。

| 同时聊天 | 每版会话数 | 首模型中位 | 回执中位 | 回执 P95 | 返回中位 | 借用 | SQL |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | 6 | 74.80→62.83 | 154.39→129.03 | 164.28→139.09 | 188.63→156.09 | 117→114 | 452→448 |
| 4 | 24 | 167.78→144.21 | 392.53→324.94 | 435.83→358.22 | 493.21→408.30 | 465→453 | 1,814→1,798 |
| 8 | 48 | 332.34→292.27 | 783.93→660.89 | 920.24→762.42 | 1,018.41→842.09 | 929→905 | 3,630→3,598 |

已测路径减少真实处理成本。活跃写入仍共享 SQLite writer，8 份实际请求仍要处理 8 份输入、预算、工具与回执。各时段不能跨实验相减得到单项收益。

## 查询与驱动

- [Work 候选](../../../../tests/integration/test_activation_lookup_e2e.py)同会话增加 256 个无关开放根。旧实现取 2→258 行，SQLite VM 4,655→12,847 步。只在外层套 IN 子查询仍扫开放范围，4,747→7,308 步。最终按全局源键和事件表达式索引定位，再核会话及原来源，2→2 行，4,732→4,733 步。包含独立读连接初次解析 schema 的成本。精确执行 ID 独立查找，选择后不跨租约复用候选。
- [17 组驱动差分](dialect.py)比较真实方言默认调用与项目缓冲入口，普通 SELECT 4→1 次、DML 3→1 次、7 行分四次 INSERT RETURNING 16→4 次。显式 no_parameters 4→4、流式与 yield_per 5→5。发现批量 RETURNING 即使有 description 也应保留 executemany 丢行语义，修复后元数据、行值、错误码、诊断和事件顺序一致。另见[事务与流](../../../../tests/integration/test_sqlite_buffered_calls_e2e.py)、[取消与回滚](../../../../tests/integration/test_sqlite_cancel_rollback_e2e.py)。
- 使用 SQLAlchemy 的 do_execute 与 do_executemany 事件以及 run_async。适配层还依赖锁版 SQLAlchemy 2.0.51 的游标缓冲区 _rows、aiosqlite 0.22.1 的 _execute 和 _conn。只在 sqlite_connection.py 接触这些内部接口。依赖升级要重放差分，尤其是单条、批量和流式返回。单次调用不跨语句或事务，未合并业务提交。

## 复跑

在目标版本各自的干净工作树，使用项目依赖与本机 vec1。比较两版时把新版的 test_active_chat_cost_e2e.py 放到各自 .cache/bench-c683/probe.py。每个进程给 YUKI_RUNTIME_SAMPLE 一个独立绝对目录。复跑当前测试时可直接指定原测试文件，省略 -p tests.conftest。网络实验另见[搜索](../speed-search-2026-12-29/)。

```sh
export PYTHONPATH="$PWD:$PWD/src:$PWD/packages/yuki-agent-connector/src"
export YUKI_RUNTIME_SAMPLE="$PWD/test-results/speed/sample"
python -m pytest -q -p tests.conftest .cache/bench-c683/probe.py
python docs/history/experiments/first-reply-2026-12-29/dialect.py
python -m pytest -q tests/integration/test_activation_lookup_e2e.py tests/integration/test_sqlite_buffered_calls_e2e.py tests/integration/test_sqlite_cancel_rollback_e2e.py
```
