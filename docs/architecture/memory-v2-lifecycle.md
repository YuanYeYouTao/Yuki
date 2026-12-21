# Memory 到期维护

`MemoryMaintenanceWorker` 只根据事实明确的 `valid_until` 处理到期失效，使用
`expired` 原因。来源类型、年龄、importance、confidence 与读取频率不构成自动淘汰依据；
没有期限的事实不会因为陈旧自动失效。事实、证据、版本和状态事件保留。

[到期维护](../../src/yuki/memory/maintenance.py)只读发现一批已到期候选。空批不申请 writer，有候选时用短事务按 ID 复核状态仍为 `active` 或 `contested` 且 `valid_until` 不晚于本批时间。已被替代或延期的条目跳过。失效与状态事件在同一事务提交。无需准备证据正文、扫描历史或调用模型。
后台循环记录批次异常，后续轮询重新查询候选。
关闭沿当前 Worker 生命周期处理；批次由自身锁串行，不与 Dream 共持跨模型长锁。

## 配置与管理

```dotenv
MEMORY_MAINTENANCE_ENABLED=true
MEMORY_MAINTENANCE_INTERVAL_SECONDS=300
MEMORY_MAINTENANCE_BATCH_LIMIT=100
```

这三项通过 RuntimeConfig 更新；批次大小和周期是运行预算，不是内容价值标准。

```text
/ai admin memory maintenance status
/ai admin memory maintenance run
/ai admin memory doctor
```

`status` 查看维护状态，`run` 在当前配置下执行一批，关闭维护时返回零。`doctor` 汇报一致性、过期积压与可用的自省统计，具体证据问题查[来源审计](memory-v2-quality.md)。同 key 多条独立
active 事实是合法状态。发现来源或队列问题时按原内部 ID 和回执核查，不清库或重写历史。
统一变更及恢复边界见 [Memory](memory-v2.md) 和 [变更合同](memory-change.md)。
