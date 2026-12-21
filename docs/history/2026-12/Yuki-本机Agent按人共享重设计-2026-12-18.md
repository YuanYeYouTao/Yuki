# 本机 Agent 按人授权重设计（2026-12-18）

本任务书把 #864–#866 的「群内按成员共享专用隔离实例」改为「把我的 Agent 授权给某人使用」。它是 2026-12-18 的基线，现行合同见[个人客户端 API · 授权他人使用我的 Agent](../../architecture/client-api.md#授权他人使用我的-agent)、[主 Agent 运行时 · 授权实例上的委派](../../architecture/main-agent-runtime.md)和[连接器 0.10.10](../../operations/local-agent-connector.zh-CN.md#01010-授权不需要连接器声明)。

## 所有者决定

1. **可授权的实例**：机主设备上任一已配置实例都可以授权，由机主在桌面端发布。机主是任何拥有已配对设备的 Person，不限超管。删除隔离检测、专用声明和环境指纹。
2. **按人授权**：一项授权只记一个实例和一个被授权 Person，不绑定群或 SpaceBinding。被授权人在私聊、任意群、App 或 ACP 里都能用。
   - 发布时只核两件事：发布者是该设备的 Person；被授权人是已存在且已启用的 Person，已合并的记为合并目标。
   - 群成员只用作桌面端候选人列表的来源，不是规则。
3. **权限与机主相同**：省略 scope 即完全权限，可按次收窄。cwd、模型、fork、会话照常可选。设备工具不随授权开放。
4. **接续保持原会话权限**：被授权人可以列出、读取并接续实例上的会话。
   - scope 取该会话最近一次 Yuki 输入的 scope，没有则为完全权限。它不按接续者重算，显式 scope 只能更窄。
   - 接续资格只看当前 Work 的 actor Person 此刻是否持有该实例的有效授权。
   - 新记录归被授权人，并记 `grant_id`；原记录、操作、回执与 scope 不改写。
   - 会话占用沿用 `session_owner`，原记录仍在运行时接续即冲突。
   - 机主接续被授权人开的会话时走机主自己的路径，同样沿用原 scope。
5. **审批与提问**：资源审批（permission）只给机主在桌面端回答（`answer_at: resource_owner`）；提问（question）交被授权人的 Work。
6. **撤销语义不变**：撤销后被授权人的新输入返回 `share_revoked`，cancel 和 detach 照常；机主本人不受影响。
7. **对模型可见的变化**：主工具声明与系统提示词不变，不增加付费调用。
   - `get_tasks(agents={})` 的 `shared[]` 去掉 `scope`，`allowed` 改为 `["delegate", "resume"]`。
   - 授权 ID 可以用来列出和读取会话。

## 规则表

| 情形 | 资格 | scope | 审批 / 提问 | 归属 |
| --- | --- | --- | --- | --- |
| 机主新建委派 | 设备所属 Person | 省略为完全权限，可指定 | 机主 / 机主 | 机主 |
| 被授权人新建委派（任何入口） | 此刻持有该实例的有效授权 | 省略为完全权限，可指定 | 机主 / 被授权人 | 被授权人，记 `grant_id` |
| 被授权人列出、读取会话 | 同上 | — | — | 只读，不写记录 |
| 被授权人接续会话（`session`，含 takeover） | 同上 | 原会话最近一次的 scope，只能更窄 | 机主 / 被授权人 | 被授权人，记 `grant_id`；原记录不变 |
| 机主接续被授权人开的会话 | 设备所属 Person | 原会话最近一次的 scope，可指定 | 机主 / 机主 | 机主 |
| 被授权人观察会话（observe） | 拒绝：`share_observe_owner_only` | — | — | — |
| 撤销后的被授权人 | 新输入与读取：`share_revoked`；cancel / detach 照常 | 不改写 | 待审批逐条 deny | 原记录保留 |
| 其他人；被授权人用机主实例 ID | `external_agent_not_found` | — | — | — |

观察保持拒绝的理由：决定 4 只开放列出与接续。观察会跟随机主在 Yuki 之外直接使用该会话的实时活动，并用这些活动唤醒被授权人的 Work，不属于使用 Agent。被授权人已能用 get 读到会话与历史；需要接手时用 takeover 或带 `session` 接续即可。

## 删除与改动

- **后端**：
  - 删除 `shared_environment`、`ISOLATED`、状态 `environment_changed`、错误 `share_environment_not_isolated` / `share_environment_changed`、`shareable` / `environment` 投影、`_published_scope`、`ShareScope`、按发布范围收窄、`_shared_delegation` 及其 `share_new_delegation_only`、`record_session`（只能读自己记录开的会话），以及「当前会话须属于授权群」和「双方须是群内已观察成员」两项核验。
  - 新增 `session_scope`：经 `ix_external_agent_operations_session` 点查会话最近一次 prompt/queue 的 scope。`narrowed_scope` 改为相对原会话收窄，错误码为 `session_scope_exceeds`。
- **迁移 0180**：`external_agent_grants` 删除 `space_binding_id`（及其外键）、`scope_json`、`environment_json`。被授权人索引改为单列 `grantee_person_id`。
  - 降级：表为空时恢复 0179 形状。已有 0180 授权时拒绝降级（`restore code forward`），不为它们编造群与范围。
- **Client API 19**：
  - 发布体为 `{request_id, instance_id, grantee_person_id, label}`。
  - `GET /agent-shares` 返回 `published / received / instances / candidates`。
  - 授权投影增 `driver`，删去 `scope / environment / group`。状态只有 `active / revoked / device_revoked / instance_removed`。
- **连接器 0.10.10**（协议仍为 5）：
  - 删除 `environment.py`、`dedicated-environment` 命令、status 的 `dedicated_environment` / `isolation`，以及目录里的 `environment`。
  - 旧配置里的 `dedicated_environment` 在读取时忽略。服务器不读这些字段，0.10.9 照常工作。

## 失败情形（先于代码）

E2E [`test_shared_local_agent_e2e.py`](../../../tests/integration/test_shared_local_agent_e2e.py) 的顶部先写下 F1–F22 与 L6，然后在基线 `ab8e976c` 上运行。

- 新 E2E 在基线上：只有 F9（机主本人路径不变）通过。F1 观察到发布返回 422、实例带 `environment` / `shareable`。其余阶段因无法发布授权而中止，F21 的查询构造函数不存在。
- 旧 E2E 在基线上逐条给出旧规则的拒绝：本机实例 `share_environment_not_isolated`；cwd / model / fork / session / observe 均为 `share_new_delegation_only`；更宽 scope 为 `share_scope_exceeds`；其他群和用授权 ID 列会话都是 `external_agent_not_found`；换环境后为 `environment_changed`。

| 情形 | 基线 | 本分支 |
| --- | --- | --- |
| F1 本机实例不能发布 | 422，`share_environment_not_isolated` | 200；实例只含 `instance_id / label / driver / device` |
| F2 非机主发布或撤销、未知或停用的被授权人、重放 | 无法到达 | 均 `not_found`；同一 `request_id` 返回原授权；换人重放 `idempotency_conflict` |
| F3 实例删除或设备撤销后仍 active | 无法到达 | `instance_removed` / `device_revoked`；新委派返回 `share_instance_removed` / `share_device_revoked` |
| F4 改名、离线、升级连接器后失效 | 无法到达 | 均 active；离线时委派记录 failed，不写操作 |
| F5 仍依赖环境指纹 | `environment_changed` | 指纹变化后仍 active，可委派 |
| F6 拿不到完全权限默认值或选项 | `share_new_delegation_only` | 设备收到 FULL；显式 scope、cwd、model 原样到达 |
| F7 他人或用机主实例 ID 能用 | 无法到达 | 群里与私聊中的 C：`shared` 为空，start / list / resume 均 `external_agent_not_found` |
| F8 发到机主电脑的多于 brief | 无法到达 | 只有 brief |
| F9 机主本人路径变化 | 通过 | 通过 |
| F10 自己的实例与授权实例不能并存 | 无法到达 | 同一 Work 3 个子项 |
| F11 接续改写 scope；Claude auto 报冲突 | `share_new_delegation_only` | 继承 FULL；Claude auto 省略 scope 成功；显式收窄仍为 `scope_conflict` |
| F12 收窄会话接续后变宽 | 同上 | 继承原收窄 scope；更窄被接受；更宽 `session_scope_exceeds` |
| F13 只能在授权群里用 | 其他群和授权 ID 列会话均 `external_agent_not_found` | 私聊、G、G2 都能委派；列出、读取机主会话；从 G2 与私聊接续 G 中开的会话 |
| F14 原记录被改写或新记录不归被授权人 | 无法到达 | 新记录 actor 为被授权人并记 `grant_id`；原记录与操作不变 |
| F15 原记录运行中接续不冲突 | 无法到达 | `conflict` |
| F16 撤销后仍能用或影响机主 | 无法到达 | list / resume 为 `share_revoked`；原会话不变；机主接续成功 |
| F17 机主接续被当作被授权人 | 无法到达 | 沿用原收窄 scope，`answer_at: yuki_or_user`，不记 `grant_id` |
| F18 合并后失效 | 无法到达 | 发布给被合并者时记为合并目标，可用 |
| F19 审批或提问给错人 | 无法到达 | permission 只给机主；question 给被授权人；先答者生效 |
| F20 撤销语义回归 | 无法到达 | deny、迟到结果、提问扣留与通知均不变；卡片写「机主已撤销这项授权」 |
| F21 全表扫描 | 查询构造不存在 | 授权目录走 `ix_external_agent_grants_grantee`；会话最近 scope 走 `ix_external_agent_operations_session`；审批与运行中记录走 `ix_external_agent_operations_grant` |
| F22 合同形状 | 无法到达 | revision 19 的发布体、概览与 `shared[]` 形状如上 |
| L6 观察与接管 | observe 为 `share_new_delegation_only` | observe 为 `share_observe_owner_only`；takeover 可用，scope 只能收窄 |

产物 `test-results/shared-local-agent-e2e.json` 只含标签、状态、布尔值与 scope 形状，可重复生成。CI 的 integration 套件末尾核对 `all_cases_passed`。

## 风险披露（桌面端发布确认的依据）

完全权限下，Claude 以 auto 模式运行并加载用户、项目与本地设置，Codex 不再询问且不设沙箱，ACP 一律允许。被授权人发起的委派以机主的 OS 账号运行。下面按类别列出它能做到的事，桌面端确认文案以此为据，不写具体路径。

- **文件**：机主家目录里的全部内容，包括 SSH 密钥、各类命令行令牌与凭据、本机密钥文件、原生 Agent 的登录文件与全部历史对话，以及连接器自己的设备令牌（拿到即可冒充这台设备）。
- **钥匙串与浏览器**：钥匙串通常会弹出授权框。Yuki 专用 Chrome 运行时，本机进程可以驱动它和里面已登录的网站。
- **SSH 与本机服务**：机主能登录的服务器、本机容器与虚拟机管理的服务，以及这些服务里的数据与密钥。
- **账号、MCP 与 hooks**：实例登录的原生账号，用量计在机主名下。完全权限下 MCP 自动批准，可能触及邮件、即时通讯等外部账号。
- **持久化**：可以修改 shell 配置、登录项、Agent 设置里的 hooks 和连接器配置。撤销授权不会回收这些改动。
- **指令注入**：能影响被授权人 Work 的人（包括在群里插话的人），以及 Agent 读到的网页与仓库内容，都可能带入指令。
- **Yuki 不主动提供的东西**：设备工具、其他实例、Yuki 的记忆与记录、桌面端凭据。对一个拥有 OS 账号能力的 Agent 来说，这只是「不主动提供」，不是「拿不到」。

以下做法能降低风险，且不需要 Yuki 新增机制：

- 另配一个专用实例：用单独的配置目录与账号，不接 MCP、不配 hooks，cwd 指向专门目录。它挡住账号与会话记录，挡不住文件系统。
- 在该实例的配置里开启原生沙箱。
- 在单独的系统用户、容器或虚拟机下运行一个连接器。
- 发现问题时撤销并停止，然后复查回执。

cwd 与 `write_paths` 不限制读取，不能作为隔离手段。
