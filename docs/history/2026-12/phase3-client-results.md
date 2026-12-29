# 第三阶段客户端复验 · 2026-12-29

对照[任务书 C01–C14](phase3-client.md)。基线是 Yuki `333d603a` 和 Desktop `185da1b7`。改动为同一批第三阶段代码，个人 API 从 22 到 23。Desktop 合同的最终后端提交以 `contracts/source.json` 为准。以下使用 macOS、隔离 SQLite、脚本化模型和真实本机 HTTP。没有测生产环境、外部模型或平台分发。

## 服务端

- C01–C06 覆盖个人流、共享快照、撤权、关停、回执、授权目录和委派维护。单独写计量、续租加释放、不相关人员目录变化，从 1、2、1 次唤醒降为 0、0、0。三笔实际数据库提交的维护代次仍前进三次。空活动提示后收到的下一帧从通用刷新变为下一笔真实工作变更。同设备多流仍共享读。不能判断完整影响的事务仍通知全体订阅者，混合回执写入会遍历订阅者，未将其计作定向分发。
- C07–C08、C12 在授权事件页中选取 0、1、12 张可见终态卡。零张不读卡片，1、12 张均执行 21 条 SQL，原事件页为 11 条且仍需逐卡详情。12 个标题各含 300 个汉字时，原页约 12.9 KB，另行读取的 12 份详情合计约 23.4 KB，新页约 29.6 KB。详情是同一 API 投影序列化的体量，不计 HTTP 包头。等待中的原运行按活动的工作与运行编号配对。卡片不包含预算、完整结果正文、原工具参数或审批内容。
- C13 同一消息下工作先结束、再变更终态、再重开，SDK 从 Home 与事件页看到的版本均为 1、2、3、4。原版没有中间的终态变化时 Home 为 1、2、3，事件页始终为 1。单消息订阅仍沿原事件查证。

## Desktop

- C07–C12 的渲染夹具只进聊天页。2 张和 25 张卡的冷详情 GET 分别从 2、25 降为 0。原委派结束只刷摘要，不再读那张详情。输入命令面板搜索结果附件和工作时没有新请求。面板开着时发送一次活动和一次配对码变化，25 卡样本中全缓存枚举的累计条目从 340 降为 0，不再读事件页。旧页缺字段的回退仍保留原读法。
- C09 的三种 HTTP 乱序均保留原锚点、原事件及新增消息。已有范围按加载数量一次向前读，尚未到原下界时沿游标补页，若代次或版本冲突则重读。旧事件的关联工作可独立变化，不能仅凭末事件 ID 判定前缀仍可复用。文字传输和渲染仍随加载量增长。
- C10–C11 真实 Electron 加载 400 条历史、8 个工作。面板 431 个候选，五次热开首帧中位约 18.8 ms，脚本中位约 5.0 ms。打开面板的测量与按字符输入分开。输入用例核对结果和发出的请求，没有单独采集各种输入法的绘制分布。
- C12–C14 的双端联合场景额外加载 128 条历史，滚到首条后再发送。后端记录同轮搜索、读取和证据进入模型，随后原委派审批、插话、接续和部分投递。原始回执的第 3 段未知，第 4 段尚未发送。两次服务端重启后双端沿原请求看到完整四段，原发送 POST 只有一次。该用例使用当前 Electron，旧字段的交叉验证使用渲染夹具，未安装其他发行包。

## C14 固定负载

每组在同一服务进程连接两人、三台设备和三条 HTTP SSE 流。前台始终发一条私聊，后台依次为空、单读、两台设备同时读人物、角色状态和历史，最后再并行一次另一人的私聊。每一行按顺序复用同一轮数据库。基线与当前源码交替各跑 5 轮，列出各自中位数。首次接受测发起端收到消息受理回执，全轮测后台 GET 和所有实际回复任务收尾。SQL 含并发的快照读取。

| 场景 | 唤醒次数 | 借连接次数 | SQL 数 | 前台接受 ms | 全轮 ms |
| --- | --- | --- | --- | --- | --- |
| 无后台 GET | 21 → 13 | 78 → 69 | 346 → 295 | 57.83 → 56.03 | 242.35 → 187.63 |
| 单 GET | 18 → 10 | 74 → 65 | 338 → 281 | 37.12 → 35.55 | 137.22 → 134.67 |
| 六 GET | 18 → 10 | 84 → 75 | 387 → 330 | 110.82 → 94.64 | 255.68 → 232.21 |
| 六 GET 和两人并发发送 | 39 → 21 | 161 → 141 | 749 → 627 | 143.81 → 130.55 | 382.79 → 319.09 |

另一次在并行构建、测试期间分批跑的双人样本，全轮中位从 479 ms 变为 531 ms。机器负载对耗时有明显影响，不能从这批数据外推线上分位数或保证每轮更快。固定 GET 测的是同样的后台压力，Desktop 自动少发的 GET 单列在上节。

## 复跑

用项目环境执行以下测试。服务端产物在 `test-results/chat-refresh/`、`test-results/sse-shared-snapshot/`。对照固定负载时，用同一测试代码和基线源码执行 `pytest -o "pythonpath=<基线目录>/src packages/yuki-agent-connector/src" -q tests/integration/test_chat_refresh_cost_e2e.py -k parallel_personal`，两份源码都需要相同的 vec1。保留每轮 `concurrent.json` 后再开始下一轮。

```sh
python -m pytest -q tests/integration/test_chat_refresh_cost_e2e.py \
  tests/integration/test_sse_shared_snapshot_e2e.py tests/integration/test_sse_shutdown_e2e.py \
  tests/integration/test_phase2_client_receipts.py tests/integration/test_client_continuation.py \
  tests/integration/test_shared_local_agent_e2e.py tests/integration/test_external_retire_e2e.py
```

Desktop 按 `docs/development.md` 指定隔离后端及解释器，执行以下用例。保留 Playwright 目录中的 `chat-summary.json`、`search-open-perf.json`、`delivery-timeline.json`、`http.json`、`loaded-history.png`、`permission.png`、`partial.png`、`confirmed-0.png` 和 `confirmed-1.png`。

```sh
npm run test:e2e -- chat-refresh.spec.ts history-query-order.spec.ts history.spec.ts \
  first-history-refresh.spec.ts work-refresh-order.spec.ts work-late-receipt.spec.ts \
  agent-shares.spec.ts computer-access.spec.ts device-security.spec.ts \
  message-receipts.spec.ts palette.spec.ts search-open-perf.spec.ts
```
