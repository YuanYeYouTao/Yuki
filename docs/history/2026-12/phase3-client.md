# 第三阶段 · 从提交提示到用户看见结果

服务端 `333d603a`、Desktop `185da1b7`。本附件规划 [#911 与现场补充](https://github.com/YuanYeYouTao/Yuki/issues/911#issuecomment-8160419086)、[#979](https://github.com/YuanYeYouTao/Yuki/issues/979) 和已关 [Desktop #128](https://github.com/Institute-of-Agent-Life/Yuki-Desktop/issues/128) 的回归。下文验收均待执行。[第一阶段](Yuki-响应时间第一阶段-2026-12-28.md)已提前过滤隐藏卡片，[第二阶段](Yuki-第二阶段-实施复审与复验-2026-12-29.md)已细分回执提示。保留两项收益。

## 1. 先按触发源减少工作

12 月 29 日 13:30–14:00 UTC 的 3,573 次客户端访问中，会话事件 1,156、Yuki 状态 1,113、当前人物 1,073、工作详情 1。先复现前三类的实际触发者。同期没看到前一阶段高频的三类授权请求，需控制设置页是否打开及两端版本。仅凭 URL 次数无法归因到 SSE。按[个人客户端合同](../../architecture/client-api.md#快照事件与提示)和[提交约束](../../architecture/development-contract.md#6-sqlite-与诊断)逐层复核。

| 调用处 | 当前证据及先做的改动 | 保留的条件 |
| --- | --- | --- |
| [提交](../../../src/yuki/persistence/database.py) → [提示](../../../src/yuki/persistence/commit_hints.py) | 活动按会话唤醒。提交和连接器目录变更会定向累加回执范围，随后仍全量唤醒。先从原写入方列出每次提交真正改变的投影，沿现有会话、人物与订阅关系缩小已知变化的范围，分别量遍历和实际唤醒。 | 回执范围只说明其中一种影响。同一事务还可改消息、入口、审批或可见性。合并同一对象的重复读取时保留全部变化范围。关系新增、撤权、资料目录或缺乏范围证据时保留必要复核。无订阅者也不可改变其他消费者依赖的代次。 |
| [流与快照](../../../src/yuki/client_api/views.py#L382-L461) | 同一完整 ClientPrincipal 的流共享读取。当前快照相同仍发通用 refresh，多个集合同时减少还可能反复发同一 sync。按同一次快照合并重复通知。比较去掉确定无用的重读与保留旧端提示两条路径。 | 不跨设备或入口共享获权资料。新连现读，首读中新增入口的首次活动、读取中到达的下一次变化、同批 receipts 与消息均要到达。根退出活动列表时仍通知。小快照相等不能排除子任务、事件关联和管理资料变化。 |
| [Desktop 主进程](https://github.com/Institute-of-Agent-Life/Yuki-Desktop/blob/185da1b7dd20bfa929408375512a6c2178b980a5/src/main/connections.ts#L1450-L1502) → [会话](https://github.com/Institute-of-Agent-Life/Yuki-Desktop/blob/185da1b7dd20bfa929408375512a6c2178b980a5/src/renderer/views/Conversation.tsx#L492-L605) → [查询](https://github.com/Institute-of-Agent-Life/Yuki-Desktop/blob/185da1b7dd20bfa929408375512a6c2178b980a5/src/renderer/queries/refresh.ts) | 分开初连、重连、流中替换快照、普通提示、本机 connector 和本地命令。核对每种提示会触发的待决命令查证、查询组及组件。能定位时复用已有精确查询键和在途合并，删除重复整组失效。 | 旧读先发后返时仍补取新事实。卡片和详情可共享同一笔完整读取。保留配对、设置、记忆、自动化、能力、引用、附件、上传和跨端原回执更新。读 [Yuki 状态](../../../src/yuki/client_api/views.py#L110-L163)还依赖近期失败、活动和电脑环境，不能仅从根任务列表推算。 |
| [授权界面](https://github.com/Institute-of-Agent-Life/Yuki-Desktop/blob/185da1b7dd20bfa929408375512a6c2178b980a5/src/renderer/views/Grants.tsx)与[回执解析](https://github.com/Institute-of-Agent-Life/Yuki-Desktop/blob/185da1b7dd20bfa929408375512a6c2178b980a5/src/shared/sync.ts) | API 22 已按 receipts 的 delivery、approvals、agent-shares、computer-access 分区复查。仅让实际相关的页面重读。机主与被授权人的目录取自[有效授权](../../../src/yuki/external_agents/repository.py#L1608-L1635)。 | 旧服务仍有通用 refresh。同步修正个人 API 文档中机主审批只靠 refresh 的旧说法。目录变化、人员名称变更和电脑控制状态影响范围不同。新提示只传失效依据，审批及回执仍按权限查询。 |
| [电脑控制](../../../src/yuki/client_api/computer.py#L359-L428)及[外部委派维护](../../../src/yuki/external_agents/service.py#L1958-L1985) | 前者也订阅提交，后者按全局 generation 识别需要重新核查的原操作。收窄 SSE 广播时单独保留这两条调用链。 | 设备离线只反映连接状态。控制资格实际撤销时才按原授权关闭失权画面、以原租约键归还控制权。保留扫描期间新提交的后续核对。禁止将“没有人看聊天页”用作停掉维护的依据。 |

**规模对照。** 固定一次真实变更，分别增大无关人物、同一设备流数、不同设备、已结束历史和活动根数。向 A 条相关流送达至少需 A 次分发，目标是定向路径的唤醒与实际相关流相称，同一凭据同一轮按需共享读。若仍遍历所有订阅者，即使 GET 减少也要单报遍历量。全局变更、首次快照和必需的权限重查另计。保留进程内可丢的提示语义，不增加持久通知账本、全库版本、固定防抖或定时轮询。

## 2. 聊天卡片、历史与本地查找

1. **卡片。** 从[事件页](../../../src/yuki/client_api/views.py#L204-L260)已有读快照及[事件与工作关联](../../../src/yuki/client_api/works.py#L232-L298)提取可见工作。保留按内部事件关联的原触发、确认投递、效果关联、临时回答排除、当前 ACL 和有序 `work_ids`。仅排除隐式承载的展示卡，未知 admission 保持原语义。当前 [Conversation](https://github.com/Institute-of-Agent-Life/Yuki-Desktop/blob/185da1b7dd20bfa929408375512a6c2178b980a5/src/renderer/views/Conversation.tsx#L180-L202) 去重后仍由 [ConversationWork](https://github.com/Institute-of-Agent-Life/Yuki-Desktop/blob/185da1b7dd20bfa929408375512a6c2178b980a5/src/renderer/views/Works.tsx#L1019-L1091) 按条取完整详情。优先试随页按工作 ID 归并最小摘要，比较按页批量取摘要的请求和字节。一次组装标题、状态、待答问题和版本等卡片实际使用的信息。摘要不能写作完整详情。展开或操作确需详情时再读，回答、停止观察与取消沿用原对象、现权和版本检查。
2. **边界。** E 条事件、L 个真实关联、V 个不同可见工作，遍历事件和输出引用至少需处理 E + L 项，应用层目标一次归并，摘要按 V 去重。两端均支持新合同时，隐藏项额外详情 GET 为零，首屏取摘要的往返随实际页批次变化，不逐卡增加。另量 SQL 计划、临时排序、关系扇出、摘要大小和组件挂载。旧端缺投影与服务明确返回空集合分开处理。保留工作列表、直达详情及跨页重复引用的原始关系。
3. **长历史。** [历史读取](https://github.com/Institute-of-Agent-Life/Yuki-Desktop/blob/185da1b7dd20bfa929408375512a6c2178b980a5/src/renderer/queries/history.ts)会从最新页或指定锚点回读到已加载下界。先删与该范围无关的失效。只有能证明已加载部分仍可见且未变时，才沿事件游标补增量。旧消息关联的工作可以在事件编号、正文版本不变时结束或重开，需独立复核。编辑、遗忘、撤回、入口变化、代次或跨页版本冲突时按原获权范围重读。固定末尾增量，比较加载页数增长时的请求、合并排序、内存与滚动位置。
4. **本地查找。** [命令面板](https://github.com/Institute-of-Agent-Life/Yuki-Desktop/blob/185da1b7dd20bfa929408375512a6c2178b980a5/src/renderer/components/CommandPalette.tsx#L30-L89)打开时订阅缓存，同实例更新可能重建[已载入候选](https://github.com/Institute-of-Agent-Life/Yuki-Desktop/blob/185da1b7dd20bfa929408375512a6c2178b980a5/src/renderer/state/loaded.ts)。先排除不影响候选的事件，按实际数据变更复用现有候选和文本转换。[聊天过滤](https://github.com/Institute-of-Agent-Life/Yuki-Desktop/blob/185da1b7dd20bfa929408375512a6c2178b980a5/src/renderer/views/Conversation.tsx#L1099-L1108)随输入重新计算，单独测字符处理、匹配项构造及 DOM 更新。比较无匹配与全匹配、连续输入与删改、语言切换。任意子串查找仍可能遍历全部可见文本，显示成本至少随实际输出增长。保持原排序、去重、文件版本、私聊权限与跳转位置，输入本身不发请求、不读新页、不购入搜索服务。
5. **卡片与命令面板交叉验证。** [Desktop 的 Home](https://github.com/Institute-of-Agent-Life/Yuki-Desktop/blob/185da1b7dd20bfa929408375512a6c2178b980a5/src/main/connections.ts#L1188)只读活动根。[候选装配](https://github.com/Institute-of-Agent-Life/Yuki-Desktop/blob/185da1b7dd20bfa929408375512a6c2178b980a5/src/renderer/state/loaded.ts#L93-L173)从事件取消息和消息附件，从已缓存的工作详情、列表、Home 与委派取工作及结果附件。删掉逐卡 GET 后，仅在旧聊天页出现的终态工作和结果文件可能消失。先按 C07、C10 记录原版真正可检索的范围，随页或按批复用其已授权最小字段，区分消息附件、工作结果附件与文件页的来源。保留工作 ID、展示文字、时间和可定位的文件版本，按当前关联和权限淘汰过期候选。禁止为检索补逐卡 GET、把摘要写进完整详情缓存或让原本不可见的文件进入候选。

## 3. 先列失败，再扩展端到端用例

用同一合成数据和到达顺序在原版留样。每项先记下错误表现、现有正确行为和可观察结果，再改实现。注入断连、阻塞或乱序需记录发生点。用另外一位合成人物同时私聊，把刷新压力与首确认轨迹交给 #983、#985 对照。

| 编号 | 施加变化或故障 | 对照事实 |
| --- | --- | --- |
| C01 | 无行变化、独立计量、无关活动、同一会话首次活动与跨人物真实提交 | 拆开未触发、唤醒但未读、读后无帧、发帧后未重拉。相关首次活动和实质变更可见。 |
| C02 | 同设备多流、同人不同设备、不同入口、读中提交、新流并入、连续同项变更 | 每流获当前授权结果，无旧快照倒灌。设备间不借用身份。 |
| C03 | 外层回滚、内层 savepoint 释放、物理提交后取消、末条提示溢出、重启或关停 | 只有真实根提交释放 writer 后通知。断流重连重新 sync，未发提示的提交仍可查。保留在途 HTTP 结算。 |
| C04 | 新消息与回执同批、多个根退出、子委派审批及迟到效果、父子同时结束、工作移动 | 根从活动集合移除，旧消息详情、步骤和原投递更新，原位置与当前位置可区分。 |
| C05 | 设置页开关、配对码变更、候选人改名、连接器目录或在线状态改变、共享授权和电脑授权分别撤销 | 新旧端更新所需资料，跨人权限不互授。核对机主审批、委派方业务提问与同号查证，未批准不呈现为批准。 |
| C06 | 同人合并、账号转移、设备撤销、超管撤权、原生连接替换和维护扫描中提交 | 旧端失权后不再显示私有资料，画面与租约按原授权结算。原操作不漏核或重派。 |
| C07 | 冷缓存只进聊天页，不开工作列表和文件页。混合隐藏、带结果附件的显式终态、未知 admission、同工作跨页引用、临时回答、仅有未确认投递 | 与原授权事件逐项对齐。隐藏项不额外查，显式卡不丢不重复。未确认投递不产生送达关联。保留候选清单供 C10 对照。 |
| C08 | 加载多张可见卡后只更新一项，旧详情较晚返回，子项原 ID 重开，展开、补充、取消与撤权交错 | 只刷新实际受影响数据，摘要不遮盖详情。过期版本不能越权动作，旧响应不回填失效数据。 |
| C09 | 第一页读取中首发、连续追加、翻旧页期间编辑、撤回或重置、引用跳转和重连 | 对照同一获权快照的 ID 顺序、正文、卡片、可见范围与锚点。无丢页、重复或旧私有内容复现。 |
| C10 | 从 C07 搜终态工作与仅见于其结果的文件，分别从冷缓存重新进入后[选中跳转](https://github.com/Institute-of-Agent-Life/Yuki-Desktop/blob/185da1b7dd20bfa929408375512a6c2178b980a5/src/renderer/views/Conversation.tsx#L1140-L1164)。再测无关更新、版本变化、删除、切换 Yuki 和撤权 | 逐项比对候选、工作 ID、原文件版本与跳转。撤权后不残留或打开失效候选。无关更新不全量重建，同步后已不可见的入口不能被旧页带回。 |
| C11 | 长会话内输入法组合、删改、大小写、空查询，叠加后台提示与滚动 | 聊天结果、待发送项、选择和输入焦点正确。分别记录开面板、键入到绘制、长帧及输入引起的请求。 |
| C12 | 服务端与 Desktop 新旧交叉、旧字段缺失、明确空投影、提示范围缺失，双端并发查看 | 新能力按实际合同使用，旧端原路可用。查询不复制本地发送队列、不重放原动作。 |
| C13 | [Python SDK 两种 watch](../../../src/yuki/client_sdk/client.py#L382-L464)并存。旧事件关联的工作结束再重开，另测无新消息仅回执、ACP 会话切换、断线和回前台 | 普通 watch 随 sync、conversation、work、activity 刷新 Home，忽略单独的 refresh 和 receipts。入口、代次、版本及末事件未变时会复用旧事件页，不能据此认定卡片已更新。指定消息 watch 仅随 sync、delivery 回执或已关联工作变化查原件。分列实际读取与可见结果，保留原设备、会话授权及未结算请求。 |
| C14 | 与 R02 共用前台输入。一组固定后台 HTTP 请求形状与到达时序，另一组复现相同 Desktop 操作，由各版本实际发出请求。各测空闲、单项更新、批量刷新、多人多端 | 前者量相同压力下服务端开销，后者量客户端实际减量和整轮收益。分列唤醒、首屏与交互、并行私聊、完整交付和慢例。 |

## 4. 复跑与交付

- 服务端从 [共享快照](../../../tests/integration/test_sse_shared_snapshot_e2e.py)、[关停](../../../tests/integration/test_sse_shutdown_e2e.py)、[卡片](../../../tests/integration/test_chat_refresh_cost_e2e.py)、[消息回执](../../../tests/integration/test_phase2_client_receipts.py)、[重连](../../../tests/integration/test_client_continuation.py)、[共享授权](../../../tests/integration/test_shared_local_agent_e2e.py)及[外部委派维护](../../../tests/integration/test_external_retire_e2e.py)延伸。用实际 SQLite、Client API 和 SSE，保留事务边界、查询计划、扫描量、服务端及客户端时间线。
- Desktop 依[开发说明](https://github.com/Institute-of-Agent-Life/Yuki-Desktop/blob/185da1b7dd20bfa929408375512a6c2178b980a5/docs/development.md)选择隔离后端和 Python。[渲染夹具](https://github.com/Institute-of-Agent-Life/Yuki-Desktop/blob/185da1b7dd20bfa929408375512a6c2178b980a5/tests/e2e/chat-refresh.spec.ts)验证旧提示和乱序，另以真实 Electron 加真实服务验证 IPC、HTTP 和最终画面。优先扩展 [历史首读](https://github.com/Institute-of-Agent-Life/Yuki-Desktop/blob/185da1b7dd20bfa929408375512a6c2178b980a5/tests/e2e/first-history-refresh.spec.ts)、[工作乱序](https://github.com/Institute-of-Agent-Life/Yuki-Desktop/blob/185da1b7dd20bfa929408375512a6c2178b980a5/tests/e2e/work-refresh-order.spec.ts)、[迟到回执](https://github.com/Institute-of-Agent-Life/Yuki-Desktop/blob/185da1b7dd20bfa929408375512a6c2178b980a5/tests/e2e/work-late-receipt.spec.ts)、[本地查找](https://github.com/Institute-of-Agent-Life/Yuki-Desktop/blob/185da1b7dd20bfa929408375512a6c2178b980a5/tests/e2e/search-open-perf.spec.ts)、[命令面板](https://github.com/Institute-of-Agent-Life/Yuki-Desktop/blob/185da1b7dd20bfa929408375512a6c2178b980a5/tests/e2e/palette.spec.ts)和[双端送达](https://github.com/Institute-of-Agent-Life/Yuki-Desktop/blob/185da1b7dd20bfa929408375512a6c2178b980a5/tests/e2e/message-receipts.spec.ts)。保留可复跑输入、两端提交与合同版本、每场景脱敏帧和请求清单、查询失效及渲染次数、关键截图、耗时分布和反例。用合成场景编号与输入序号关联各自时钟下的服务端、IPC 和绘制记录，另在发起端量从动作到可交互的总时长。分开标注夹具、实机及线上数据。
- 合同变更随服务端更新[响应模型](../../../src/yuki/client_api/responses.py)、[版本](../../../src/yuki/client_api/version.py)、SDK 和现行说明。Desktop 用同一可取得的后端提交导出个人及管理 OpenAPI，更新 `contracts/source.json` 的来源和摘要，运行 `npm run generate:contract`、`npm run check:contract` 及[后端对照](https://github.com/Institute-of-Agent-Life/Yuki-Desktop/blob/185da1b7dd20bfa929408375512a6c2178b980a5/build-tools/check-backend-contract.mjs)。另查手写的 SSE、IPC 和缓存消费。保持连接器协议独立。跨仓改动分别提 PR、互链，联合复验后再结案。回退保留本地队列与服务器新回执。
