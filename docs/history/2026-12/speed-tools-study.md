# 工具并行与首响调研 · 2026-12-29

基线 `c6832396`。前三节记录改动前的走查和假设，末节记录本地复验。沿用[共同约束](../../architecture/development-contract.md)、[主循环](../../architecture/main-agent-runtime.md)、[工具合同](../../architecture/tool-kernel.md)与[阶段三 R07–R09](phase3-runtime.md)。线上占比和提速幅度需分开验证。

## 上线复审追加 · 同批可见的使用记录

首次全量集成跑到 K14 / K15，前一条已读正文并不一定先登记使用。并行结束后淘汰的最旧使用项可能与调用次序不同。原整例本机单跑通过，不能据此排除竞态。先补实际同批调用和持久记录对照。若同批的目录查询看见旧次数、显式版本也记使用、正文不能恢复退役状态、无来源的自主轮不能读、人人可读变成要求当前消息、原回执或命令权限改变、普通帮助检索不能再重叠，均为失败。另查有费用的试连、生成文件的管理命令，不能仅凭不修改配置推断可以并行。

## 同批调用在哪一层排队

1. [Main](../../../src/yuki/services/turn_execution.py#L1677) 把模型的一次响应交给 [Runner](../../../src/yuki/services/agent_runner.py#L638)。重复调用号整批拒绝，未声明调用逐项拒绝。Work 控制调用独立配对，即使查询 `get_tasks` 也有控制状态和检查点。其余按原顺序交给协调器。冷恢复[逐项核对原派发](../../../src/yuki/services/agent_runner.py#L536)，不能把已有回执和未知执行当作一批新读。
2. [协调器](../../../src/yuki/capabilities/coordinator.py#L145) 切出连续可并行段，用 TaskGroup 和信号量限制在途量，[默认 8](../../../src/yuki/config.py#L236)。整段预检预算后才排队，拒绝和免扣另计。每个调用分别建立身份、结果捕获和轨迹。[调用服务](../../../src/yuki/services/invocation_service.py#L142) 逐项登记意图 T1、原子准入 T2、持久回执 T3。预算、来源、租约和中断按原事实核对。
3. **普通会话的领域执行仍然串行。** [后端](../../../src/yuki/services/main_agent_backend.py#L393) 将会话快照交给 [run_effect](../../../src/yuki/services/chat.py#L1370)，[作用域独占锁](../../../src/yuki/services/effect_gate.py#L24) 跨过整个绑定调用。两个独立搜索即使都已进入工具轨迹，第二个仍要等第一个外部请求退出。无快照路径没有这把锁。发送有 Social 自身的交付边界。
4. [旧 R07](../../../tests/integration/test_runtime_tool_handoff_e2e.py#L72) 在 T1 前的轨迹入口等另一调用完成，可以在领域串行时通过。必须在真实绑定内证明重叠，并追到下一次模型实际派发与首条真实投递。[#984](https://github.com/YuanYeYouTao/Yuki/issues/984) 的四个样本测了工具组前后间隔，这把锁在工具组**内部**，不能据此解释那几段等待。单调用与依赖上一轮结果的调用也不会从同批并行直接获益。

## 由谁声明并行资格

| 入口 | 基线证据与处理 |
| --- | --- |
| 业务读、外部读 | [已绑定描述符](../../../src/yuki/capabilities/provider.py#L80) 从领域声明取 READ。读聊天、记忆、联系人、群成员、日程、文件、环境、命令状态、结果，以及独立搜索和读页均走这一条。已知 URL 可同时读，须由搜索结果给出 URL 的下一轮仍有依赖。 |
| 管理命令 | [注册](../../../src/yuki/services/chat.py#L358) 传入命令目录的 [reads](../../../src/yuki/services/management_tool.py#L112)。[目标读描述符](../../../src/yuki/capabilities/provider.py#L160) 没有置并行位，[调度](../../../src/yuki/services/main_agent_backend.py#L715) 仅见外层名。用原调用解析有效描述符，调度、门和效果分类共用同一语义。缺字段、无效参数应逐项拒绝，不能在预分类抛错拖垮兄弟。 |
| 插件 | [注册风险、合同指纹和派发前复核](../../../src/yuki/plugin_host/capability_adapter.py#L135) 继续生效。只读声明不能绕开审批、生命周期、领域授权或插件内部互斥。 |
| 命令和设备 | [环境声明](../../../src/yuki/sandbox/environment_tools.py#L80) 中 `read_command` 是读，`run_command` 是启动执行。浏览器和电脑的 [READ_ACTIONS](../../../src/yuki/sandbox/environment_tools.py#L19) 只参与设备侧输入与回执处理，外层仍为写。不能靠名称、Shell 文本或截图字样猜并行性。 |
| 发送、写、控制及未知 | 保持屏障。发送的领域声明已有写语义，核实冻结声明与测试后可去掉协调器同义的名称分支。保持现有单次效果和 Outbox 顺序。 |

[旧 Code Mode](https://github.com/YuanYeYouTao/Yuki/blob/8d6b59bc2df233aef53268536f6a66fa2cc848f6/src/yuki/codemode/driver.py#L553-L590) 同样按读段并行并受限额约束。它能在程序内消费上一步结果，[旧研究](../2026-11/Yuki-CodeMode评估与收敛任务书-2026-11-07.md) 的单例不能估算普遍收益。Bunny 仓库内置的 pi 循环在[任一串行项出现时整批串行](https://github.com/MiniMax-AI/minimax-code/blob/83d6ef829e74471eef2ab0adfac9fad361c71967/third_party/pi-mono/packages/agent/src/agent-loop.ts#L431-L439)，否则[按序准备、并发执行、按位置取回](https://github.com/MiniMax-AI/minimax-code/blob/83d6ef829e74471eef2ab0adfac9fad361c71967/third_party/pi-mono/packages/agent/src/agent-loop.ts#L526-L599)。Yuki 已能保留写两边的独立读段。保留这一优势，无需新 DSL 或整批降级。

## 最小改动与边界

- 仅对已声明可并行的读放宽原门内互斥。每个调用先排同一作用域的队，在门内独立复核代际、当前资格与租约。读可共持，最后一个退出唤醒独占者。独占者排到即挡住后到读者，等已进入的读退出后独占到结束。[重置和隐私操作](../../../src/yuki/services/processor.py#L1845) 继续使用原独占入口。排队和等待读清空共用原超时，验证和业务执行不被算入排队超时。保留弱引用回收与取消时释放。
- 整段一次拿独占并复用核权会把尚未派发的下一波、排队、呈现和回执都纳入同一临界区，先到的撤销或封禁可能等到全段跑完。逐项验证仍是必要成本。不能使接受后的 Work 因普通新输入丧失原回执，也不能让新派发绕过 T2。
- 先保留原有失败收敛与限额。对长度为 n 的段，调用与配对均需线性工作。当前每项创建任务，信号量只限制同时执行量。若大段实测排队和内存显著，再改为至多 k 个在途任务，完成即补位。禁止一波等最慢项的固定分组，不能改变取消传播或复用不同调用的上下文。
- 命令启动另测。[Manager](../../../src/yuki/sandbox/persistent.py#L1134) 先登记排队再等待首次结果，[本人设备](../../../src/yuki/external_agents/local_device.py#L439) 也有首次观察。可评估让模型显式选择提交后立即返回原执行 ID，保持提交顺序和默认体验，后续沿原执行观察。先核对协议、设备能力、结果丢失和重复请求，不能把已入队算作已完成。

## 交叉复核

- [任务详情](../../../src/yuki/runtime/work_control.py#L1448) 会记录或清除所见失败版本，后续[放弃操作](../../../src/yuki/runtime/work_control.py#L1849)依赖这一版本。同一任务两次查询跨越版本时，乱序回写与模型看到的次序可能不一致。[只读控制的响应保存](../../../src/yuki/services/agent_runner.py#L749)还会碰到同一个 journal。保留控制边界，先量详情与设备查询的真实等待。分摊检查点必须证明派发前后的每个断点仍能恢复。
- [命令状态回执](../../../src/yuki/runtime/effect_schema.py#L17) 明确区分只读观测和原启动。终态只更新原生命周期关系，[冷恢复窗口](../../../src/yuki/runtime/work_repository.py#L2639)按效果键分别保留原件。[退出摘要](../../../src/yuki/runtime/work_control.py#L655)依赖按 run 合并的内存观察，迟到 pending 可能改变摘要。不能据此推断原执行被重派或重写终态。
- [媒体发布](../../../src/yuki/runtime/work_journal.py#L891)共用可变的待发布对象集合，[一次核验完成](../../../src/yuki/runtime/protocol_store.py#L381)会清掉该实例全部待发布数据。每次媒体回执应独立准备，复用数据库级文件锁及原策略来源。普通文本不必增加对象或加锁。
- [搜索桥预算](../../../src/yuki/web/native_bridge.py#L107)独立于 T2 的业务工具预算，模型不足会被 [AgentTools](../../../src/yuki/services/agent_tools.py#L949) 作为单项失败处理。另验 T2 期间其他 Work 抢先耗尽根余额，核原异常和兄弟取消。

## 开工前的失败矩阵

| 要证伪的情况 | 真实链路验收产物 |
| --- | --- |
| 轨迹并行但领域仍串行，或只有第一波并行 | 用本地 HTTP 或绑定内事件使首读等次读，限额 1、2、超过段长分别对照。记录开始、退出、峰值及慢项未结束时补位。混入控制、写、发送，按原调用号核对模型回看与唯一投递。 |
| 撤销排队被插队，超时或取消留下门锁 | 读 A/B 在途，排独占换代，再排读 C。C 不得抢跑，换代后旧快照不得派发。异作用域同时通过。覆盖取消等锁、取消已入读、独占等清空超时、验证异常、旧租约、撤权及 T2 前新输入。 |
| 动态分类失真 | 同一网关两查询夹写，无参、坏 JSON、未声明、插件风险热变更、撤销授权。核对原声明未变、实际执行次数、拒绝分类、次序与扣费。 |
| 乱序回执串号，迟到观察把终态改回运行 | 同/异 run 的 `read_command` 逆序完成。核对[内存窗口](../../../src/yuki/runtime/work_control.py#L1224)、[原执行回执](../../../src/yuki/runtime/work_repository.py#L2801)和冷恢复。分别保留每次观察，终态仅认原受领执行的真实回执。媒体、来源、审计、配对、原始执行身份逐项比对。 |
| 共享模型计量或缓存掩盖重复付费 | [搜索桥](../../../src/yuki/web/native_bridge.py#L84) 同键和不同键同时 miss，限额、热切换、取消及失败重试。核对实际外呼、每次尝试、根预算、缓存命中与主请求序号。相同查询并行 miss 可能增加外呼，不能按文本擅自合并业务调用。 |
| 一个失败拖丢已完成项或重发 | T1、T2、领域执行、T3、配对之间分别崩溃。覆盖主动抛出取消、子任务取消自身、外部取消、兄弟失败、收尾失败及迟到确认。已执行不重做，未派发只沿原身份继续，按原异常退出。 |
| 媒体互相搭车发布，取消一个清空另一个 | 两张不同图片并行准备，容量只容一份、准备后取消一个、旧内容已存在、GC 介入。检查引用归属、文件可读性、原策略、另一成功回执及冷恢复。 |
| 显式跳过首观测造成误报或重启 | [设备](../../../tests/integration/test_local_device_transport.py#L112)只跳过首读，设备报文不携 Host 偏好。[离线和重入](../../../tests/integration/test_device_terminal_offline_e2e.py#L141)、[私有环境](../../../tests/integration/test_terminal_private_e2e.py#L218)及[任务结束](../../../tests/integration/test_work_terminal_lifetime_e2e.py#L91)对照默认路径。覆盖入队即完成、回执先于 Host 绑定、TTY、超时及启动后失联。 |
| 诊断成本和等待重复相加 | [共享阶段指标](../../../src/yuki/execution_trace/phases.py#L151) 是累计工作量。按同一原执行留脱敏时间线，区分锁等候、业务 I/O、数据库准入、结果呈现、配对、下一请求。并行取区间并集，嵌套请求不重复计，另作关诊断与压力对照。 |

## 本地复验

在改动前先运行[处理器并行](../../../tests/integration/test_tool_read_overlap_e2e.py)和[批次失败收敛](../../../tests/integration/test_tool_batch_failure_settlement_e2e.py)。私聊带真实快照，两条独立读取在绑定内部等彼此时被原独占门挡住。管理命令缺少 `command` 导致整批因 KeyError 中断。主动通知和私聊中，子任务调用 `cancel()` 取消自己会被当成兄弟取消，模型拿到虚构的缺失回执，私聊 Work 甚至记为 completed。

[协调器](../../../src/yuki/capabilities/coordinator.py)现按本次调用的效果和有效目标声明切段，移除发送名称特判。[门](../../../src/yuki/services/effect_gate.py)在同一作用域按序进入，首位读者取得占用，最后一位退出释放。独占请求排到后挡住后来的读者，等待中的取消与超时不会遗留占用。工具自身取消按原异常结束该段，外层取消由 TaskGroup 继续传递。原有并行上限、T1/T2/T3、控制边界及配对次序保留。

| 合成场景 | 改动前 | 改动后 |
| --- | --- | --- |
| 3 条读聊天，上限 1 或 2 | 两种上限下的同时执行峰值均为 1 | 峰值分别为 1、2。上限为 2 时第三条可在慢项退出前开始 |
| 两条读聊天与一次管理查询，上限 8 | 峰值 1 | 峰值 3。三组混合批次都按原序回看 7 项，2 次模型、6 次业务扣量、1 次确认投递 |
| 同一命令的两次观察，先读到运行中，后读到终态，逆序返回 | 两个处理器不能同时观察 | 一次启动，原记录为成功，模型按调用次序看到运行中与成功 |
| 管理命令缺字段，随后正常查询和发送 | 整批失败 | 单项拒绝，正常查询和一次投递保留 |
| 已排队重置、旧快照复用、取消或核验异常 | 不支持共享读取 | 独占者先执行，旧快照被拒，其他作用域继续 |
| 两种来源下子任务自行取消 | 错报缺失结果 | 两者均与串行原异常和恢复状态一致，无额外模型调用 |

复跑前在 macOS 选真实临时目录，回环 HTTP 使用本机直达。合成等待用于证明重叠，不用人为阻塞时长估算线上节省。

```sh
TMPDIR=/private/tmp NO_PROXY=127.0.0.1,localhost uv run pytest -q -o tmp_path_retention_policy=failed \
  tests/integration/test_tool_read_overlap_e2e.py \
  tests/integration/test_tool_batch_failure_settlement_e2e.py \
  tests/integration/test_runtime_tool_handoff_e2e.py \
  tests/integration/test_plugin_frozen_binding.py tests/integration/test_plugin_agent_domain_grants.py \
  tests/integration/test_sqlite_cancel_rollback_e2e.py tests/integration/test_work_response_checkpoint_e2e.py \
  tests/integration/test_work_mixed_admission_e2e.py tests/integration/test_invocation_process_crash.py \
  tests/integration/test_invocation_crash_windows.py tests/unit/test_invocation_identity.py
```

主回归 82 项通过。新插件读调用、发送分段撤销、插话、接替和管理权限另 14 项通过。脱敏时间线、配对和预算在 `test-results/speed/tools-*.json`，批次失败的序列对照在 `test-results/tool-batch-failure-settlement-e2e.json`。媒体隔离与同键搜索计费分别见[上下文](speed-context-study.md)和[搜索](speed-search-study.md)。上述结果不替代线上首响观察。

## 集成失败的复现与修复

K14 / K15 的单例本机初跑通过。按原管理路径用同一批依次查看指定版本、列出退役技能、读两次当前版本并各查一次目录。修改前依次看到使用 0、1、1 次，数据库实际已记 2 次。先补的[同批实验](../../../tests/integration/test_skills_e2e.py)在修正后看到 0、1、2 次，原技能已恢复。原淘汰和各类调用来源用例均保留。

复核目录内的 84 个查询，技能正文使用记录和模型实测回执可被同批后续读取观察。在[命令目录](../../../src/yuki/services/commands/family.py)声明有序调用，管理工具按命令提供原有的有效描述符。读取资格不变，有序查询单独执行。显式版本和内置条目沿用同一命令的顺序，不登记使用。技能导出按原调用独立生成快照，向量探测没有同批可见的服务状态写入，未增加额外屏障。管理、调度、技能及运行时衔接 E2E 共 99 项通过。CI 以修正后提交为准。
