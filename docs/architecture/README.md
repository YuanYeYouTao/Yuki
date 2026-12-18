# 架构文档入口

开发先读[共同开发约束](development-contract.md)，再读涉及模块。下表是现行源码合同；发现源码不符合合同，记录具体缺口，不把历史设计或验收结论当成现行实现。

本入口跟随当前源码：迁移 head 为 `0179`，Plugin API 为 `9.0`，个人 Client API revision 为 `18`；Main 工具声明以当前完整 manifest 为准。4.1 发行范围见 [4.1.0 发布说明与全部 PR](../releases/v4.1.0.md) 和 [升级指南](../upgrade-4.1.0.md)，上一版见 [4.0.2 发布说明](../releases/v4.0.2.md) 与 [4.0.2 升级指南](../upgrade-4.0.2.md)。两套完整评测见 [benchmark 报告](../benchmarks/2026-10-20-yuki-flash-1017/README.md)，前一发行见 [3.9.0 发布说明](../releases/v3.9.0.md) 与[升级指南](../upgrade-3.9.0.md)。

| 现行文档 | 范围 |
| --- | --- |
| [开发约束](development-contract.md) | 删除优先、身份/授权、恢复、事务和交付原则 |
| [Canonical runtime](canonical-runtime.md) | Yuki、Person、Space、Presence、Conversation 与网关 |
| [平台适配与升级](platform-adapters.md) | 公共领域、原生传输、新平台入口与既有数据迁移 |
| [飞书与 Lark 接入](../operations/feishu.zh-CN.md) | 企业自建应用、长连接、群消息权限与媒体 |
| [个人客户端 API](client-api.md) | 设备身份、消息、Work 接续、SSE、文件与参考客户端 |
| [主 Agent](main-agent-runtime.md) | 统一循环、Work 控制、恢复、预算和交付 |
| [Tool Kernel](tool-kernel.md) | 固定完整清单、目录与执行授权 |
| [模型供应商与协议](model-providers.md) | 显式 Profile、结构化模式、思考、方言和私有续跑状态 |
| [Provider 输出](provider-output-boundary.md) | 思考、正文、真实工具调用与显式发送 |
| [持久工作者](persistent-subagents.md) | 子任务生命周期、Main 完整能力、真实来源恢复与根预算 |
| [工具结果](tool-results.md) | 结果预算、共享 artifact、媒体和证据 |
| [聊天记录读取](chat-history.md) | 共享 ID 页、字面搜索、原回执锚点与离线索引升级 |
| [会话 Compact](conversation-compact.md) | 独立整理触发值、Profile 硬容量、公共检查点、私有执行尾部与已付恢复 |
| [聊天媒体](chat-media-workspace.md) | 附件索引、缓存、工作区提升与发送 |
| [Memory](memory-v2.md) | 独立事实、证据、读取和写入权限 |
| [记忆变更](memory-change.md) | 按 fact ID 的日常修改和原回执 |
| [Self Reflection](self-reflection.md) | 本批新证据创建SELF、工具回执、周期预算与原批次恢复 |
| [语义参与宿主](semantic-participation.md) | 普通持续接话、SELF 自主行动、Jev 与真实反馈 |
| [自主参与模型](autonomous-participation-model.md) | 连续状态、回执与机会参数 |
| [管理控制面](control-plane-foundation.md) | 管理主体、装配、原回执与领域服务 |
| [管理 API](admin-api.md) | Bearer operator、管理 CLI、原回执与领域服务 |
| [执行过程](execution-trace.md) | 实际模型请求、工具、消息与投递的限期查询 |
| [插件架构](../plugin-development/architecture.md) | Plugin API 9.0、Host、SDK 与隔离插件会话 |
| [持久环境](../operations/persistent-environment.zh-CN.md) | 工作区、终端、Manager 与交付 |
| [桌面电脑与有头环境](../operations/desktop-computer.zh-CN.md) | 可选有头镜像、VNC、控制租约与本机原生 Agent |
| [本机连接器](../operations/local-agent-connector.zh-CN.md) | 电脑连接器、Codex/Claude/ACP 委派与权限范围 |
| [独立原生搜索](../deepseek-search-bridge.md) | 独立搜索连接、三种原生协议、网页提取与升级 |

## 任务书与日期记录

以下任务书、审查和实施记录按当时基线保留，用于追查历史事实，不是新的开发规则。合并与上线状态以 git 和部署记录为准，这里不记。不要从旧报告恢复退役入口、经验阈值或迁移编号。

### 2026-12

- [12-17 #898 已执行的插话转交后不再重做](experiments/foreground-exec-898-2026-12-17/README.md)：插话开放时发起的发送和写操作在回执上记下插话 ID 与原参数，转给新根时按读取范围展示原执行；14 个情形的非幂等计数器 E2E：基线有 7 个情形重做；本分支每条请求只写一次，两条同文请求和明确的“再做一次”各写两次。
- [12-17 Agent OS C 组：共享专用实例、跨 Work 选页与最小通信](experiments/agent-os-2026-12-17/c/README.md)：群内按成员共享专用隔离实例（迁移 0179、Client API 18、连接器 0.10.9）的协议替身 E2E、真实容器边界证据，`get_environment` 只读列出标签页的真实 Chrome 对照，以及兄弟子项通信三方案的离线计数（不接入）。
- [12-17 Agent OS A 组：等待有真实对象、插话与公平性、Agent JIT](experiments/agent-os-2026-12-17/a/README.md)（#844 #891 #862 #860）：委派卡写明能否等到下一份结果；本人电脑命令首个结果带回前几秒输出；答插话不带 `reply_to` 会在工作结束后另行处理；同会话 B 的结果等 A 整个激活；轨迹提炼相对保存脚本无增量，保留简法。
- [12-17 B 组：跨 Work 判断、唤醒首请求费用与验证基础](experiments/agent-os-2026-12-17/b/README.md)：用 12-16 账本校准的离线缓存模拟，比较按页对齐回执窗口等布局（未改生产装配，Gemini 侧待实测）；#863 分叉配对盲测与判分（真实模型结论留白）；#894 后台子执行 trace 关联与压缩派发旧图失效两条 E2E。
- [12-16 多 Work 前缀缓存与滑动窗口实测](Yuki-多Work前缀缓存与滑动窗口实测-2026-12-16.md)记录 Terra 的 64 路回访、消息边界和 22 次唤醒的四组装配对照。满窗后 335/352 条已结算回执原样保留，分批方案没有多读到缓存。附[459 次请求的离线复算](experiments/work-prefix-2026-12-16/)。
  - [12-17 多 Work 唤醒的前缀复用与事实一致性](Yuki-多Work唤醒上下文装配任务书-2026-12-17.md)记录闲聊与私有材料的插入选择、滑窗退场、公共压缩和多协议离线验证。附[DeepSeek Flash 唤醒首请求实测](experiments/work-fork-2026-12-17/deepseek/README.md)。
- [12-15 Work 唤醒首请求缓存布局实验](Yuki-Work唤醒首请求缓存布局实验-2026-12-15.md)离线重放五个子项错峰交回与两个根交替，对照四种装配和证据排序、只带变化项、删重复投影，当时结论是保留原路径；`start_subtask` 回执不再永久未决，工作材料改用 `unfinished_subtask_ids` 列出未结束子项，并与旧版、只改启动状态两版对照。附[E2E](../../tests/integration/test_work_wake_cache_layout_e2e.py)。
- [12-15 Agent 操作系统与自主接续总任务书](Yuki-Agent操作系统与自主接续任务书-2026-12-15.md)划分模型决定与运行时职责，列出外部委派、等待、上下文与验收的交接范围。附[执行记录](experiments/agent-os-2026-12-15/README.md)。
- [12-14 群聊与私聊 Work 生命周期及成果接续任务书](Yuki-群聊与私聊Work生命周期及成果接续任务书-2026-12-14.md)区分唤醒、整条交回与本人私聊定向补充，附[故障对照](Yuki-群聊实测与Work任务书复审-2026-12-14.md)和[实施复审](Yuki-Work交接与接续实施复审-2026-12-14.md)。
- [12-14 私有前缀复用如何改变全文与按需回查的成本排序](Yuki-私有前缀复用与按需回查的成本反转-2026-12-14.md)为研究手稿，附按原始用量复算的[价格敏感性分析](experiments/work-retrieval-2026-12-14/sensitivity.py)。
- [12-14 Work 缓存与检索交叉实验及文献对照](Yuki-Work缓存与检索的交叉实验及文献对照-2026-12-14.md)汇总三轮 API 用量、前沿论文、预测与反例，附[离线复算](experiments/work-retrieval-2026-12-14/replay.py)。
- [12-14 两万固定输入下的跨模型实验](Yuki-两万固定输入下的Work上下文实验与前沿研究-2026-12-14.md)比较多项工作交错、长任务折叠、原件检索及消息边界，附[逐次记录与复算](experiments/work-frontier-2026-12-14/replay.py)。
- [12-14 Work 自主管理上下文与成本实验](Yuki-Work自主管理上下文与成本实验-2026-12-14.md)核对首轮写入、主动整理、按条回查和换任务后的缓存，附[逐次记录与复算](experiments/work-context-2026-12-14/replay.py)。
- [12-13 SnowLuma 生命周期管理任务书](Yuki-SnowLuma生命周期管理任务书-2026-12-13.md)覆盖 QQ relaunch subreaper 单进程监管、只读运行时卷、容器健康与 OneBot 在线投影、独立启停恢复、内存与安全定期重启及断线重连补拉去重。
- [12-13 插话归属与任务接续实施复审](Yuki-插话归属与任务接续实施复审-2026-12-13.md)记录两轮回放暴露的反例、复验入口和线上观察边界。
- [12-13 插话归属与任务接续修复任务书](Yuki-插话归属与任务接续修复任务书-2026-12-13.md)基于 #829 上线后的实际行为，复查分条答复、定时等待、转交、调度和重复工具开销。

- [12-12 多任务归属重写实施复审](Yuki-多任务归属重写实施复审-2026-12-12.md)记录本轮源码和离线验证、迁移回退边界及尚未验证的生产假设。
- [12-12 多任务归属与多 Agent 协作重写任务书](Yuki-多任务归属与多Agent协作重写任务书-2026-12-12.md)从首批执行归属和升级恢复开始，分八个施工包处理插话、独立目标、等待、多委派、群聊执行、个人移动和成本。第二版含 33 组验收场景。
- [12-12 任务归属重写纵横复审](Yuki-任务归属重写纵横复审-2026-12-12.md)用 48 个场景核对接纳、原生与外部子 Agent、改父、交还、换链和 ACP。区分改动前的故障与目标行为。
- [12-05 事件呈现纯函数化任务书](Yuki-事件呈现纯函数化任务书-2026-12-05.md)：事件文字只由自身不可变事实决定，本轮资料走 `current_inputs` 尾部，删除 `model_context_selections`（迁移 0171）；§6 为真实 Gemini 跨轮缓存实验。
- [12-02 出站消息统一投影任务书](Yuki-出站消息统一投影任务书-2026-12-02.md)：Yuki 自己发出的消息曾改为 user 侧聊天事件（迁移 0169）；Gemini 因此把整段历史并成一个 user Content，跨轮缓存归零，迁移 0170 改回 assistant（§9）。
- [12-02 执行压缩反复触发修复任务书](Yuki-执行压缩反复触发修复任务书-2026-12-02.md)：请求带原生 continuation 时也允许公共压缩，删除两处排除条件和轮中采用后的整份重提交。
- [12-02 Work 唤醒公共前缀重组任务书](Yuki-Work唤醒公共前缀重组任务书-2026-12-02.md)：已配对的 Work 唤醒直接走 `rebase_business`（方案 D），从当前公共组合开始；§13 为实施记录。
- [12-01 ACP 本机 Agent 扫描与 Antigravity 接入任务书](Yuki-ACP本机Agent扫描与Antigravity接入任务书-2026-12-01.md)：连接器内置常用 ACP Agent 清单与统一查找、只握手的 ACP 诊断、SDK 1.1.0；ACP v2 不做的理由与启动条件见 §7。

### 2026-11

- [11-23 沙箱代理与环境配置任务书](Yuki-沙箱代理与环境配置任务书-2026-11-23.md)：#509 只放行配置的代理端点、分开报告保存值与实际值、在沙箱内分段检测；#524 逐项核对。
- [11-23 Work 续跑剩余问题任务书](Yuki-Work续跑剩余问题任务书-2026-11-23.md)：#646，没有原生 continuation 的已配对唤醒追加原链，删除 `exact_recovery`；长等待缓存过期补测后维持现状。
- [11-23 订阅 OAuth 登录调研与任务书](Yuki-订阅OAuth登录任务书-2026-11-23.md)：#493，Sign in with ChatGPT 计划用量路线；只在执行处放行凭据所属 Person 本人的私聊请求。
- [11-23 长期在意与跨会话感知调研](Yuki-长期在意与跨会话感知调研-2026-11-23.md)：#541、#289；在意的事改为工作区 Markdown 清单，SELF 复用同一唤醒链并加默认关闭的定时唤醒（迁移 0168，现行合同见[语义参与](semantic-participation.md#定时唤醒与无群场景541)）。
- [11-23 模型 fallback 链调研与任务书](Yuki-模型fallback链任务书-2026-11-23.md)：用途级显式备用 Profile 链（[现行合同](model-providers.md#显式备用链)）；连接超时与回复中途断连（[现行合同](model-providers.md#传输超时与断连)）。
- 记忆分层：[架构书](Yuki-记忆分层架构书-2026-11-21.md)与 [P1 实施任务书](Yuki-记忆分层P1实施任务书-2026-11-21.md)（常驻段）；[P2 经历目录](Yuki-记忆分层P2经历目录任务书-2026-11-22.md)（#681，迁移 0163）；[P2.1 经历目录精简](Yuki-记忆分层P2.1经历目录精简任务书-2026-11-23.md)（迁移 0165，[现行合同](memory-v2.md#经历目录)）；[P3 提取收紧](Yuki-记忆分层P3提取收紧任务书-2026-11-22.md)（#682，`memory-v2-extraction-v8`，存量清理见[运维](../operations/memory-quality.md#提取收紧与当次任务指令清理)）；[P4 人物画像](Yuki-记忆分层P4人物画像任务书-2026-11-22.md)（#227，迁移 0164，[现行合同](memory-v2.md#人物画像)）；[记忆意图召回评估](Yuki-记忆意图召回评估-2026-11-22.md)（`search_memory` 查询侧字组与字段加权，迁移 0166）。
- [11-22 委派范围组合命令与工具说明任务书](Yuki-委派范围组合命令与工具说明任务书-2026-11-22.md)：#647、#648、D5；`start_subtask` 范围说明，`commands` 不含 `*` 时按 `&&`、`||`、`;` 逐段判断。
- [11-21 看门狗报告运行时异常失败 Work 任务书](Yuki-看门狗报告运行时异常失败Work任务书-2026-11-21.md)：#675，运行时异常让根 Work 进入 failed 时看门狗开 `work_failed:{work_id}:{revision}`。
- [11-21 超管放弃跨会话代与群 SELF 的 failed Work 任务书](Yuki-超管放弃跨会话代与群SELF的failed-Work任务书-2026-11-21.md)：#673，当前超管在本人私聊用 `manage_task cancel` 放弃范围外的 failed Work，原因码 `superuser_abandoned`。
- [11-20 failed Work 放弃恢复与协议存储持有者报告任务书](Yuki-failed-Work放弃恢复与协议存储持有者报告任务书-2026-11-20.md)：#666，failed Work 可 cancel，看门狗协议存储事实附持有最多的 failed Work。
- [11-20 看门狗与主动私聊任务书](Yuki-看门狗与主动私聊任务书-2026-11-20.md)：只读事实检查周期运行，新问题经超管的主动私聊只汇报（迁移 0160）。
- [11-20 委派原生完全访问任务书](Yuki-委派原生完全访问任务书-2026-11-20.md)：委派省略 `scope` 时由 Bot 填入完全访问，连接器映射到各原生完全访问模式。
- [11-20 委派权限卡并行处理与等待死锁任务书](Yuki-委派权限卡并行处理与等待死锁任务书-2026-11-20.md)：委派记录有父 Work 可回答的未答请求时 `wait(run)` 拒绝登记（`run_waiting_for_you`）。
- [11-20 #645 交还时未答原生请求结算任务书](Yuki-外部Agent交还时未答原生请求结算任务书-2026-11-20.md)：交还后无人可答的原生等待由交还以 deny 结算。
- [11-18 外部 Agent 委派与协作第二阶段任务书](Yuki-外部Agent委派与协作第二阶段任务书-2026-11-18.md)：外部 Agent 作为子 agent，`use_coding_agent`／`get_coding_agents` 并入子任务工具，委派时固定权限范围。
- [11-18 外部 Agent 操作事件化与防卡改造任务书](Yuki-外部Agent操作事件化与防卡改造任务书-2026-11-18.md)（[Codex 复审原文](Codex-事件化任务书独立复审原文.md)）：第一阶段防卡，派发不占住 Work。
- [11-15 Computer Use 任务书](Computer-Use任务书-2026-11-15.md)：computer 截图上限、scale、zoom、修饰键、按窗口的无障碍元素与连接器能力事实。
- [11-14 Yuki 自己的电脑任务书](Yuki自己的电脑任务书-2026-11-14.md)：整机快照与回滚、环境级与画面级自启动、闲置休眠。
- [11-09 统一 Computer Use 与 Browser Use 任务书](Yuki-统一ComputerUse与BrowserUse任务书-2026-11-09.md)：#588，同一组 `computer`／`browser` 工具操作 Yuki 环境与本人电脑，含连接器稳定性（阶段 0）。
- 11-07 QQ 私聊传文件事故引出的四份任务书：[普通执行连续性与插话接续](Yuki-普通执行连续性与插话接续任务书-2026-11-07.md)、[服务器文件传到本人电脑](Yuki-服务器文件传到本人电脑任务书-2026-11-07.md)、[Code Mode 评估与收敛](Yuki-CodeMode评估与收敛任务书-2026-11-07.md)、[文件膨胀、函数爆炸与工具面删减](Yuki-文件膨胀与函数爆炸删减任务书-2026-11-07.md)。Code Mode 已整体删除（#573），现行声明见 [Tool Kernel](tool-kernel.md)。
- [11-07 Mac 本地迁移与 ARM64 完整运行环境任务书](Yuki-Mac本地迁移与ARM64完整运行环境任务书-2026-11-07.md)：Mac 本地迁移、完整数据恢复、两端 Connector 与 AGM 分期。
- [11-03 电脑连接器与原生 Agent 管理收敛任务书](Yuki-电脑连接器与原生Agent管理收敛任务书-2026-11-03.md)：Codex/Claude/ACP 的安装来源、原生准备与诊断、配置删除、设备移除及旧链路收敛。
- [11-03 语义参与状态与消息延迟优化任务书](Yuki-语义参与状态与消息延迟优化任务书-2026-11-03.md)：checkpoint 单次校验、真实依赖窄查询、命令快路与 active-run 索引；[实施记录](../operations/participation-latency-implementation-20261103.md)。
- [11-01 任务完成与子 Agent 提示词整理任务书](Yuki-任务完成与子Agent提示词整理任务书-2026-11-01.md)：任务完成、等待与子 Agent 提示词的范围与源码对照。

### 2026-10

- [10-31 会话 Compact 统一换窗与复读修复任务书](Yuki-会话Compact统一换窗与复读修复任务书-2026-10-31.md)：复用现有公共／执行 compact，只修自动分流、未观察回执切点和执行目标。
- [10-31 工具结果交付与查询接口修复任务书](Yuki-工具结果交付与查询接口修复任务书-2026-10-31.md)：结果正文与续读、预算、读取参数、联系人／会话拆分等 14 项；[实施记录](../operations/tool-result-delivery-implementation-20261031.md)。
- [10-29 桌面端本机完整操作统一接入任务书](Yuki-桌面端本机完整操作统一接入任务书-2026-10-29.md)：本机通用 Shell、统一文件桥与可选 Codex/Claude 委托，T01–T14；[实施记录](../operations/local-device-full-access-implementation-20261029.md)。
- [10-28 消息身份与投递链路收敛任务书](Yuki-消息身份与投递链路收敛任务书-2026-10-28.md)：分开原信封、真实 native 引用和内部回执，删除空发送和平台列恢复，T13 补桌面富媒体；[实施记录](../operations/message-identity-delivery-implementation-20261028.md)、[续审记录](../operations/message-identity-delivery-audit-20261028.md)、[桌面审查](../operations/desktop-rich-media-audit-20261028.md)。
- [10-26 表情链路修复与延迟优化任务书](Yuki-表情链路修复与延迟优化任务书-2026-10-26.md)：目标入口、本地投递、错误分期、原件编辑、文件生命周期与提前准备；遗留规格见 10-28 任务书。
- [10-26 ANN 检索接入方案](Yuki-ANN检索接入方案-2026-10-26.md)：同库 Vec1 候选与原分数精排、metadata IN 与原向量搬迁。
- [10-26 参与循环按需准备与窄快照方案](Yuki-参与循环按需计算与窄快照方案-2026-10-26.md)：重准备按 scoped 事实和原到期边界触发，窄进度与冷体同 Store、单 revision 保存。
- [10-25 算法与资源开销优化任务书](Yuki-算法与资源开销优化任务书-2026-10-25.md)：分页按需精确计量、Dream 稀疏图、Vec1 检索、回执复用与页内批结算；参与 A01–A04 由 10-26 方案替换。上面三份的[实施记录](../operations/algorithm-performance-implementation-20261026.md)。
- [10-24 自动化简化与到期执行重构任务书](Yuki-自动化简化与到期执行重构任务书-2026-10-24.md)：删除投递／静默冲突模式、重复定义和空转字段，补齐真实到期与创建者资料；[实施记录](Yuki-自动化简化实施与验收记录-2026-10-24.md)。
- [10-23 #501 原调用身份与回执恢复删减修复任务书](Yuki-501原调用身份与回执恢复删减修复任务书-2026-10-23.md)：删除 Memory 重复 active 裁决，复用领域回执恢复 Memory 和原生控制结果。
- [10-23 本机 Agent 持续监督与断流恢复任务书](Yuki-本机Agent持续监督与断流恢复任务书-2026-10-23.md)：reporting 字段、断流与监督；[执行记录](../operations/native-agent-supervision-20261023.md)。
- [10-23 本机 Agent 接入与 ACP 统一重构任务书](Yuki-本机Agent接入与ACP统一重构任务书-2026-10-23.md)：服务器 Yuki 经电脑主动连接访问原生 Codex／Claude／ACP，复用 Main／Work、固定 external_agent 和统一 send。
- [10-23 代码删除与清理任务书](Yuki-代码删除与清理任务书-2026-10-23.md)：B1–B6；[完整执行记录](../operations/code-deletion-20261023.md)，公开接口和连接器配套升级见[兼容说明](../upgrade-code-deletion-20261023.md)。
- [10-22 聊天来源发现与检索执行删减优化任务书](Yuki-聊天来源发现与检索执行删减优化任务书-2026-10-22.md)：来源目录、组合筛选、索引、单游标候选和邻文删减（迁移 0148）。
- [10-22 JEV 稀疏复核与闲聊收束任务书](Yuki-JEV稀疏复核与闲聊收束任务书-2026-10-22.md)：合并未派发的续聊复核，删除活跃加密和复核配额等待；[实施记录](../operations/sparse-jev-implementation-20261022.md)。
- [10-22 媒体存储与文件交付统一重构任务书](Yuki-媒体存储与文件交付统一重构任务书-2026-10-22.md)：删除收藏和保存的永久中转快照，工具统一为 `send`。
- [10-22 #478 SOUL 人格边界与角色名称统一重构任务书](Yuki-478-SOUL人格边界与角色名称统一重构任务书-2026-10-22.md)：删除双人格文件、旧配置和占位符，统一可热改角色名称；[实施记录](../operations/soul-478-implementation-20261022.md)。
- 10-20 SQLite 查询：[0142 提及定点查询与迁移验证](../operations/mention-resolution-0142.md)；[热查询只读审计](../operations/sqlite-query-scan-audit-20261020.md)；[0143 逐项修复记录](../operations/backend-audit-remediation-20261020.md)。
- [10-19 人物合并、账号归属与提及统一重构任务书](Yuki-人物合并账号归属与提及统一重构任务书-2026-10-19.md)：按 Account、Person 同人关系与唯一 Assignment 重做，替换 Binding／Presence 双归属表。
- [10-19 #163 表情目录、索引与异步配图任务书](Yuki-163表情目录索引与异步配图重构任务书-2026-10-19.md)：复用已下载媒体直接收藏到持久表情目录，删除旧偷图／分类采用／池管理链；[实施记录](../operations/sticker-163-implementation-20261019.md)。
- [10-18 控制面人物授权与管理命令重构任务书](Yuki-控制面人物授权与管理命令重构任务书-2026-10-18.md)：超级管理员资格归 Person，删除 QQ 名单反推授权；[实施记录](../operations/person-admin-control-plane-20261018.md)。
- [10-18 #473 提及还原与当前身份退役](../operations/mention-473-implementation-20261018.md)：原位置具名提及、Main／JEV 共用正文、当前 Presence 退役。
- [10-18 多 Agent 并发实现对照研究](Yuki-多Agent并发实现对照研究-2026-10-18.md)：按 Memoh、pi 和 Codex 源码核单主循环、steer、工具／子 Agent 与取消语义；并行另列 [#475](https://github.com/YuanYeYouTao/Yuki/issues/475)。
- [10-18 前台链路删减与并发边界任务书](Yuki-前台链路删减与并发边界任务书-2026-10-18.md)：参与原件、配置与场景读取复用，热自报局部恢复；[处理量与验证记录](../operations/foreground-path-implementation-20261018.md)。
- [10-18 自主静默与事件监视能力调研](Yuki-自主静默与事件监视能力调研-2026-10-18.md)：自主轮注入改为静默工作优先，对照多个项目核对 Work、子代理、一次性等待和聊天输入接管。
- [10-18 诊断删减与 SQLite 写竞争优化](Yuki-诊断删减与SQLite写竞争优化任务书-2026-10-18.md)：删除重复请求视图、空事件、旧哈希观测与孤儿索引，收敛诊断提交。
- [10-18 上下文装配增量化与时间复杂度优化任务书](Yuki-上下文装配增量化与时间复杂度优化任务书-2026-10-18.md)：增量读取／渲染、线性分组、不可变当前块与 0133 迁移；[实施记录](../operations/context-pipeline-implementation-20261018.md)。
- [10-17 #452 自省职责删减实施与审查记录](Yuki-452自省职责删减实施与审查记录-2026-10-17.md)：删除旧正式记忆回灌、事实维护与 SELF 候选运行链。
- [10-17 搜索与网页读取解耦任务书](Yuki-搜索与网页读取解耦任务书-2026-10-17.md)：标准环境代理、本地／容器加载和独立 Web 超时（[代理配置](../operations/http-proxy.zh-CN.md)、[实施验证](../operations/web-proxy-implementation-20261017.md)），以及搜索自动抓页、URL 门槛和重复来源索引的删除。
- [10-17 #299 与后续任务状态索引](Yuki-299与后续任务状态索引-2026-10-17.md)：当时各阶段交付与正式客户端范围。
- [10-17 人物身份解耦与原回执修复任务书](Yuki-人物身份解耦与原回执修复任务书-2026-10-17.md)：人物资料认 Person，上下文认 Conversation，平台收发认 Binding／Presence／适配器，已发生效果认原事件与回执。
- [10-17 #453 人物解耦实施与验证](Yuki-453人物解耦实施与验证-2026-10-17.md)：18 项实现与 21 项矩阵；[PR #458 实测记录](https://github.com/YuanYeYouTao/Yuki/pull/458#issuecomment-6223913061)。
- [10-17 人物身份解耦计划全链审查](Yuki-人物身份解耦计划全链审查-2026-10-17.md)：五轮顺序复审的修订、实证缺口、间接外键和原请求／JEV 恢复约束。
- [10-17 #454 工具精简与统一执行任务书](Yuki-454工具精简与统一执行任务书-2026-10-17.md)：终端优先，删软件数量／期限／余量门槛、八项普通工作区工具和专用包管理链；[实施审查](Yuki-454工具精简实施与审查记录-2026-10-17.md)。
- [10-16 #448 聊天记录检索增强任务书](Yuki-448聊天记录检索增强任务书-2026-10-16.md)：三工具与双 manifest 合一、共享 ID 页、单张会话前缀 gram FTS；[实施记录](../operations/chat-history-448-implementation-20261022.md)。
- [10-16 #299 与多平台解耦实施记录](Yuki-299与多平台解耦实施记录-2026-10-16.md)：App、子 Agent 与多平台后续修复；[复审记录](Yuki-299与多平台解耦复审记录-2026-10-16.md)列出 11 项功能缺口、默认提示词硬编码和 TG 健康任务遗漏。旧浏览器管理入口已退役，管理改用 CLI、`/ai` 与文件，原阶段见[历史记录](../operations/issue-299-delivery-2026-10-15.md)。
- [10-16 工具设计与 Memoh 参考报告](Yuki-工具设计与Memoh参考报告-2026-10-16.md)：原工具／平台调研和搜索事故依据；实施清单在 #454 任务书。
- [10-16 多平台解耦与 Telegram 接入任务书](Yuki-多平台解耦与Telegram接入任务书-2026-10-16.md)：共用 schema、内部 ID、固定合同与各模块缺口；§11 为 Memory 全链审核，§12 为交叉终审。
- [10-15 记忆种子全链删除与参与状态反馈任务书](Yuki-记忆种子全链删除与参与状态反馈任务书-2026-10-15.md)：删除后台记忆 seed 全链，已有 JEV 请求附带相关 engage；反馈方式后由 10-22 JEV 稀疏复核替代。
- [10-15 #444 轮内输入接纳缺口审计与修复任务书](Yuki-444轮内输入接纳缺口审计与修复任务书-2026-10-15.md)：T01–T05 修复输入集合、Compact 写时核验与候选选择、派生反馈及 worker 交接。
- [10-15 #439 普通输入 Steer 与排队接纳统一修复任务书](Yuki-439普通输入Steer与排队接纳统一修复任务书-2026-10-15.md)：普通补充与排队接纳统一，避免重复激活。
- [10-15 Work 收尾截断删除任务书](Yuki-Work收尾截断删除任务书-2026-10-15.md)：Triple Town 未发送的原回执、共同执行链、子任务与本地 Pi 对照，D01–D13。
- [10-14 #417/#418 终审缺口与修复任务书](Yuki-417-418终审缺口与修复任务书-2026-10-14.md)：原终审复现、开发约束审查与 F01–F09；[实施与验证](../operations/compact-417-418-delivery-2026-10-14.md)。
- [10-14 Work 摘要退役、会话 Compact 与任务树设计审查报告](Yuki-Work摘要退役与会话Compact及任务树设计审查报告-2026-10-14.md)：#417/#418 的设计依据；现行实现见会话 Compact 和持久工作者合同。
- [10-14 控制面重构与多客户端接入任务书](Yuki-控制面重构与多客户端接入任务书-2026-10-14.md)：#455 的 ACP 方向 A 复用现有个人身份、Main/Work/Social 和原回执，见[个人 API](client-api.md#acp-方向-a)与[两轮审查](Yuki-控制面重构与多客户端接入任务书-2026-10-14.md#10-455-两轮审查与实施)。
- [10-13 本轮资料仅当前注入与主入口一致性任务书](Yuki-本轮资料仅当前注入与主入口一致性任务书-2026-10-13.md)：普通运行资料只用于当前激活，所有定时安排到点激活共同 Main。
- [10-13 公共历史冻结核查](../operations/public-history-freeze-audit-20261013.md)：实际 d75 按说话人分别冻结的原证据，Y08–Y13。
- [10-12 资料与数据库查询删减优化任务书](Yuki-资料与数据库查询删减优化任务书-2026-10-12.md)：44 项实施与 16 项候选调查；[交付记录](../operations/query-optimization-20261012.md)。
- [10-12 本轮资料差量冻结与上下文删减任务书](Yuki-本轮资料差量冻结与上下文删减任务书-2026-10-12.md)：该次实施及测量证据；设计已由 10-13 任务书替代。
- [10-11 自动化删减与指令完整性任务书](Yuki-自动化删减与指令完整性任务书-2026-10-11.md)：D01–D63、V01–V32。
- [10-10 Work 与 Memory 多余约束删除审查](Yuki-Work与Memory多余约束删除审查-2026-10-10.md)：按删除优先核对结束、失败、队列、证据、JSON 与真实数据库上限。
- [10-10 Work 内核任务书](Yuki-Work生命周期删减与Pi-Durable重构任务书-2026-10-10.md)：删除收尾门槛、复用原冻结与持久回执、统一父子关系。
- [10-10 Work 全景盘点](Yuki-Work现状全量盘点-2026-10-10.md)：固定基线和 Pi durable 对照。
- [10-09 旧人物评分关系系统删除任务书](Yuki-旧关系好感度系统彻底删除任务书-2026-10-09.md)：R00–R23。
- [10-09 NapCat 删除与既有网关抽象保留任务书](Yuki-NapCat删除与既有网关抽象保留任务书-2026-10-09.md)：N00–N13；[生产及清理回执](../operations/napcat-retirement-20261009.md)。
- [10-09 Memory 删除任务书](Yuki-Memory-Provider分工与后台收尾审查任务书-2026-10-09.md)：D01–D33。
- [10-09 残留与文档核查](../operations/documentation-residual-audit-20261009.md)：该轮清理、逐份文档结果与当时的缺口。
- [10-08 Work 生命周期审查](work-lifecycle-audit-20261008.md)：审查基线与当时的运行问题。

### 设计参考

- [Pi 设计参考与依赖来源](pi-port-provenance.md)：设计参考、实现来源与第三方许可；现行工具声明见 [Tool Kernel](tool-kernel.md)。
