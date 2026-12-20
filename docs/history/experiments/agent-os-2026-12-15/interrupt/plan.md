# F13 离线交叉验收：委派卡片与父项等待

2026-12-15，基线 `3fa9ef63`（本工作树检出；未读取 git 元数据核对 origin/main）。只用现有离线夹具：
`test_external_agent_bridge` 的 TLS 设备 WebSocket、`NativeComputer` 协议替身、真实 SQLite Work
行、真实 `wait`/`message_task` 工具与 `deliver_due`。不调模型、不联网、不改运行时与产品测试。

## 测前读码结论（待实测）

- `delegation.py:485 _tell_parent`：插入 `subagent` 卡片；仅当卡片首次写入（source_key 新）、
  `wake=True`、父项处于 `waiting_external`/`waiting_user` 时，把父项**全部** active wait 改为
  `cancelled`，父项 `queued`、`reason=delegation_requires_action`，删 `accepted_control`。
  不看该 wait 的条件是否引用这个子项。
- 调用方：子项权限/提问（`settle` 的 `_REQUESTS`，键含 request_key）、执行者丢失/结果未知
  （键为 `lost:{operation}`）、未受理会话等待（`unowned`）、设备离线（键为连接级 event_id）。
- 正常结果不走 `_tell_parent`：`_publish_result` → `deliver_notices` → `wake_unwaited`，
  有 active wait 时不唤醒，由 `deliver_due` 轮询子项 Work 状态判定 `owned_run`。
- 进展（文本、工具、队列回执）`wake_event` 为假，不写父项输入。

## 先列失败情况

1. any[A,B]：A 完成后 B 被记为满足；或 wait 不交付；或重复轮询再交付一次。
2. all[A,B]：A 完成即交付整组；或 A 的部分满足丢失，B 完成后仍不交付。
3. 进展：A/B 的普通进展写入父项、唤醒父项或改动 wait。
4. all[A 已满足, B 提权限]：B 的请求被记成 B 满足或 A 的成功；父项不醒；卡片 child_id 错配；
   A 的部分满足在新等待中丢失；重放同一请求再次撤销父项新登记的等待。
5. 显式截止：无关子项 B 的请求/丢失撤销了只等 A 的 wait 后，原 deadline 不再到期，
   且父项可见视图里看不到原截止（只能靠模型重登）。
6. 断线：设备离线把 A/B 记为失败或完成；两张离线卡各撤一次等待；重连后再唤醒。
7. 重复回执：同一终态重放生成第二份结果或撤销新 wait；同一 operation 的第二次丢失再次撤销。
8. 交错：父项运行中（非等待）收到 B 的卡片，随后登记只等 A 的 wait，卡片被搁置、父项睡死。

判定：只有实测复现且与总任务书第 72 行/开发合同 §2、§5 不符时记为缺陷；读码推断不算。

## 场景与产物

每个场景独立 `bridge` 夹具。产物只存标签化事实（A/B/P、状态、reason、条件 matched 类型、
输入种类与卡片事件），不存 ID 或正文：`test-results/os-interrupt/<场景>.json`；摘要回填
`findings.md`。脚本正本 `probe_interrupt.py`，执行时复制为
`tests/integration/test_research_interrupt.py`，结束删除副本。
