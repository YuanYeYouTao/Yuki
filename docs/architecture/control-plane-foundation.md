# 管理控制面合同

管理入口共用[架构原语](development-contract.md#架构原语)和领域服务。HTTP 路由、命令及逐项能力见[管理 API 与 CLI](admin-api.md)。

## 主体与入口

- operator 使用独立 Bearer 和显式能力，不能冒充人物发言。
- Person 的超管资格和合并规则见[人物归并](canonical-runtime.md#人物归并账号转移与名称)。原生平台命令与聊天设备访问管理 API 均沿 [ControlAccess](../../src/yuki/admin/control_resolution.py) 解析原人物、当前根、启用状态与资格。设备访问额外保留原设备 ID。超管能力是固定子集，不能据此推断拥有全部 operator 权限。
- App/ACP 个人聊天正文不解析管理或插件直达命令。聊天设备、连接器凭据各有用途，均不改变固定模型工具声明。
- 新动作按当前授权核验。撤权不修改已发生效果、回执或已付请求。

## 共同应用与领域

`admin/operations/` 按身份、群、运行配置、插件、模型和 Work 组织共同应用操作；`admin/queries.py` 提供原事实的只读投影。HTTP/CLI 和 `services/commands/` 的聊天适配只解析、调用、呈现，不互相调用字符串 handler，不复制身份与领域规则。

原人物领域、RuntimeConfigService、PluginManager、Memory mutation 和 manage_work 继续拥有实际修改。公共身份 owner 由应用装配一次构造，分别注入个人 API、关联命令和管理操作，不依赖 Admin API 对象取得身份服务。

管理语法为 `/ai admin <领域> <操作>`；普通会话控制、本人 Memory/Preference/Automation、`/ai link`、`forgetme` 与插件注册调用各保真实职责。原生平台共用停用/未登记群恢复入口，按接纳前的真实连接与同平台人物、路由证明执行，不依赖普通聊天先成功入账。Person disable 停用当前人物；enable 明确恢复指定来源，并启用其当前人物，不恢复其他已停用来源、设备或 Binding。`/ai on`、`/ai off` 仍是 `/ai admin group current enable|disable` 的[简写](../../src/yuki/services/commands/group.py)，管理群启停，不控制私聊。

Account 资料和 Assignment 归属各有唯一事实源。管理入口共用替换归属、暂停恢复与同人合并操作；
解绑／注销结束阶段，不能用 disable 代替。显式人↔Yuki 转换建立新阶段；物理连接独立保留，
重连不恢复已结束归属。目录查询采用游标分页，平台健康按已注册 Provider 和真实连接投影。

## 原回执与事务

共同执行器复用 `control_command_receipts` 和原审计。数据库修改与控制回执在同一短事务，外部效果先登记原意图，事务外执行后结算；Memory 等既有领域回执不被第二套完成表替换。

数据库命令使用主库统一 writer，授权、领域变更、savepoint 与原回执共用该 session。
人物归并、清除和旧配置 rollback 先在 reader 准备正文及原选择；进入 writer 后核当前真实来源，
变化只触发本次纯数据库准备重做。外部命令仍按原意图与真实效果结算，不进入数据库异常重试。

普通聊天管理请求使用已入账事件本身的 canonical UUID 关联原请求，业务来源仍沿原内部账本主键；保存原 revision 后重放不读取今日 revision 重算指纹。平台消息号不重建已有业务身份。重复请求只读原回执，不同主体或新请求不全局合并。

running/unknown、确认丢失沿原 ID 查证；未知不等于失败，不授予重发资格。新操作和旧操作均有真实 replay reader，不能因改命令语法删除升级证据。发送中文提示失败不重复执行已经完成的修改。
已确认未写入或整体回滚的失败保留原失败回执；只有效果或回滚未确认才记 unknown。旧 unknown 保留并且不自动重试，也不永久阻挡新 UUID 的显式操作；真实并发由原 Manager／文件服务的锁和 revision 裁决。

人物/Binding/Presence 恢复和对象发现有明确管理入口；Work 详情提供当前 revision。停用 Presence 保原 ID、作者和投递回执，不宣称真实连接已经断开或上线。模型密钥沿原私有 sidecar 原子保存，同别名可轮换，bundle revision 同时覆盖正文与密钥原件；离线插件配置使用已批准定义，不隐式启动插件。

配置 catalog 复用 Settings 的真实字段约束，重启字段从注册表共同映射到启动设置，不再维护一张手写子集。
个人 GET 鉴权只读，不更新辅助活跃时间。诊断投影分别展示各平台与现有环境证据，无证据为 unknown；诊断不制造业务完成事实。

升级去除旧 SUPERUSERS 的顺序及一次候选清单见[人物授权升级](../operations/person-admin-control-plane-upgrade.md)。原 #299 历史交付见[当时记录](../operations/issue-299-delivery-2026-10-15.md)。
