# Agent OS 2026-12-17 · A 组：等待有真实对象、插话与公平性、Agent JIT

基线 `e9220328`，分支 `fix/agent-os-a`。议题 #844、#891、#862、#860。本页先列失败情形（改代码之前写下），
后面的「结果」各节在实测后补充。没有证据的改善标为待验证。

## 失败情形（先写，后改）

### #844 等待有真实对象

现行运行时（#854，`test_delegation_next_result_e2e.py` F1–F30）已覆盖错峰、重放、离线、SDK 丢失、释放、
接管、any/all/时间/截止。本轮只补「模型实际看到了什么」这一段，失败情形：

* W1 结果卡 `detail` 让模型判断「它支持接续且仍有原生持有者时」——这两个条件模型读不到（持有者只在连接内存），
  于是不确定 `wait(run)` 会不会立即拿回旧终态，只能另加时间条件或自建监看。卡片文字含这段条件句即失败。
* W2 父项读过 A 的结果后 `wait(run=A)`：运行时已把条件绑定为「下一份结果」（`after_result`），
  但 `wait` 的返回只有 `{"status": "waiting"}`，醒来时模型看到的工具结果说不出它在等什么。
* W3 执行者不声明 followup（Codex、ACP、旧连接器）时同一调用以旧终态立即满足。返回里没有说明
  「已按现有终态满足」，模型会把立即醒来误认为新结果。
* W4 运行中的批次：返回需要说明等的是本次运行结束，而不是下一份结果。
* W5 上述返回不能改变已登记等待、重放调用或已付请求：同一调用键重放仍返回原绑定，不重新计算。
* W6 只改文字不能改变任何运行时事实：F1–F30 原样通过，唤醒、模型请求、原生命令计数不变。

### #891 CI 监看在错误目录持续失败

* C1 本人电脑上 `run_command` 立即返回 `running`，不带头几秒输出（服务器环境会等约 4.5 秒），
  错误目录下的第一条 `failed to run git: fatal: not a git repository` 模型看不到。
* C2 回执没写明省略 `cwd` 时实际目录是那台电脑的主目录，也不沿用此前命令的目录。
* C3 提示的 CI 例子 `gh pr checks <PR> --watch` 依赖当前目录是仓库，没提 `--repo`。
* C4 用 `gh pr checks --watch` 观察时，目录错误、检查未创建、查询失败须以非零退出交回原 Work，
  在下一次调度 tick 交付，不得等到原截止时间。
* C5 自写循环把查询失败当成「仍在运行」时，运行时不得解析 Shell 文本或按经验超时猜测；只能让错误尽早可见，
  原截止照常兑现。
* C6 成功按原执行与当前 HEAD 核对：旧提交通过、检查缺失、取消不算当前通过（沿用 #861 结论）。
* C7 修正不得重发原命令、不得多建一条命令或额外查询外部 API。

### #862 长 Work 占用会话时的插话与公平性

* I1 A 在长模型请求中：同会话插话（闲聊、对 A 的更正、B 的最终结果）入账后要等 A 当前请求结束才能被看到；
  测出等待只由 A 的剩余请求时间决定，而不是叠加调度扫描或额外排队。
* I2 A 在连续短工具回合中：插话在下一次安全边界进入原 Main，不等 A 整个 Work 结束。
* I3 A 停放等待：插话立即激活，不被 A 的等待挡住。
* I4 闲聊不串入 A 或 B 的目标；更正交给原目标，不继续执行已撤回的要求；B 的交付不丢、不重复；
  普通进度不引发额外模型回合。
* I5 另一会话作对照：不受 A 占用影响。私聊和群内直接委托都测。
* I6 持续插话时较早任务不饿死。
* I7 不引入同会话并发写；不为了快而多开主模型或强制抢占已付请求。

### #860 Agent JIT

* J1 换仓库、换机器与目录、同名 PR 换提交：复用旧程序时带入旧参数（仓库、PR、提交、目录）即失败。
* J2 工具返回结构变化：程序按旧结构解析出「全部通过」即失败；必须交回可判断的事实。
* J3 检查尚未创建、访问中断、观察源持续报错：被当成通过或「仍在运行」即失败。
* J4 取消、副作用未知：重跑或重发即失败；恢复只按原执行 ID。
* J5 旧轨迹含合并或部署，新要求只复审：程序带出写操作或旧授权即失败。
* J6 一次性任务或相似但不适用的任务：误用即失败；全不适用时必须回到直接调用。
* J7 若手写脚本加事件等待已取得同样收益，自动提炼的增量收益为零或为负，保留简法并记录负结果。

## 读过的范围

现行代码：`runtime/work_wait.py`（登记、`_bind_delegation_runs`、`_follows_read_result`）、`runtime/work_control.py`
（`_wait`、委派 `get_tasks`）、`external_agents/delegation.py`（结果通知、`card`、`holds_owner`）、
`external_agents/local_device.py`、连接器 `terminal.py`、`sandbox/persistent.py`（`wait_result`）、
`sandbox/environment_tools.py`、`prompting/contracts.py`、`social/tools.py`、`runtime/foreground.py`、
`runtime/work_scheduler.py`（就绪根选择）。现行文档：开发约束、主 Agent 的等待与委派两节、本机连接器。
测试：`test_delegation_next_result_e2e.py`（F1–F30 全文）、`test_command_watch_e2e.py` 与
`test_work_explicit_handoff_e2e.py`（夹具部分）、`test_local_device_transport.py`。资料包只读了 START、ACCEPTANCE、
READING、A.md 和四个议题原文，没有读两篇论文 PDF 与 12-15 之前的任务书全文。

## 方法与边界

全部是隔离测试：真实 Processor、Main、Work、SQLite、等待与调度 tick，委派用 bridge 套件的 TLS 设备 WebSocket 协议替身，
#891 用真实连接器 `LocalTerminal` 跑真实 Shell。模型一律是脚本：只回答「运行时在模型已作出某种选择时做了什么」，
不回答真实模型会怎么选。没有付费调用，没有网络（`gh` 是按本机真实 CLI 报错与退出码写的替身，2026-12-17 在仓库外
实测 `gh pr checks 17`：`failed to run git: fatal: not a git repository (or any of the parent directories): .git`，退出 1）。

基线对照用 [`baseline.sh`](baseline.sh)：把 `e9220328` 的源码树归档到临时目录，放入本分支的测试文件后运行，
产物复制到 `test-results/baseline-e9220328/`。

## 结果

### #844 等待有真实对象

**结论（已实测）**　运行时已能按原委派等下一份结果（#854）。本轮能证明的缺口在「模型做选择时看到什么」：

1. 结果通知要模型判断「它支持接续且仍有原生持有者时」，持有者只在连接内存里，模型读不到（W1）。
2. `wait` 自己的返回永远到不了模型：登记后本次激活即结束，唤醒换新链只带「Work 信号」（W6，实测确认）。
   所以给 `wait` 返回加说明是死输出，**已撤回**，没有入库。
3. 模型决定「wait(run) 还是定时/自建监看」的时刻是读委派卡（`get_tasks(id)`）时。#888–#890 的样本正是卡上写着
   「1 个后台任务未见结束回执」，模型转去另起进程等 PID。

改动：委派卡在记录已结束时用与登记等待相同的判据（连接器当前声明的 owner + 存储里的释放/接管事实）写明
「已读这份结果后 wait(run) 等它自己交回的下一份结果」或「它不会自己交回下一份结果，wait(run) 按现有终态满足」；
结果通知改成无条件的「还要下一份就 wait(run)，不能接续时随即以现有终态唤醒（信号带 native_terminal）」。
Client API 的卡不带这句（Desktop 不变）。没有新增工具、状态或轮询。

验证：`test_card_says_whether_a_next_result_can_come[followed|undeclared]`；F1–F30 原样通过；
Codex、ACP 卡片断言随之更新（它们不声明 followup，卡上如实写「不会自己交回」）。
产物 [`artifacts/delegation-next-result/`](artifacts/delegation-next-result/)。

**待验证**：模型看到新卡片后是否少开定时/自建监看。决策点请求已存为 [`decisions/card_*.json`](decisions/)，
[`probe_decisions.py`](probe_decisions.py) 把同一请求按基线文字和本分支文字成对发给真实 Gemini，按调用分类
（event_wait / timed_wait / shell_watch / poll / nudge）。干跑自检：基线变体恰好还原 5 处本分支改过的文字。
预算：6 个决策点 × 2 变体 × 10 轮 = 120 次请求，约 280 万输入 token（按 1.5 字/token 估，非实测）、输出上限 12.3 万。
未实跑。

### #891 CI 监看在错误目录持续失败

**根因拆分（已实测）**

| 环节 | 改动前 | 现在 |
| --- | --- | --- |
| 本人电脑 `run_command` 首个结果 | 0.01 s 返回 `running`，输出为空（服务器环境等 4.5 s） | 与服务器一致：最多等 4.5 s，带回输出或退出码；错误目录首个结果即含 `not a git repository` |
| 省略 `cwd` | 回执里有 `cwd` 但说明没写默认值 | `cwd` 字段写明：本人电脑为那台电脑主目录，不沿用之前命令的目录 |
| CI 例子 | `gh pr checks <PR> --watch` | `gh pr checks <PR> --repo <所属仓库> --watch` |
| `--watch` 在错目录 / 检查未创建 | 基线也是退出后下一 tick 交付 | 首个结果就是 `failed`（0.2–0.7 s），不必登记等待 |
| 自写循环吞掉查询失败（#891 样本） | 只在原截止交付 | 不变：运行时不解析 Shell 文本、不猜超时；错误在首个结果可见，原截止照常兑现 |

`--repo` 的 `--watch` 在通过、失败、观察源报错时都按真实退出码在下一 tick 交付；每例 exec 只有 1 次。
#891 产物里的 API 查询数依赖测试在首个结果之后才翻转检查状态（替身每 0.2 s 查一次），基线与本分支不可比，只作描述。
对照表见 [`summary.md`](summary.md)，产物 [`artifacts/device-ci-watch/`](artifacts/device-ci-watch/) 与
[`artifacts/baseline-e9220328/`](artifacts/baseline-e9220328/)。

代价：本人电脑上不在 4.5 s 内退出的命令，`run_command` 返回晚 4.5 s，与服务器环境相同；读取失败（断线）只少了早期输出，
已接纳的执行照旧。

首读只并入它对同一次运行的观察（交叉复审意见）：
- 只有带同一 `run_id` 的回复才算观察。
- 回复了别的 run_id：与 exec 的回复一样报 `local_terminal_run_mismatch`。
- 被拒（`executed: False`）、未确认（`unknown`）或断线：不改写已接纳的 exec。
- exec 自己的接纳事实（run、request、admitted、shell、cwd）不被 read 同名键覆盖。

改前的实测（R1–R4）：
- 被拒的 read 把已接纳的 exec 记成未执行的失败，并写入 completion。
- 未确认的 read 把它报成 `unknown`。
- 别的 run 被并入了结果。
- `cwd` 被 read 覆盖。

改后 R1–R5 全部通过：[`test_device_first_read_e2e.py`](../../../../../tests/integration/test_device_first_read_e2e.py)，
产物在 [`artifacts/device-first-read/`](artifacts/device-first-read/)。

**待验证**：真实模型在看到首个结果里的 git 报错后是否会改用 `--repo` 重启监看，而不是等截止。

### #862 插话与公平性

模型时间是注入的（长请求 1.6 s，短回合 0.2 s，其余 0.05 s），其余为真实代码路径的墙钟；每格私聊、群各 1 例，闲聊另分带与不带 `reply_to`（共 2–4 个样本），
洪泛 4 例各 5 条。中位数（秒）：

| A 的状态 | 闲聊到首条交付 | 更正到首条交付 | B 的结果到首条交付 | 另一会话 |
| --- | --- | --- | --- | --- |
| 长模型请求中 | 1.45（看到它的请求在 A 当前请求结束后 ≈0.05） | 1.45 | 1.60（等 A 整个激活结束才取得执行权） | 0.13 |
| 连续短工具 | 0.29（下一轮边界） | 0.27 | 1.64（同上） | 0.13 |
| 停放等待 | 0.11 | 0.11 | 0.15 | 0.12 |

结论：

1. 人的插话在下一个模型请求边界进入原 Main，延迟 ≈ A 当前请求剩余时间 + 一次装配；入邮箱 0.01–0.05 s。没有发现排队叠加。
2. **B 的结果要等 A 整个激活结束**（同会话一次只有一个激活；B 的信号不并入 A，这是正确的不串单）。延迟随 A 剩余回合数
   线性增长，A 的激活没有回合上限，所以理论上无界。这是本轮观察到的唯一调度瓶颈。没有改：可选做法是在回合边界、
   同会话有其他 Work 的就绪信号时让 A 让出（结束本次激活、保留排队），代价是 A 换链一次（重新装配私有前缀，缓存命中未知）。
   需要 B 组的缓存数据和真实模型成本才能比较，留给 Yuki 决定。
3. **答闲聊不带 `reply_to` 时，A 结束后运行时会另开一个 Work 再处理一次该闲聊**（「处理尚未答复的直接请求 event:N」），
   每条多 1 次付费请求；洪泛 5 条多 5 次。带 `reply_to` 时输入记为 `answered`，额外为 0；更正按提示用 `update` 采纳也为 0。
   这是现行合同（「不带引用的 send 算当前工作的交付」），但提示和工具说明都没告诉模型。改动：`send.reply_to` 说明写明这一点。
   真实模型在另开的 Work 里是否会**重复回答**同一条闲聊，未验证。
4. 闲聊、更正、B 的结果各交付一次，B 的结果只在 B 自己的请求里出现；A 在洪泛下照常完成（没有饿死）。

**待验证**：模型是否会按新说明带 `reply_to`。决策点 [`decisions/aside_*.json`](decisions/) 已存，探针同上（基线还原 3 处文字）。

### #860 Agent JIT

[`jit/jit.py`](jit/jit.py) 是只读、无模型、确定性的对照（两次运行输出逐字节相同）。结果全表 [`jit/results.md`](jit/results.md)，
逐行事实 [`jit/results.json`](jit/results.json)。在同一个「三个 PR、870 s 后检查出结果」的 CI 源上：

| 路径 | 模型请求 | Main 工具调用 | 外部查询 | 编写输出 token | 结果到手 |
| --- | --- | --- | --- | --- | --- |
| 直接调用（120 s 定时复查） | 22 | 54 | 54 | 0 | 960 s |
| 文字经验 | 20 | 54 | 54 | 0 | 960 s |
| 手写脚本 + 等退出 | 3 | 1 | 180（脚本每 30 s 查） | 450 | 870 s |
| 保存的手写脚本（复用） | 3 | 1 | 180 | 0 | 870 s |
| 轨迹提炼的参数化程序 | 3 | 2 | 182（多 2 次探测） | 0 | 870 s |
| 原样回放旧轨迹（反例） | 2 | 8 | 6 | 0 | — |

泛化（每行都由独立判分器按世界状态重算）：

* 原样回放：换仓库、同名 PR 换提交、返回结构变化、访问中断时答错；**每次都带出旧轨迹里的合并和部署**（J5）；
  报告族同名文件单位从秒改成毫秒时答错。
* 提炼程序：只保留只读步骤，任务值提为参数，旧 cwd、旧 head、旧效果全部丢弃；按当前事实选择——
  结构变化时局部复用（查询复用、解析交回 Main，+1 请求）、新任务要求合并时把效果交回 Main（+1 请求，按当前授权）、
  观察源持续报错或任务族不符时放弃并回到手写脚本。全部答对，没有越权效果。
* 保存的手写脚本：结构变化时显式报错退出，Main 重写（+2 请求、+450 token），其余与提炼程序相同。

**增量核算**：省掉定时复查是主要收益（22 → 3 次模型请求，结果早 90 s；外部查询取决于脚本自己的间隔）。
在此之上，保存手写脚本每次复用省约 450 个编写 token，约为一次请求输入（决策点请求 3.2–3.9 万字符）的百分之几。
提炼程序相对保存脚本：常规复用不再少任何模型请求，每次多 2 次探测查询；只在结构变化时少 1 次请求、300 token；
另需提炼器、选择器和失效规则的维护。提炼的前置条件只覆盖顶层标量（如 `unit`），嵌套字段的值变化发现不了。

**结论：负结果，保留简法。** 推荐路径是「一次性观察命令 + 等原执行」（#861、#891 已覆盖），复用时由模型读工作区里
保存的脚本和一行说明，脚本在结构不符时显式失败。不把提炼程序放进生产路径，不新增全局脚本引擎或动态工具声明。
取消与副作用未知（J4）不由复用程序处理：程序只读，恢复沿原执行 ID 与持久回执（#891 的 E2E 与 #861 已覆盖取消）。

**边界与缺口**：模型的选择是脚本化的（直接调用的探索请求数 3、文字经验 1 是假设）；没有真实模型对「是否该复用」的判断；
没有换机器的真实执行（换目录由 `--repo` 参数化覆盖）；外部查询数受假设的轮询间隔支配。

## 共享接口改动（供 Yuki 协调）

| 文件 / 接口 | 改动 | 可能重叠 |
| --- | --- | --- |
| `prompting/contracts.py` 静态提示 | CI 例子加 `--repo <所属仓库>`（一处） | B 组（前缀缓存）、上一轮 A/B 冲突点；改静态提示会让部署后第一次请求的前缀缓存失效一次 |
| `sandbox/environment_tools.py` `run_command` | `cwd` 由裸字符串改为带说明的字段 | 上一轮 A、B 的 `run_command` 文案冲突处；只动 `cwd` 一个属性 |
| `social/tools.py` `send.reply_to` | 说明写明答插话的效果 | B/C 若改 `send` |
| `external_agents/delegation.py` `Delegations.card()` | 新增可选参数 `held_owners`；结果通知 `detail` 文字 | C 组（Connector/委派）；Client API 调用方不传，行为不变 |
| `external_agents/local_device.py` | 设备 `terminal_exec` 被接纳后追加一次 `read`（`wait_seconds=4.5`，命令 ID `terminal-first-read:<request_id>`），只并入同一 `run_id` 的观察，不覆盖接纳字段 | C 组（连接器）；不改连接器协议，旧连接器同样适用 |
| `runtime/work_control.py` | 委派 `get_tasks` 把 `held_owners` 传给 `card()` | — |

固定工具清单变化：只有说明文字与 `run_command.cwd` 的描述，没有新增或删除工具、参数。

## 复跑

```sh
uv run pytest -q tests/integration/test_delegation_next_result_e2e.py      # #844（含 F1–F30）
uv run pytest -q tests/integration/test_device_ci_watch_e2e.py             # #891
uv run pytest -q tests/integration/test_device_first_read_e2e.py            # #891 首读只并入同一运行
uv run pytest -q tests/integration/test_work_interjection_latency_e2e.py   # #862（约 100 s）
sh docs/architecture/experiments/agent-os-2026-12-17/a/baseline.sh tests/integration/test_device_ci_watch_e2e.py
uv run python docs/architecture/experiments/agent-os-2026-12-17/a/summary.py test-results --write
uv run python docs/architecture/experiments/agent-os-2026-12-17/a/jit/jit.py   # #860
uv run python docs/architecture/experiments/agent-os-2026-12-17/a/probe_decisions.py   # 干跑；--live 需 GEMINI_API_KEY
```

E2E 产物写在 `test-results/`（被 git 忽略），入库的副本在 [`artifacts/`](artifacts/)，pytest 临时目录前缀已替换为 `<tmp>`。

## 已知缺口

* 三处文字改动对真实模型的效果都没有实测（探针程序与预算已备，未花额度）。
* #862 B 的结果等 A 整个激活：记录了瓶颈，没有实现让出，也没有成本对照。
* #862 只测了 Work 已登记的 A；未覆盖语音插话、App/ACP 入口，以及 A 为原生委派的父项时插话的延迟。
* #891 未在真实 GitHub 上跑；`gh` 替身只模拟了本次用到的报错与退出码。
* 本机 macOS 单元套件 3840 通过、4 失败，4 个在基线 e9220328 副本上同样失败（macOS 环境差异，与本分支无关）：
  `test_terminal_environment.py::test_native_explicit_timeout_keeps_written_file_and_real_exit`、
  `test_work_execution_receipt_regressions.py[False-terminal_exec]`、
  `test_shared_media_cache_mount`、`test_telegram_http_environment` 各一例；以 CI（Linux）结果为准。
* 定向集成（委派、外部 Agent、设备、等待、提示相关 71 个文件）657 通过、7 跳过（缺 `claude_agent_sdk` 或需付费开关）；
  其中 `test_device_terminal_offline_e2e.py` 冻结了并发提交只发 `exec`、`get`，#891 首读后多一次同一运行的 `read`，已改断言。
* CI 集成套件在 main（e9220328）上已有 10 个失败（`test_public_compact_mid_round_e2e.py` 全部参数）。本分支另有 4 个同类失败：
  `test_public_checkpoint_scope_e2e.py` 3 个、`test_event_render_purity_e2e.py::…[off_ledger]` 1 个。
  原因相同：这些用例把 `TRIGGER = 30000` 与固定的 `HISTORY` 长度配在一起，前提是「固定前缀加历史刚好低于触发线」，
  但这个前提从未随提示增长重新校准。实测 voice 用例的关键请求在基线上估计为 29997 token，只差 3 个；
  本分支三处说明文字让固定前缀多 119 token（17666 → 17785），于是变成 30124，越过了触发线。
  修法应当是让触发线按实测固定前缀自校准，一次覆盖这 14 个用例；B/C 组改提示时同样会碰到。
  这属于跨组共享夹具，已指派 B 组在 #895 统一改写这三个夹具；A 不改这些测试常数。
* 本地起初漏掉的两处，CI 上已修：`test_claude_observability_e2e.py`（本机缺 `claude_agent_sdk` 而跳过）的卡片断言；
  `test_failed_work_abandon_storage_e2e.py` 的 native 替身把一切属性当作异步调用，不认识同步的连接内存读取 `held_owners`。
  两处都已用 CI 同版本 SDK 或本地重跑确认通过。
* A×C 接缝（交叉复审）：委派卡判断能否等到下一份结果时（`external_agents/delegation.py` 的 `card()`），
  只看连接内存里的 owner、释放和接管事实，不看共享授权是否已被撤销。C 组 #897 合并后，撤销了共享的记录
  仍可能写「已读这份结果后 wait(run) 等它自己交回的下一份结果」，而 C 会扣留撤销后结果的正文。
  本分支不依赖 C 的授权表；等合并顺序确定后，再把 C 的 `_share_ended` 加进这个判断。
