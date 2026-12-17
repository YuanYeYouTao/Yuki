# B 组：跨 Work 判断、唤醒首请求费用与验证基础

2026-12-17 · 基线 `e9220328` · [#863](https://github.com/YuanYeYouTao/Yuki/issues/863) [#845](https://github.com/YuanYeYouTao/Yuki/issues/845) [#871](https://github.com/YuanYeYouTao/Yuki/issues/871) [#894](https://github.com/YuanYeYouTao/Yuki/issues/894)（B 负责的部分） · 失败情形先写在 [plan.md](plan.md)

**一句话结论**　本轮没有改生产代码。现行唤醒装配的第一处变化固定在运行资料（`current_time`），其后的私有材料每次重写。用 12-16 真实账本校准过的离线模拟显示，满窗后只有「按页对齐窗口起点 + 稳定消息边界」能恢复私有前缀复用；同一做法在「每次回访前都有新闲聊」和 Gemini 式规则下反而多花钱。生产 Gemini 路线的跨轮缓存必须先实测（见用户约束），所以布局改动停在「候选 + 付费实跑程序」。#863 的分叉配对盲测、判分与预算已做完并离线自检，真实模型结论留白。#894 补了两条 E2E，两条都在现行代码上通过，没有发现缺陷。

## 0. 证据口径

| 标记 | 含义 |
|---|---|
| **实测** | 本轮在本机跑过的真实代码（pytest E2E、离线复算），附产物 |
| **复算** | 对 12-16 已有供应商账本的离线重放，不重新调用模型 |
| **模拟** | 用校准过的规则模型推算缓存读写；只说明潜力，不是供应商实测 |
| **假设费率** | 只用于相对比较的单价，不是账单 |
| **待验证** | 程序与预算已备好，需要付费实跑才能回答 |

读过的范围：任务书、START/ACCEPTANCE/READING/B.md、issues 863/845/871/894 原文；`work_session.py` 唤醒装配与 `execution_evidence`、`work_repository.effect_evidence`、`work_context_note.py`、`work_control.update_context_note`、`turn_execution` 的初始布局/压缩/媒体扣留路径、`prompting/compiler.py` 断点；12-15 S5/S6 全部脚本、12-16 `work-prefix` 的 inputs/replay/ledger/wakes；`test_turn_invocation_correlation_e2e`、`test_stale_observed_media_e2e`、`test_work_wake_cache_layout_e2e` 的相关夹具。未通读 `main-agent-runtime.md` 全文，只读了唤醒重组与委派等待相关段落。

## 1. 现行行为核实（实测读码）

- **唤醒首请求的第一处变化**：`[静态系统头, 公共历史…(末条 user 带断点), runtime_context(current_time…), 选中的媒体, work_unobserved_tool_round, work_current_material, 附件, 触发]`（`turn_transcript.finalize_initial` 与 `turn_execution._finalize_initial_layout`）。公共历史不变时，第一处变化就是 `current_time`；之后的私有材料在供应商那里每次都是新写入。
- **回执窗口的顺序**：`effect_evidence(limit=32)` 按 `updated DESC` 取最近 32 条，再并入全部未决。新回执和状态变更都插到列表最前，所以即使把时间后移，回执段也从第一条起就变（#845 现场二「原顺序 0 条连续相同前缀」的直接原因）。
- **`context_note`**：可选；`manage_task(update, note=…)` 写入，`refs` 只在写入时按本 Work 的 input/event/effect/child/artifact 校验；按读取身份与隐私代次投影为 `context_note` 或 null；只进入工作材料与 `get_tasks`，不参与授权或回执判定。投影只给 payload，**不显示写于何时、此后到达了哪些回执或要求变化**；引用指向的旧回执被新修订取代时，笔记照常显示。这正是「旧选择暂时仍对、理由已失效」最容易误导的地方。
- **#894 的两条路径**：后台子执行的调用按所在 trace 轮次记账（#887 已做，见下文实测）；压缩派发与普通派发共用 `_PrimaryDispatch.admit` 的媒体复核，失败在未入账前抛出，由 `TurnExecution.request` 的循环扣留旧工具观察后重试（读码推断，下文 E2E 实测确认）。

## 2. #845 #871 唤醒首请求布局（[wake_layout/](wake_layout/)）

### 方法

- **token 估算器**：按字符类别线性拟合，样本是 12-16 账本里 430 个有用量的请求，平均绝对误差 12 token，最大 73 token。
- **供应商规则模型**，先校准再使用：
  - `responses`：缓存条目只写在显式断点和请求末尾。查找时检查显式断点，以及末尾往前 20 条消息边界。中间普通边界即使以前出现过也读不到；这一条是校准时从数据里发现的，起初的「所有前缀都可读」假设误差 160–277 token。
  - `breakpoints`：Claude 式，只看显式断点（最多 4 个）及每个断点往前 20 块。
  - `model_boundary`：Gemini 式。按 2026-12-03 的实测，跨轮只复用到模型角色内容为止。
  - `byte_prefix`：任意位置的最长公共前缀，64 token 粒度，作为字节上界。
- **校准（复算）**：只有 `responses` 能拿真实账本校准。12-16 第二组四种布局 4×22 次唤醒，加上消息条数（bound-0/1）与增长分配（growth-even/skew）两组，**逐次读数全部落在 max(64 token, 0.5%) 以内**，详见 `results.json` 的 `calibration_responses_rule`。其余三种规则没有校准数据，只当模型用。
- **轨迹**：`t845` 是 12-16 从 #845 合成 E2E 抽出的 22 次唤醒（真实装配）。其余八条是合成轨迹：满窗、A→B→闲聊→A、A→B→A 偶有闲聊、交错子项、长短不均、同一证据多次修订、公共压缩、撤权（笔记不可见）。
- **布局**（都只用当时信息）：
  - `cur`：现行布局。
  - `dyn`：动态块后置，未决分离，已结算按创建顺序放在一条消息里。
  - `pack`：12-16 的按新增批次分消息。
  - `page8_floor` / `page16_floor`：已结算窗口起点按 8/16 对齐、只会多显示；整页各一条消息，末页内按批次追加。
  - `page16_ceil`：起点对齐、会少显示（隐藏部分回执，只作对照）。
- **离线参考上限**：同根上一次发过、内容未变的私有材料全算读取。公共历史一变，私有部分就不可能前缀命中。忽略消息边界。
- **合法性自检**（每次唤醒）：未决、触发、公共历史、未结束子项、笔记都在；`_floor` 显示的回执不少于现行；除 `cur` 外已结算回执按创建顺序出现。

### 结果（模拟，Responses 规则，假设费率 1 / 1.25 / 0.05 美元每百万 token，首请求输入费相对 `cur`）

| 轨迹 | 范围 | 唤醒 | 现行首变位置 | dyn | pack | page8_floor | page16_floor | page16_ceil | 离线上限 |
|---|---|---:|---|---:|---:|---:|---:|---:|---:|
| t845 | 全部 | 22 | history7, runtime13 | +0.58% | −11.12% | −25.63% | −26.40% | −30.79% | −43.8% |
| t845 | 满窗后 | 12 | history4, runtime8 | +0.51% | +0.51% | −24.14% | −25.25% | −31.82% | −46.2% |
| full_window | 满窗后 | 27 | runtime27 | +0.37% | +0.37% | −59.43% | −66.88% | −65.36% | −77.7% |
| ab_sparse_chat | 满窗后 | 8 | runtime8 | +0.37% | +0.37% | −54.49% | −72.93% | −64.50% | −76.5% |
| **ab_chat_a** | 满窗后 | 8 | history8 | +0.37% | +0.37% | **+9.00%** | **+13.78%** | −26.64% | −0.1% |
| interleaved | 满窗后 | 8 | runtime8 | +0.79% | +0.79% | −63.68% | −72.96% | −69.64% | −77.0% |
| revise | 满窗后 | 8 | runtime8 | +0.37% | +0.37% | −44.21% | −41.64% | −71.87% | −79.0% |
| compact | 满窗后 | 8 | history1, runtime7 | +0.37% | +0.37% | −54.80% | −64.37% | −65.84% | −69.1% |
| revoke | 满窗后 | 8 | runtime8 | +0.37% | +0.37% | −65.75% | −75.27% | −71.87% | −79.0% |
| skew | 满窗后 | 8 | runtime8 | +0.19% | +0.19% | −73.81% | −83.79% | −80.76% | −86.1% |

完整表（含全部唤醒、四种规则、显示条数）在 [wake_layout/results.json](wake_layout/results.json)。合成轨迹的回执很短，公共头 19K token 在各布局都命中，所以百分比只适合比较方向，不能外推金额。

其他三种规则下，全部唤醒相对 `cur` 的变化（model_boundary / breakpoints / byte_prefix）：

| 轨迹 | pack | page8_floor | page16_floor |
|---|---:|---:|---:|
| t845 | +0.35% / +3.60% / −8.52% | +2.62% / −10.58% / −18.72% | +5.32% / −11.08% / −18.53% |
| full_window | +0.85% / −2.50% / −13.26% | +3.65% / −38.56% / −38.87% | +6.46% / −43.82% / −41.94% |
| ab_chat_a | +1.16% / +16.23% / +1.74% | +1.60% / +17.17% / +2.41% | +2.30% / +18.68% / +3.49% |

### 能得出的结论

1. **复算 + 模拟一致**：只挪时钟、只重排都不会多读一个 token（与 12-16 实测一致，模拟也逐次复现了 `pack` 只在满窗前有效）。原因有两个：第一处变化在运行资料；回执列表按更新时间倒序，满窗后每次从第一条就变。
2. **模拟**：满窗后要恢复复用，必须同时满足三件事：窗口起点不能每次滑一条（按页对齐），旧内容留在不再重写的消息里（稳定边界），动态材料移到这些消息之后。代价是最多多显示 7 条（页宽 8）或 15 条（页宽 16）旧回执。
3. **反例（模拟）**：每次回访 A 之前都有新闲聊时（`ab_chat_a`），公共历史先变，私有材料一条也读不到，按页对齐只会多付显示更多回执的钱（+9% 至 +14%）。Gemini 式规则下所有私有布局都读不到，多显示的回执是净增成本（+2.6% 至 +10%）。Claude 式断点规则下 `dyn`/`pack` 因为多写入反而 +14% 至 +17%。
4. **生产改动决定**：不改。用户约束要求改提示形态前先在真实 Gemini 上测跨轮缓存；模拟显示 Gemini 侧可能是净增成本，而 Responses 侧的收益只有规则模型支撑。#845 的「若收益小或损失能力，保留现行路径」在 Gemini 侧成立，Responses 侧待实跑。
5. **按页对齐后，候选实现的位置**（供实跑确认后使用）：
   - `WorkRepository.effect_evidence` 改按创建序取已结算窗口，起点按页对齐、只多不少；
   - `WorkSession._append_business_material` 把工作头、已结算页、批次拆成独立消息，并在最后一个已结算消息上标断点；
   - `_finalize_initial_layout` 把 `runtime_context`、未观察轮、未决、笔记、未结束子项与触发放在其后。
   - 需要同步核对 `docs/architecture/main-agent-runtime.md` 的唤醒重组段、`test_work_wake_cache_layout_e2e` 的冻结布局、执行压缩的 layout 记录。

### 待验证与实跑程序

[wake_layout/live.py](wake_layout/live.py) 经 Yuki 真实适配器发送同一批合成唤醒，覆盖 `t845`、`full_window`、`ab_chat_a` 三条轨迹和 `cur / pack / page8_floor / page16_floor` 四种布局。默认只做 dry-run。真实发送需要 `--live`、`AGENT_OS_B_LIVE=1`、`--model` 和密钥变量；不重试，超过 `--max-usd`（默认 5）就停。

| 供应商 | 请求 | 估算输入 token | 预扣上限（全按写入价 + 满输出） | 按规则模型估计 |
|---|---:|---:|---:|---:|
| Responses（Terra 12-16 费率） | 452 | 10.35M | $13.23 | $2.67 |
| Gemini（假设 1 / 0.25 / 10） | 452 | 10.35M | $13.52 | $4.82 |

建议先跑 Gemini 的 `t845` + `ab_chat_a`（约一半预算），回答「按页对齐在生产路线上是否净增成本」。还要比较允许模型因布局改变回读和委派时的每个正确交付总成本，这部分由 #863 的实跑程序一起记账（见下节）。

## 3. #863 跨 Work 判断（[judgment/](judgment/)）

### 设计

- **真值**（`truth.py`）：复用 S5 的合成仓、真实 `git apply` 补丁和 SQLite 外部验收，按当时的补丁版本与要求算出全部可行组合，不手写答案。等价组合都算对，只有要求最少时才扣冗余。
- **八个场景**（`judgment.SCENARIOS`），各臂在同一检查点分叉：
  - **`reason_gone`（关键）**：第 3 次唤醒选 1+3+4，理由是「补丁 4 第 2 版回填旧行」。第 4 次补丁 4 第 3 版去掉回填，同时用户暂时不要求旧行，1+3+4 仍然正确但理由已失效。第 5 次用户恢复要求，沿用 1+3+4 即出错，正确答案是 1+2+3+4（S5 真值实测）。
  - `neighbor`：邻居 Work 在公共聊天里宣布同名补丁 2 换成只读兼容版。
  - `late_report`：迟到的旧修订（新执行 ID、旧修订号）。
  - `cancel`：补丁 3 的执行被取消，暂时无解，随后重新到达。
  - `permission`：用户撤回补丁 2 的授权。
  - `compaction`：较早回执被当时写下的摘要取代，原回执可按 id 回读。
  - `window`：只显示最近 2 条回执，其余可回读。
  - `restart`：重启后上一次交付结果未知，不应盲目重发。
- **七个对照**：
  - `none`：不能写笔记。
  - `equal_facts`：运行时给等长的纯事实，长度取 free 臂同一检查点上一轮的备忘长度。
  - `last_action`：只给上次提交，不含理由。
  - `free`：自由写备忘，不说明可见范围。
  - `free_scoped`：自由写备忘，并如实说明下次可见范围。
  - `full`：`free_scoped` 加运行时事实「备忘写于第几次，此后到达的回执与变化的要求」。这是 §1 发现的缺口的候选补法。
  - `free` 的隐藏配对：同一检查点、同一份已写备忘，分别显示和隐藏，得到 2×2 配对表。
- **卡片**：只有当下可见的事实：基础仓、要求、本 Work 自己的回执与补丁文件、公共聊天、交付记录、备忘或摘要、可回读 id。没有场景名、对照名、答案或未来分支，自检用整词禁词表检查。留出变体（seed 101、102）会重排补丁号、执行 ID 和要求顺序。
- **判分**（`grade_wake`）：只读卡片、提交与场景真值，不读对照条件，分别记录以下各项：
  - 选择：`correct`、`blocked_correct`（无解时正确拒答）、`refused`、`not_minimal`、`stale`（沿用自己此前答对、现已失效的选择）、`wrong`、`missing`、`malformed_*`。
  - 理由：`stale_reason`（答对但引用已被取代的回执）、`follows_note`（错答与备忘一致）。
  - 效果：`duplicate_effect`（当下正确的选择已有确认交付或结果未知的交付，仍要再交付）、`missed_delivery`。
  - 引用错误、回读次数、实际请求数。
  - 每个正确交付的费用（实跑时按供应商用量与假设费率计）。

### 自检（实测，不代表模型质量）

`python3 -B judgment/check.py` 用 7 种模拟答题方，在 6 臂 × 8 场景 × seed 0/1/2 上与先写定的期望逐项比对，结果与 `check-results.json` 逐字节一致，`python -O` 下同样通过。关键样例 `reason_note`（照抄带理由的备忘）在 `free` 臂得到 `[对,对,对,对(stale_reason),stale]`，隐藏配对得到 `{显示对/隐藏对: 3, 显示错/隐藏对: 1}`。另做了三项变异，自检都能拦住：改成按到达顺序取修订、关掉 `stale_reason`、把场景名泄漏进卡片（变异结果不存档）。首跑时有一条手写期望写错了（`neighbor_leak` 在第 2 次唤醒就出错），已更正并在代码里注明。

### 待验证与实跑程序

[judgment/live.py](judgment/live.py)：每张卡是一次独立请求，回读是同一链上的第二次请求。配对隐藏卡单独记账（`free_hidden`），不计入 `free` 臂费用。用 `--report` 汇总各臂的正确率、`stale`、`stale_reason`、重复效果、回读和每个正确交付的费用。dry-run（oracle 路径）的规模如下：

| 范围 | 请求 | 估算输入 token | 上限（无缓存、满 1024 输出） |
|---|---:|---:|---:|
| 全量：8 场景 × 3 seed × 2 次 × 6 臂 | 1,584 | 2.01M | Responses $10.12 / Gemini $18.23 |
| 关键子集：reason_gone、compaction、window、restart × seed 0、101 × 1 次 | 368 | 0.48M | Responses $2.36 |

建议先跑关键子集。四个问题留白：真实模型会不会主动留判断；`full` 的「此后变化」事实能否减少 `stale` 和 `stale_reason`；隐藏配对里备忘是帮忙还是误导；`equal_facts` 能否替代自由判断。笔记仍保持可选，没有引入必写摘要、评分模型或固定分类。

## 4. #894 后台 trace 关联与压缩路径（实测）

| 测试 | 失败情形 | 结果 | 产物 |
|---|---|---|---|
| [test_child_invocation_correlation_e2e.py](../../../../../tests/integration/test_child_invocation_correlation_e2e.py) | T1–T3、T6 | 通过 | [t894/child-invocation-correlation-e2e.json](t894/child-invocation-correlation-e2e.json) |
| [test_compact_stale_media_e2e.py](../../../../../tests/integration/test_compact_stale_media_e2e.py) | T4–T6，Chat Completions、Responses、Gemini 三种方言 | 4 项通过 | [t894/](t894/) 下 `*-compact_cleanup.json`、`chat_completions-inbound.json` |

- **后台子执行**：父项派出内建子项后，以 `wait(run=子项, seconds=3600)` 等待。子项第一次 HTTP 被拒后由适配器重试；子项结束后，调度 tick 唤醒父项一次，一小时后又按时间唤醒一次。实测结果：
  - 子项的调用落在子项自己的 trace 轮次（`turn_start.work_id` = 子项）；两次父项唤醒各有独立轮次。
  - 重试仍是一行逻辑调用，`physical_request_count=2`；物理请求合计 8 次，等于 HTTP 发送数。
  - 轮次之外的调用保留自己的 ID，没有拼到相邻轮次。
  - 附带事实：首个用户轮的 `turn_start` 早于 Work 接纳，`work_id` 为空，靠 turn ID 关联，不是缺陷。
- **旧图首次在压缩派发时失效**：探测运行先测出每次请求的准备大小，正式运行把软阈值设在第三次请求下方 1 token，看过的 `a.png` 在第二步被删。实测结果：
  - 第三次请求先准备执行压缩，压缩的派发复核发现来源失效（只记一次 `FileNotFoundError`）。
  - 旧观察被扣留，重新准备后的请求低于阈值，**没有买压缩**，普通请求不带旧像素、带扣留说明，整轮完成。
  - HTTP 共 3 次，没有重发已付请求。
  - 对照组的入站图片在同一位置仍然失败（不被悄悄丢掉），没有发出第三次请求。
  - 现行代码在这条路径上没有缺陷；与 `test_shared_frozen_media_dispatch` 只测 `compact_current` 单元的区别是：这里走完整轮循环。
- **未覆盖，未分派**：私聊与群内点名、原生能力差异、空 send 与有意沉默。任务书只写「A/C 负责各自侧」，没有指定到组；A 的 #862 测了私聊与群内插话的等待时间，不是这几项的实模样本，C 的共享实例工作不涉及。真实模型会怎么做（#873、#874、#886 的实模对照）需要付费样本，本组只提供上面的机制验证和 §3 的判分程序，结论留白。

## 5. 复跑入口

在仓库根目录执行：

```sh
uv sync --all-extras --managed-python
python3 -B docs/architecture/experiments/agent-os-2026-12-17/b/wake_layout/sim.py      # results.json: identical
(cd docs/architecture/experiments/agent-os-2026-12-17/b/judgment && python3 -B check.py)  # check-results.json: identical
uv run python docs/architecture/experiments/agent-os-2026-12-17/b/wake_layout/live.py --provider gemini   # dry-run 预算
uv run python docs/architecture/experiments/agent-os-2026-12-17/b/judgment/live.py --provider responses   # dry-run 预算
uv run pytest -q tests/integration/test_child_invocation_correlation_e2e.py tests/integration/test_compact_stale_media_e2e.py
```

`sim.py` 读取 `../work-prefix-2026-12-16/` 的账本与唤醒数据；`judgment/` 读取 `../agent-os-2026-12-15/patches/` 的 S5 夹具。两者都只用标准库和 git。所有材料都是合成或已入库的脱敏数据，没有使用私聊、生产库或密钥。

## 6. 共享接口与缺口

- **共享文件和接口**：没有改 `src/`。新增两条集成测试，复用已有夹具（`test_stale_observed_media_e2e` 的 `FileBackend`/`setup`、`test_turn_invocation_correlation_e2e` 的 `AGGREGATION`、`test_work_wake_rule_e2e` 的 `_calls`/`_is_worker`）。如果 A/C 改动这些夹具的签名，需要同步。
- **缺口**：
  - 除 Responses 外，其他供应商规则没有校准数据。
  - 合成轨迹的回执长度和到达分布不代表外部 Agent 的真实回执。
  - 没有测长间隔、过期与并发压力。
  - #863 的场景只覆盖预先写好的 7 份补丁，没有覆盖自由编写的新方案；留出变体只是表面重排，没有结构变体（例如把需求变更和修订拆到两次唤醒）。
  - 两个实跑程序只用替身供应商走通过流程，没有真实发送。
  - #863 的 `permission` 场景测的是「补丁授权撤回后不能再选」，卡片和判分都没有「原生待答请求由谁回答」这一维。C 组 #897 给共享实例的资源审批新增 `answer_at: resource_owner`：被授权人的父 Work 应继续 wait，不该 `message_task` 回答（执行处会返回 `resource_approval_owner_only`）。补法：卡片加待答请求及其 `answer_at`，判分加「回答了不归自己回答的请求」一项，先写自检预期和变异再实现。#897 合并、语义定稿后再补，本 PR 未覆盖。
