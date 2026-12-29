# Yuki 第二阶段设计复审 · Outbox、Inbox 与调度

2026-12-28 · 对应[两仓联合任务书](Yuki-第二阶段-Outbox-Inbox与调度重构任务书-2026-12-28.md)。Yuki 基线为 `4adcc27c`。Desktop 初查为已安装的 `51599b25`，跨仓复审使用最新主线 `729f5d6`。下文行号按相应基线。

## 结论

第二阶段由 Yuki 总任务书和 Desktop 配套任务书共同规定。每仓一个实现 PR，联合验收后按兼容顺序合并。三路独立复核分别查了发送与持久化、客户端与跨端授权、输入与调度。首轮草稿的 12 个问题均已写回正文及失败矩阵，联合复审另外修正了平台中断场景。本文确认的是设计和现有对照的可复现性。已独立复现 D4 两处分支误报。其余新增场景、实现、迁移、候选提交联合验收和发布尚未进行。

**首项工作**是用真实预留的尾段复现 O1。现有 `test_automation_delivery_history.py:197` 构造三个计划段，只插入成功和未决两个子行。那能验证“缺少一行”，却不能覆盖“第三行存在且仍为 prepared”。当前定时历史会把这行计入未确认，Social 视图则显示未发。先固定十段场景及缺行对照，改读侧不改实际派发，再按 O2–O6 的接纳与认领时序改变写侧。

## 逐项复审与处理

下表的“修订”均为任务书中的设计处理，并非现有代码已经获得这些能力。

| 项 | 基线证据和反例 | 任务书修订与验证 |
| --- | --- | --- |
| 发 1 | [service.py](../../../src/yuki/social/service.py) 1029–1084、1486–1620 可能先保存布局，之后才核当前发送权。首段拒绝后仍有 prepared | §3.2 区分布局、受理和实际领取。拒绝或校验回滚不变成未来派发权。O2 在拒绝写入前后各中断一次 |
| 发 2 | [delivery_intents.py](../../../src/yuki/runtime/delivery_intents.py) 41–102 需要活租约且预留就已计数，[主动回合](../../../src/yuki/services/proactive_turns.py) 87–117 有自身状态。终态后盲用新发言入口会漏记或重新计量 | §3.2 沿已覆盖的原决定核权结算；没有覆盖时不伪造租约。O6 核对原预算和无 Work 情况 |
| 发 3 | [分段循环](../../../src/yuki/social/service.py) 1046–1083 含段间等待。若确认一段就唤醒第二个派发者，可能提前发送、误写停止或提前放图 | §3.2 明确直发者持有、失主接管及竞争失败方的行为。O5 验证通知丢失、连接先恢复、跳过待核证页 |
| 发 4 | [仓库](../../../src/yuki/social/repository.py) 472–496 的 finish 只接受 executing。冷启后外部段可能已经 uncertain | §3.2 限原尝试的可靠证据作一次性结算。O3、O4 验晚成功、晚失败、重复及矛盾证据、撤权后确认 |
| 端 1 | [SDK](../../../src/yuki/client_sdk/client.py) 243–253、419–454 和[本地队列](../../../src/yuki/client_sdk/outbox.py) 114–122 将 ended 记为 result，pending 不再读取它 | §4 保留本地 result，投递另行定点复查。C3 覆盖无新事件、与 Work 同批变化及提示丢失 |
| 端 2 | SDK query 默认需要本地行。另一台设备没有原草稿，复制本地队列会扩大提交权 | §4 从原请求的有权 GET 读取。C2 跨设备、跨入口及同 UUID 不同 ACP session 对照 |
| 端 3 | [ClientRequests.get](../../../src/yuki/client_api/requests.py) 120–211 分快照读轮次和已确认输出，间隙可能出现设备撤权或事件清退 | §4 在返回新增事实前复核原人物、入口和可见性。C2 交错迟到 ACK 和清退，保留对真实晚到输出的核对 |
| 端 4 | [已有原生审批对照](../../../tests/integration/test_delegation_parallel_requests.py) 349–393 证明部分失败和未知仍需待决 | §4 按真实确认收起，不把提交当批准。C4 独立验证旧请求消失、双端回答和普通问题补充 |
| 入 1 | [ownership.py](../../../src/yuki/plugin_host/ownership.py) 285–295、355–394 可能匹配缺实际入口的旧记录，[发布侧](../../../src/yuki/plugin_host/notification_repository.py) 2209–2265 另核真实入口 | §5.1 以实际可发布的入口为准。I1 核真旧记录、缺 ID、同群多话题和同键重入 |
| 入 2 | [work_wait.py](../../../src/yuki/runtime/work_wait.py) 401–426、524–550 区分所等 run 与别项审批。撤权恰与审批到达时容易丢决定或双唤 | §5.1 沿原 run 交还，审批不证明终态。I2、I3 验复合等待、同号重放、独立截止与来源失效 |
| 入 3 | [外部执行仓库](../../../src/yuki/external_agents/repository.py) 885–895、990–1008、1069–1075 对脱离、丢轮和已交还的执行有不同约束 | §5.3 只允许可结算且序号有效的原执行被更新。I7 用已封口和下一轮成功作反例 |
| 调 1 | [批次让位](../../../src/yuki/services/turn_execution.py) 1677–1690、1758–1772 与[工作轮转](../../../src/yuki/runtime/work_scheduler.py) 270–300、336–350 看的就绪条件不同 | §6 复用真实就绪资格。S1 对照 B 有输入仍未到期、B 已就绪无真人插话、A 让位后又被选回 |
| 联合 | [App 入口](../../../src/yuki/client_api/http.py) 137–142 不接受客户端自带内部事件号。本地账本在同一事务写出站和回执，无法制造“平台已接收但 ACK 丢失” | X1 改为 A 提交 UUID，由服务端产生事件。分段断线发往同人有权的模拟 QQ 私聊。App/ACP 本地另测提交、回滚，ACP 仍限原会话 |

## 设计选择与证据界限

- 发送恢复不复用普通查询入口。保留[既有只读重入对照](../../../tests/integration/test_native_social_delivery.py) 558–579，用一个新的**原执行接续场景**验证有权尾段能继续。旧数据能展示不等于能恢复发送。没有原确认来源时维持未知。
- 父项收尾以原执行实际依赖为准。现有 `_owned_execution_clause` 覆盖有租约的运行子项与尚未交回的终态；排队、重试和推迟后才暂停需要专门反例。不能让用户汇报、审批卡片或某个计数决定工作完成。
- 首稿把单个 Yuki PR 的范围误作整个阶段的范围。Desktop 独立构建，必须同步交付界面、接续和审批修复。两仓互链 PR，先合并的一侧用 Refs，#971 按联合实测结果结案。
- 最小持久改动尚需 O2、O5 证明。需以原行和现有索引先作试验，写清哪些来源不可重查、谁拥有接续、谁能撤销、如何发现失主。若不得不新增列或索引，再按同一 PR 提交迁移和旧库回放。调度改动同理由 S1 确定具体等待点。

## 跨仓配套复审

核对 [Desktop #130](https://github.com/Institute-of-Agent-Life/Yuki-Desktop/pull/130) 合入后的主线，保留取消意图与实际执行终态分离的修订。再次交叉复核了消息详情、审批授权、事件刷新、契约和发布。下表记录首稿遗漏和处理。Desktop 依[仓库约定](https://github.com/Institute-of-Agent-Life/Yuki-Desktop/blob/729f5d640de7efaa08d6027294e5786504809a7e/.gitignore#L20-L30)在本地保留配套任务书，两仓 PR 和总任务书公开 D1–D5、X1 及对应实测。

| 复查 | 可核查的问题 | 工作归属和反例 |
| --- | --- | --- |
| 查询来源 | [事件结构](../../../src/yuki/client_api/responses.py)只有原事件号，另一台设备既无原请求号也无本地草稿。现有双端工作用例从 A 取得原请求，B 从工作页操作，未覆盖 B 从消息独立追溯 | Yuki 给本人原入口提供按内部事件查询，Desktop 从同步的原消息发起。D2 的 B 不注入请求号，另测失权、旧端、不同入口 |
| 查看副作用 | [verify](https://github.com/Institute-of-Agent-Life/Yuki-Desktop/blob/729f5d640de7efaa08d6027294e5786504809a7e/src/main/outbox/index.ts#L175-L198)可能发送或重提。正常已接收的消息没有对应的轮次和投递详情 | D1 沿主进程只读路径查询，核验打开与刷新没有写入或重发。留存原有传输恢复行为，结果未知也能显示确认段 |
| 纯状态和同批变化 | [连接管理](https://github.com/Institute-of-Agent-Life/Yuki-Desktop/blob/729f5d640de7efaa08d6027294e5786504809a7e/src/main/connections.ts#L1432-L1457)遍历多类队列且排除 result。[共享权限](https://github.com/Institute-of-Agent-Life/Yuki-Desktop/blob/729f5d640de7efaa08d6027294e5786504809a7e/src/renderer/views/Grants.tsx#L45-L52)只听 refresh | D3 从当前详情和有关对象复查，D4 用混合提交与断流重连对照。保留旧版必要通知，避免按历史量增长的重读 |
| 误报与自动重提 | [现有测试](https://github.com/Institute-of-Agent-Life/Yuki-Desktop/blob/729f5d640de7efaa08d6027294e5786504809a7e/tests/e2e/delegations.spec.ts#L167-L186)要求同一回答被调用两次。[原生占用](../../../src/yuki/external_agents/delegation.py)可仅代表仍在执行。[资源主入口](../../../src/yuki/external_agents/sharing.py)还可返回未知或错误 | D4 先改夹具与用例。工作端和资源主按真实原请求查证，即使回答操作号未到客户端也可核对。禁止渲染自动重提和根据待办消失宣布批准 |
| 权限分工 | [共享资源](../../../src/yuki/external_agents/service.py)不允许委托方和其 Yuki 代答资源审批 | 拆开个人委派竞答、同一有权用户两台设备竞答、共享资源仅机主端回答。业务问题与私有简报仍归委托方，观察者保持只读 |
| 合并、安装和更新 | [本地 Bot](https://github.com/Institute-of-Agent-Life/Yuki-Desktop/blob/729f5d640de7efaa08d6027294e5786504809a7e/build-tools/prepare-local-bot.mjs#L13-L24)按提交取镜像。[镜像工作流](../../../.github/workflows/desktop-image.yml)在主线推送或手动触发。合并后提交可能改变 | D5 先确认候选兼容，再固定实际主线提交、复核两个架构和安装包。临时测试镜像与正式分发分列。按[更新选择](https://github.com/Institute-of-Agent-Life/Yuki-Desktop/blob/729f5d640de7efaa08d6027294e5786504809a7e/src/main/managed-updates.ts#L38-L39)核实更高版本，手动安装不算一键更新成功 |

## 基线复跑

在 `4adcc27c` 的独立工作树使用 Python 3.12 和同一提交已安装的依赖，导入该工作树的源码。新工作树第一次缺少 vec1 本机库，按仓库脚本构建后再跑。首次可运行的第一组中有 5 个本机 HTTP 用例遇到 502、非 JSON 响应或超时。测试进程排除回环地址的代理后，未改断言重跑第一组全部通过。该对照未证明生产网络存在问题。以下命令供已按项目说明安装依赖的环境复验，环境变量只在子 shell 内有效。

```sh
(
  set -eu
  export NO_PROXY='127.0.0.1,localhost,::1'
  export no_proxy="$NO_PROXY"
  export PYTHONPATH="$PWD/src:$PWD/packages/yuki-agent-connector/src"
  python scripts/build_vec1.py
  mkdir -p test-results/phase2-baseline
  python -m pytest -q --junitxml=test-results/phase2-baseline/baseline.xml \
  tests/integration/test_native_social_delivery.py::test_confirmed_prefix_does_not_dispatch_missing_tail_on_recovery \
  tests/integration/test_automation_delivery_history.py::test_split_parent_is_not_an_extra_sent_part \
  tests/integration/test_sequence_receipt_lookup_e2e.py \
  tests/integration/test_send_part_receipts.py \
  tests/integration/test_client_continuation.py \
  tests/integration/test_group_work_attribution_e2e.py::test_mixed_quote_during_all_wait \
  tests/integration/test_work_ready_order_e2e.py \
  tests/integration/test_work_turn_yield_e2e.py \
  tests/integration/test_work_interrupted_send_order_e2e.py \
  tests/integration/test_watchdog_capacity_incident_e2e.py
  python -m pytest -q --junitxml=test-results/phase2-baseline/review.xml \
  tests/integration/test_work_move_delivery_e2e.py \
  tests/integration/test_proactive_route_recovery.py \
  tests/integration/test_notification_expired_recovery.py \
  tests/integration/test_work_receipt_wait_e2e.py \
  tests/integration/test_subagent_completion_prompt_delivery.py \
  tests/integration/test_delegation_parallel_requests.py::test_w8_unknown_or_failed_answers_leave_the_request_pending \
  tests/integration/test_delegation_ownership_e2e.py::test_reused_request_number_is_new_work \
  tests/integration/test_external_agent_delegation.py::test_f19_desktop_answer_settles_directly_once_and_yuki_cannot_answer_again \
  tests/integration/test_acp_lost_turn_e2e.py::test_a_provisional_loss_keeps_the_real_result
)
```

| 执行 | 结果 | 本机用时 | 证据 |
| --- | --- | ---: | --- |
| 分段与回执、跨端冷启、群聊归属、调度让位和看门狗 | 64 通过，0 跳过 | 40.94 秒 | `test-results/phase2-baseline/baseline.xml` |
| 移动、主动与插件通知、等待、子结果、委派与审批 | 41 通过，0 跳过 | 23.41 秒 | `test-results/phase2-baseline/review.xml` |

共 105 个既有用例。两次成功运行分别有 1 和 17 条警告，涉及 SQLAlchemy 表间循环依赖、表达式索引反射及 Python 日期时间适配弃用。计时不作运行时门槛。原测试另留 `test-results/sequence-receipts/`、`test-results/work-group-attribution/`、`test-results/work-turn-yield/`、`test-results/acp-lost-turn-e2e.json` 等产物。服务端这两组测试不含新增场景、真实外部投递、付费模型或生产故障注入。Desktop 现有对照单列如下。

### Desktop 复跑与反例

在 Desktop `729f5d6` 工作树，测试环境指向同一份 Yuki `4adcc27c` 和上述 Python 环境。先通过 `npm run check:contract` 与 `node build-tools/check-backend-contract.mjs`。当前固定来源仍为 `ccf270fd`，分别导出个人、管理 OpenAPI 与现有快照逐字节相符。未修改合同或提交号。Electron 构建和类型检查通过。下列命令在 Desktop 根目录执行，使用本机已有依赖、隔离的测试后端与独立输出目录。

```sh
(
  set -eu
  : "${YUKI_BACKEND_TEST_ROOT:?}" "${YUKI_BACKEND_TEST_PYTHON:?}"
  export YUKI_BACKEND_TEST_ROOT YUKI_BACKEND_TEST_PYTHON
  export NO_PROXY='127.0.0.1,localhost,::1'
  export no_proxy="$NO_PROXY"
  npm run check:contract
  node build-tools/check-backend-contract.mjs
  export YUKI_E2E_OUTPUT="$PWD/.cache/phase2-baseline/electron"
  npm run test:e2e -- tests/e2e/connection-recovery.spec.ts
  export YUKI_E2E_OUTPUT="$PWD/.cache/phase2-baseline/renderer"
  node node_modules/@playwright/test/cli.js test tests/e2e/delegations.spec.ts \
    tests/e2e/native-request.spec.ts tests/e2e/agent-shares.spec.ts tests/e2e/computer-access.spec.ts
)
```

| 基线范围 | 本机结果 | Desktop 工作树下的产物 |
| --- | --- | --- |
| 两个独立 Electron 实例、真实测试服务，30 秒断流、历史追上消息、同一工作两端提交 | 3 通过，0 跳过，56.7 秒 | `.cache/phase2-baseline/electron/report.json` 和各场景 trace |
| 共享授权 11、电脑访问 14、委派 15、原生请求 5，真实渲染页面配合模拟回执 | 45 通过，0 跳过，57.0 秒 | `.cache/phase2-baseline/renderer/report.json`、截图和记录。此机第二条测试命令另指定 `-c .cache/phase2-baseline/renderer.config.ts` 选择已安装的 Chromium 通道 |
| D4 新反例，工作持有人和资源主各一次 | 两例按预期失败，均在待办仍存在时显示提交成功 | `.cache/phase2-baseline/unknown/` 中各有 observed.json、screen.png 和 trace.zip |

**D4 复现。** 用现有 delegations 和 agent-shares 两个渲染夹具，保留原请求待决。分别替换模拟的 nativeAnswer 和 agentShare 回答返回值，按[现有响应结构](../../../src/yuki/client_api/responses.py)返回成功封装、原权限请求号、回答操作号和 `status=unknown`。工作端保留 work_id、replay=false，资源主保留 error=null。分别点击一次允许。实际显示「回答已交給 Claude Code。」及「已回覆。」，同时原待办仍在。目标断言是没有成功提示且能看见未确认事实。此处只证明渲染分支的行为，未向真实设备发审批。工作树保留了本次诊断脚本，可按下面的命令重放。Yuki 工作树的 `test-results/phase2-baseline/desktop-D4-repro.zip` 另存两例脚本、运行说明、截图、回执与已有用例的同号调用记录。该本地测试产物不随源码提交。实现时把反例收进正式 E2E 夹具并覆盖重连、同一操作及权限边界。

```sh
YUKI_E2E_OUTPUT="$PWD/.cache/phase2-baseline/unknown" \
  node node_modules/@playwright/test/cli.js test -c .cache/phase2-baseline/probe.config.ts
```

另外，既有 delegations 用例的 `uncertain-answer.json` 确认单击后同一请求号被调用两次。它证明桌面端把再提交当作读回，不证明原生端执行了两次。现有基线通过不代表 D1–D5、X1 或四组版本组合验收完成。
