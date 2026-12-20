# Agent OS 2026-12-17 · C 组：共享执行实例、跨 Work 浏览器页与最小通信

议题：#864、#865、#866（群内按成员共享专用外部 Agent 实例）、#893（跨 Work 选择已有浏览器页）、最小通信评估。
基线：`main@e9220328`（Yuki）、`main@2fce4c7`（Yuki-Desktop）。资料来源：`agent-os-20261217` 包内 issue 快照与 C.md，均为公开 issue 原文；本目录不含私聊、生产数据或真实身份，所有人物、群和设备都是测试夹具生成的合成身份。

证据等级分四类，下文逐条标注：**真实运行**（真实进程/浏览器/容器）、**协议替身 E2E**（真实 TLS WebSocket、真实 SQLite、真实 Work 工具，原生 Agent 是显式协议替身，不调用模型）、**脚本模拟**（确定性脚本代替模型做选择）、**离线推算**（按代码路径计数）。本组没有任何供应商模型调用。

## 1. 共享专用实例（#864 #865 #866）

### 先列的失败情形

写在 [E2E 文件头](https://github.com/YuanYeYouTao/Yuki/blob/ff30f7056e29997a0011cd0bccab99c104395173/tests/integration/test_shared_agent_instance_e2e.py)，实现前确定：

| 编号 | 失败情形 |
| --- | --- |
| S1 | B 在群 G 看不到共享项；C、B 在 G2、A 自己看到；共享项带出设备 ID、本地实例 ID 或设备能力 |
| S2 | 本机直接运行（`isolation: none`）或未声明专用的实例可以发布；非机主能发布；非群成员可被授权 |
| S3 | 共享委派沿用 B 本人的完全访问默认；更宽的 scope、指定会话、fork、观察、模型或 cwd 被接受 |
| S4 | C（同群）或 B 在另一群能用共享引用发起 |
| S5 | 到达 A 电脑的 prompt 多于委派 brief |
| S6 | 资源审批唤醒 B 的父 Work、让 B 的 wait 被拒、能被 B（工具或桌面）回答；A 的桌面看不到；A 的回答写出两次 |
| S7 | 业务提问交给 A 而不是 B 的 Work |
| S8 | B 能列出或读取共享实例上的会话，或指向 A 自己的运行 |
| S9 | 同一 Work 不能同时用 B 自己的实例和共享实例；A 自己使用该实例的路径改变 |
| S10 | 撤销前已登记未写出的输入被写出；撤销后仍接受新输入；待审批挂起、父 Work 空等；迟到正文进入父 Work；撤销宣称进程已停；重新授权复活旧委派 |
| S11 | 环境替换后授权仍有效；改名或短暂离线让授权失效 |
| S12 | 操作的 actor 不是 B，或没有记录授权 |

### 设计取舍

- **一条可单独撤销的关系**：新表 `external_agent_grants`（迁移 0179）只表达「机主 A 允许 Person B 在 SpaceBinding G 对实例 I 新建委派」。没有群成员等级、没有按人切换工具清单，主工具声明不变（`start_subtask` 的 `executor.agent` 改填授权 ID）。
- **真实隔离而不是 cwd**：连接器按操作系统事实报告 `isolation`（`container`/`vm`/`none`），机主再显式声明该环境专用；两者都满足才可发布。指纹 = 环境 ID + 实例来源哈希，换容器/虚拟机或改实例来源即 `environment_changed`，改名与离线不影响。
- **执行处按事实重核**：授权核验集中在 `AgentRepository.authorize`（机主路径不变；被授权人必须带着由委派记录推出的 `GrantUse`）。新输入（prompt/queue/steer/respond）要求授权此刻有效；cancel/detach 只要求该记录确实经过此授权，所以撤销后仍能停止和清理。`dispatchable` 在写出前再核一次，撤销后的已登记输入不写出、回执 `executed: false`。
- **只开新委派**：共享项不能指定会话、fork、观察、模型、cwd、设备；scope 默认取发布范围，按次只能收窄。被授权人只能触达本委派打开的原生会话和本记录的操作。
- **回调按接收人分开**：`permission` 是资源审批，归机主（`answer_at: resource_owner`），不唤醒父 Work、不阻止 wait，B 的工具和桌面直答都被拒；机主在桌面 `/agent-shares/requests` 只看到工具名、原生请求和选项，用一次消费的 respond 回答。`question` 是业务选择，照旧交 B 的 Work。
- **撤销**：立刻停新输入；待审批以 deny 回答；每个在途委派的父 Work 收到一次 `external_agent_share_ended`；可选 stop 只是发原生 cancel，结果看原回执，不宣称已停。迟到结果按原操作结算但正文不转交，时间线隐藏撤销后的原生事件。重新授权是新 ID，旧记录仍认旧授权。
- **归属**：操作 actor 仍是 B（发起人），`source_json.grant_id` 指向授权（资源归 A、实例 I），模型用量沿原操作回执；未报告的保持未知。

### 结果（协议替身 E2E）

复跑：`uv run pytest tests/integration/test_shared_agent_instance_e2e.py -q`，产物 `test-results/shared-agent-instance-e2e.json`，本次快照 [shared-agent-instance-e2e.json](shared-agent-instance-e2e.json)。S1–S12 全部按预期：

- S1：B 在 G 的目录只有 `agent/allowed/driver/online/provider/scope/shared_name/state` 八个键；C、B 在 G2、A 的 `shared` 都为空。
- S2：本机实例发布被拒 `share_environment_not_isolated`，非机主 `not_found`，同 `request_id` 重放返回原授权。
- S3/S5：六种越权参数全部拒绝；到 A 电脑的 prompt 只有 `prompt`（即 brief）与发布范围 `scope`；按次收窄生效；B 自己实例仍是完全访问默认。
- S6/S7：资源审批后父 Work 输入 0 条、记录 `waiting_external/resource_owner_approval`、B 的 wait 成功；B 工具与桌面直答都 `resource_approval_owner_only`；C 列表为空、作答 `not_found`；A 回答一次写出 1 个 respond，再答 `request_already_answered`。业务提问唤醒 B 的父 Work，A 的待审批列表为 0。
- S9：同一 Work 下三个子项（共享、收窄共享、B 自己实例）；A 自己的委派仍是 `yuki_or_user` 与完全访问。
- S10：未写出的 prompt 回执 `executed:false`、设备未收到；1 个待审批被 deny；cancel 已发，撤销结果不含「已停止」；迟到正文不在结果与时间线中；撤销后新建与追加都是 `share_revoked`，重新授权后旧引用和旧记录仍是 `share_revoked`。
- S11：改名后 `active`，离线时 `active`（发起的委派按 `device_offline` 失败，未派发），环境指纹变化后 `environment_changed`，新委派 `share_environment_changed` 且零 prompt 写出。

### 交叉复审后的修复（S13–S15，先写失败情形再改）

- **S13 撤销时有多条待审批**（blocker）：原先每条 deny 都用 `{request_id}:deny`，第二条撞上 operation ID，返回 409 `external_agent_request_conflict`，第二条审批没被拒，stop 也没执行；修复前用例复现了这个 409。改为 `{request_id}:deny:{permission_id}` 后：两条都被拒、写出 2 个 deny，cancel 已发，撤销后机主待审批为 0。
- **S14 撤销后的提问**：撤销后到达的 question 不再原文转给父 Work，只告知一次 `withheld: share_revoked` 的卡片，记录不进入 `waiting_user`。撤销前已在等回答的提问，撤销时记录移回 `waiting_external`（`reason=share_revoked`）。`pending_requests` 对已撤销的记录只保留 `resource_owner` 项，所以父项的 wait 不会再等一个所有 respond 都会被拒的回答。修复前用例在 `answerable_after == ['yuki_or_user']` 处失败。
- **S15 查询与事务**：新增表达式索引 `ix_external_agent_operations_grant (json_extract(source_json,'$.grant_id'), work_id)`，在迁移 0179 和 ORM 中各建一份。机主视图、stop、机主待审批、撤销通知都按它查；撤销通知先在 reader 里找出在途记录，写事务只按主键回查。机主待审批只读未结束的记录，每条在途记录读一次 `pending_requests`。E2E 记录了三类查询的 `EXPLAIN QUERY PLAN`，都是 `SEARCH … USING (COVERING) INDEX ix_external_agent_operations_grant`。经真实迁移（`yuki init-db` 到 0179）建出的库，查询计划相同。
- **规模实测**（[grant_index_scale.sql](grant_index_scale.sql)）：20 万条操作、50 条带授权，按授权查走索引 0.06 ms，强制全表扫描（`NOT INDEXED`）33.6 ms，两者结果都是 17 行。
- **其他**：
  - 非新输入的分支（cancel/detach）也核对 actor 是被授权人。
  - `browser` 说明补回「tab_not_found 会附全部标签页」。
  - `/agent-shares*` 的响应改为具体模型（`AgentShareOverview`、`PublishedAgentShare`、`AgentShareRevocation`、`AgentShareStop`、`AgentShareRequests`、`AgentShareAnswerReceipt`）。
  - 被授权人卡片状态行写明「在等机主审批一项资源请求（只有机主能在桌面回答，桌面不会主动提醒）」；撤销后写明「机主已撤销这项共享」。

### 真实隔离证据（真实运行）

[isolation_probe.py](isolation_probe.py) 调用连接器自己的 `environment.isolation()`，并尝试读取一个只在主机临时目录里的哨兵文件与机主家目录：

| 运行位置 | isolation | 证据 | 哨兵可读 | 家目录可列 |
| --- | --- | --- | --- | --- |
| macOS 主机（[结果](isolation-host.json)） | none | — | 是 | 是 |
| 一次性 Docker 容器，`--network none`、只读挂载连接器源码（[结果](isolation-container.json)） | container | `/.dockerenv` | 否 | 否 |

复跑：

```bash
SENT=$(mktemp -d)/host-only-sentinel; echo private > "$SENT"
cd packages/yuki-agent-connector
uv run python ../../docs/architecture/experiments/agent-os-2026-12-17/c/isolation_probe.py "$SENT" "$HOME"
docker run --rm --network none --entrypoint python -v "$PWD/src:/connector:ro" \
  -v "$PWD/../../docs/architecture/experiments/agent-os-2026-12-17/c:/probe:ro" <任一含 Python 3.12 的镜像> \
  -I -c "import sys; sys.path.insert(0,'/connector'); sys.argv=['p','$SENT','$HOME']; exec(open('/probe/isolation_probe.py').read())"
```

### Desktop 面板（Yuki-Desktop 分支 `fix/agent-os-c-desktop`）

设置 → 这台电脑 下新增「共享給群成員」：机主的发布表单（只列宣告专用且隔离的实例，成员不含本人）、已发布共享（对象、群、状态、范围、运行回执、单个运行停止、全部停止、撤销并可选同时停止）、等待机主审批（沿用 `NativeRequest`，只给一次性选项）、他人共享给我的（只读）。每条命令按内容持有一个请求 ID，回复丢失时再发同一命令沿用原 ID。Client API < 18 的服务器不请求、不显示。

复跑（在 Desktop 仓）：

```bash
CI=1 YUKI_E2E_OUTPUT=/tmp/c-desktop-e2e npx playwright test tests/e2e/agent-shares.spec.ts
npx vitest run tests/unit/connections.test.ts -t "share|Client API 18|refuses"
```

F1–F9（失败情形写在 spec 开头）8 个用例全部通过；每个用例的调用记录与截图在 [desktop/](desktop/)。关键事实：F3/F4 被拒后改名再发是新请求 ID（[记录](desktop/F3-F4-published.json)）；F5 撤销回复丢失后再发沿用同一 ID，服务端只应用一次（[记录](desktop/F5-revoke-retried.json)）；F6 只发出被点运行的 `operation_id`；F7 勾选后才带 `stop: true`。

**复审后（Desktop）**：
- 面板打开时，收到服务器 SSE 的 `refresh` 提示就重读共享和待审批，不轮询。新增 F10：没有提示时 1.5 秒内零读取；提示到达后，新审批随即出现。去掉订阅后 F10 失败。
- 文案写明审批请求不会主动通知。
- 用本分支导出的 OpenAPI 生成类型，核对 Desktop 手写类型，发现两处不一致：`instances[].environment` 应是任意对象；`requests[].operation_id`、`request`、`options` 是必有字段。修正后可以互相赋值。
- Desktop 合同仍固定在 revision 15：#897 合并后改固定到 main 的合并提交，再用生成类型替换手写类型。现在固定到分支提交，squash 合并后那个提交可能不复存在。

### 未验证（需要真实隔离条件或额度）

- **真实驱动在专用环境里跑完一次共享委派**：容器里没有运行真实 Codex/Claude（需要专用执行账号与付费额度），所以「Codex 在容器里只能看到容器内文件」只由上面的容器边界证据间接支持，未用真实驱动实测。
- 容器内进程以 root 运行（uid 0）；专用环境的账号、出网和挂载策略由机主部署决定，连接器只报告边界类型，不审计容器配置（例如挂载了主机家目录的容器仍会报 `container`）。这是「机主声明专用」必须存在的原因，也是剩余风险。
- 虚拟机检测（`cpuinfo hypervisor`、`kern.hv_vmm_present`）未在真实 VM 中运行；Windows 一律报 `none`。
- 人物合并、账号转给他人：授权按 `same_person_id` 核验，沿用现有归并语义，本轮 E2E 未单独构造合并/转移场景。
- 群内 C 插话进入 B 的 Work 时，模型是否会代 C 回答业务提问取决于模型；运行时只保证 C 自己不能用共享、不能在桌面答审批。
- Desktop 面板只在假服务端夹具上实测（上节），未与真实后端联调；Desktop 合同仍固定在旧后端提交（revision 15），共享相关类型为手写，需后端合并后重新固定合同再换成生成类型。
- 群内公开结论的 `send` 回执：沿用原 Work 的 send，本轮 E2E 未发群消息。
- **审批不推送给未打开面板的机主**（评估后不做）：推送需要服务端在每次提交的同步快照里多一次查询（机主授权的最新审批事件），新增流事件，再由 Desktop 主进程发系统通知。这会给生产环境每次提交、每台在线 Desktop 增加读取。本轮只做两件事：被授权人一侧的卡片写明在等机主审批，B 的 Yuki 可在群里提醒机主；面板打开时按推送刷新。是否做推送留给 Yuki 决定。
- **A×C 卡片措辞**（已在合并 A 分支时解决）：A 的 `card()` 在 `held_owners` 那段判断「能否等到下一份结果」，现在共享已撤销（`_share_ended`）时这一判断不成立，卡片走「它不会自己交回下一份结果，wait(run) 按现有终态满足」，并保留 C 的「机主已撤销这项共享…」。E2E S16：原生进程仍持有该运行的持有者并声明 followup，撤销前卡片写「等它自己交回的下一份结果」（正向对照），撤销后改为不会交回；去掉这个条件后 S16 失败。
- 撤销后才到达的 permission 仍交机主审批（机主的资源由机主决定）；撤销时已在等的审批会被统一拒绝。如果机主没有选择同时停止、也不处理，原生运行会停在那条审批上，直到机主停止或被授权人 cancel。

## 2. 跨 Work 选择已有浏览器页（#893）

**问题**：另一个 Work 想继续看已有页面时，候选页只能靠先省略 `tab` 失败一次（`tab_not_found` 附列表）才拿到。

**改动**：复用现有只读工具 `get_environment`：Yuki 自己环境增 `browser_tabs`，本人电脑增 `browser{browser, tabs}`（连接器 0.10.9 在 CDP 线程上读，可接上前一个连接器进程留下的 Chrome，绝不启动 Chrome）。工具声明只改说明文字，不加参数或动作。省略 `tab` 的归属规则不变。

**实验（真实 Chrome + 脚本模拟选择）**：[tabs_893.py](tabs_893.py) 用连接器自己的 `BrowserHost` 驱动 headless Chrome（临时 profile，不碰本人浏览器）。W1 打开页面，W2 要接着看用户点名的那一页；「probe」是旧路径，「read」是新路径。结果 [tabs-893-results.json](tabs-893-results.json)：

| 场景 | 候选 | probe 额外失败 | read 额外失败 | 选中正确页 | 之后 W2 省略 tab | W1 省略 tab |
| --- | --- | --- | --- | --- | --- | --- |
| 一页 | 2（含无主 about:blank） | 1 | 0 | 是 | `tab_not_found` | 仍是自己的页 |
| 同标题两页 | 3，标题重复 | 1 | 0 | 是（按 URL 区分） | `tab_not_found` | 仍是自己的页 |
| 已关闭页 | 2，不含已关页 | 1 | 0 | 否（应 open 新开） | `tab_not_found` | 仍是自己的页 |
| 空浏览器 | 0，`browser: stopped` | 旧路径会先启动 Chrome（读代码，未执行） | 0，未启动 Chrome | — | — | — |
| 两个 Work 各有页 | 3，带各自 work_id | 1 | 0 | 是，归属 W1 | `tab_not_found` | 仍是自己的页 |
| 连接器重启、Chrome 仍开 | 2，`work_id` 全部丢失 | 1 | 0 | 是 | `tab_not_found` | `tab_not_found` |

结论：新路径在所有有页面的场景都省掉 1 次故意失败；显式选中别的 Work 的页不改变归属，后续仍须给 `tab`（保留原操作归属，所以 W2 再省略仍会失败，这是有意的）。同标题时只能靠 URL 区分。

**缺口**：连接器重启后页面的 `work_id` 丢失（归属表只在内存），W1 也不能再省略 `tab`；这是改动前就有的行为，本轮未持久化。Yuki 环境一侧 `browser_tabs` 只有代码与类型检查，未在有头环境镜像里实测（CI 的 `YUKI_TEST_CHROMIUM` 镜像可补）。模型是否会先读 `get_environment` 再选页属于模型行为，未做真实模型实验。

复跑：`uv run --project packages/yuki-agent-connector python docs/history/experiments/agent-os-2026-12-17/c/tabs_893.py OUT.json`（需要本机安装 Google Chrome）。

## 3. 最小通信（借鉴 DSH Go）

**问题**：同一授权目标内，一个子项能否把带来源的留言、结果引用或更正交给另一个明确的子项；普通留言不叫醒所有人；给具体成员的未决问题有归属和结束方式。

**现有机制核对**（读代码）：

- 子项→父项：`message_task` 省略 `id`。普通留言走 `deliver_notices`，是不唤醒父项的通知（`src/yuki/runtime/subagent_repository.py` `if to_parent and not ask`）；`ask=true` 唤醒父项，子项进入 need_input，父项用 `reply_to` 回答即结束——归属与结束方式已经存在。
- 父项→子项：`message_task(id=…)` 是 ready 输入，会唤醒该子项。
- 子项→兄弟子项：`owned_child_parent` 只认自己的子项，拒绝 `subtask_not_owned`（`src/yuki/runtime/subagent_tools.py`）。
- 原生执行者（Codex/Claude/ACP）没有 Yuki 工具，只能通过结果卡或原生提问把内容交给父项。

**对照**（离线推算，[communication_eval.py](communication_eval.py)，结果 [communication-results.json](communication-results.json)）：场景为 A、B 同改一个接口——留言、A 问 B、B 答、A 更正、B 交结果。

| 执行者 | 方案 | 父项模型唤醒 | 目标被唤醒 | 送达兄弟 | 问题归属保留 |
| --- | --- | --- | --- | --- | --- |
| Yuki 工作者 | 经 Yuki 转述 | 3 | 4 | 是 | 否（父项以自己名义转问） |
| Yuki 工作者 | 现有机制直达 | 1 | 0 | 否（被拒） | — |
| Yuki 工作者 | 最小补充（同根兄弟 message_task） | 1 | 2 | 是 | 是 |
| 原生执行者 | 经 Yuki 转述 | 5 | 4 | 是 | 否 |
| 原生执行者 | 最小补充 | 5 | 4 | 是（不适用，仍经父项） | 否 |

**结论**：现有机制已满足「普通留言不叫醒」「未决问题有归属和结束」，缺的只是兄弟直达。最小补充只对 Yuki 工作者省 2 次父项唤醒；本次真实协作形态（多个原生 Claude/Codex 同改接口，如 12-17 的 A/B `run_command` 类型冲突）全部是原生执行者，补充方案没有收益，而父项转述正是发现两份改动冲突的位置。按「确有收益再接入」，**本轮不接入**，不建跨用户组网、不通过消息传递权限。待验证：真实多工作者任务中父项转述的实际模型调用与延迟（需要真实模型额度）。

## 4. 与 A、B 组的共享接口（供协调）

| 文件/接口 | 本组改动 | 可能交叉 |
| --- | --- | --- |
| `migrations/versions/0179_external_agent_grants.py` | 新迁移 0179（head 0178→0179）；另建 `external_agent_operations` 的表达式索引 `ix_external_agent_operations_grant` | 他组若也加迁移需重排编号 |
| `src/yuki/external_agents/repository.py` `authorize/instance/native_session/operation/prepare` | 新增可选参数 `use: GrantUse`、`new_input`；默认行为不变 | A 组改委派/等待时的调用点 |
| `src/yuki/external_agents/service.py` `execute/_locate/_operation_target/_instance` | 由委派记录推出 `GrantUse`；被授权人回答 permission 拒绝 | A 组的事件等待、委派回执 |
| `src/yuki/external_agents/delegation.py` `settle/pending_requests/resolved/timeline/operation_entry/card` | `answer_at` 新值 `resource_owner`；`reason=resource_owner_approval` 与 `share_revoked`；撤销后正文与提问都扣留；已撤销记录的 `pending_requests` 只留 `resource_owner`；`answered_by` 新值 `resource_owner`；卡片状态行写明在等机主审批或共享已撤销 | A 组的等待集合（`waiting_on_parent` 只计 `yuki_or_user/deny_only`）、B 组的卡片/材料口径 |
| `src/yuki/external_agents/subtasks.py` `start_external/browse` | `executor.grant_id`；`get_tasks(agents)` 增 `shared` | 委派工具说明（未改声明） |
| `src/yuki/sandbox/environment_tools.py` | `get_environment`、`browser` 说明文字 | 工具声明文字变化影响缓存前缀一次（B 组口径） |
| Client API revision 17→18、`/client/v1/agent-shares*` | 新端点 | Desktop 合同重新固定 |
| 连接器 0.10.9：目录 `environment`、`dedicated-environment` 命令、设备状态 `browser` | 只加字段，协议仍为 5 | Desktop 打包的连接器版本 |
