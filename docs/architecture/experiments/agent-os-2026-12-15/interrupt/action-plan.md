# F13 第二轮：真实 Main 激活下，B 的授权卡与父项原计时

2026-12-15，基线 `3fa9ef63`，先于测量写成。第一轮只证明持久绑定被撤销。Codex 复审指出三点：
`describe` 仍能读到原截止，所以不能推断用户约定一定错过；W5 要求等待指向“正在等父项授权的同一 run”
时必须解开；删掉 `update(waits)` 不等于修好。

## 合同与代码基线（读码）

- 等待只用一次：any 命中一项后，处理当前输入并继续（`main-agent-runtime.md:729`）。明确 resume 或
  改目标会撤销被替代的等待，旧 timer 不再唤醒（`:744`）。新 wait 在同一事务里取消旧绑定（`:279-280`）。
- 原 wait 仍 active 时，普通结算保留 accepted_control；合法的新输入可以退休原决定（`:276-279`）。
  激活时如果有就绪的业务输入，`turn_execution.py:364-372` 会 `retire_accepted`，选入输入时
  `work_control.py:976-980` 也会这样做。
- 插话（open 输入）唤醒计时等待的所有者时，不取消原 wait，交付后保留原定时信号（`:656`、
  `turn_execution.py:373-376`）。这是现行合同里唯一明确的“主动复查跨唤醒延续”。
- 结算：wait 仍 active 且没有新业务时，保留 accepted wait（`work_repository.py:816-858`）；进入终态或
  改目标时撤销全部 active wait（`:916-921`）。无工具 final 走结束路径；所属执行未结束时，状态为
  `waiting_external/work_owned_execution_pending`，accepted complete 保留到真正完成（`:778-787`）。
- W5（`Yuki-委派权限卡并行处理与等待死锁任务书-2026-11-20.md:72`）：等待期间到达的新卡必须唤醒。
  K3：子委派处于 `waiting_user` 时 `owned_run` 永不命中，所以等 B 的 wait 遇到 B 的授权必须解开，
  否则只能等到计时或永远等下去。

## 三种时间语义（分开判定）

1. **明确最晚时间**（`deadline`）：上限是“最晚何时醒来”。Work 因卡片提前醒来，上限已经起过作用；
   醒后是否还要有上限，由新的决定给出。
2. **主动复查**（any 里的 `seconds`/`at` 条件）：表示“到点主动看一次”。被无关卡片提前唤醒后，原复查
   要不要延续，合同只对插话给出“保留”。
3. **当前 Work 已醒**：依据第 729 行“一次性”，原等待在本次唤醒后就结束了，模型要重新决定是重登、
   完成还是做别的。

## 先列失败情况

1. 等待指向 B（W5）时，B 的授权卡没有唤醒父项，或者 wait 一直 active，导致互等。
2. 父项回答 B 后既不重登也不显式完成，原复查在原时间触发了两次以上，或者被提前触发，或者把 B 的请求、
   回答记成了 A 或计时的命中。
3. 正常完成复活：父项已 completed，或在 accepted complete 下排空等待时，原 timer 仍让 Main 再买模型、
   再发送，或把状态改离 completed。
4. 显式重登时，旧计时和新计时各触发一次（重复复查），或者新计时继承了旧的到期时间。
5. 被唤醒的请求里看不到撤销或原计时的任何事实，而模型又无法查到（只记录，不判；`get_tasks` 是否可查另记）。
6. 夹具失真：父项状态由脚本手写；B 的回答没到原生端；计时由墙钟偶然触发。

## 场景

真实群聊入口和真实 Main，用脚本模型。父项委派 A、B（同一协议替身设备），然后 wait：
`any_a_timer`=any[A, seconds 600]、`timer_only`=[seconds 600]、`w5_b`=any[B, seconds 600]。
B 发出授权请求后由 WorkScheduler 激活父项，Main 用 `message_task` 允许，最后一步分两种：
`final`（无工具正文）或 `rewait`（同样的 wait）。之后按原到期时间、新到期时间依次轮询，再让 A、B 完成，
最后远期轮询。另设 `candidate` 探针：只在测试里把“未引用该子项的 wait”恢复为 active，模拟删掉那条
`update(waits)`，用来检验这样删是否就够了。它不是修复代码。

产物：`test-results/os-interrupt-action/<场景>.json`，只存标签和计数。临时副本
`tests/integration/test_research_action.py`。
