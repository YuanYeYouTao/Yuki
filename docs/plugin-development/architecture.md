# 架构

Plugin API 10.0 把“可声明的扩展”和“可使用的运行时服务”分开：

```text
plugin.toml
  → Discovery（读取清单和 Python 源文件，不导入代码）
  → Compatibility + Manifest and Python source hashes
  → Administrator approval
  → Loader（本地可信 Python）
  → register(PluginRegistrar)
  → start(bound PluginContext)
  → events / tools / commands / automations / background services
  → stop()
```

## SDK 与 Host

- `yuki_plugin_sdk`：稳定、依赖轻的公开 Protocol、Pydantic 模型、枚举和测试 Fake。
- `yuki.plugin_host`：Host 私有实现，负责发现、批准、名称冲突、事件超时、数据隔离和权限校验。
- 插件：只能依赖 SDK。不要导入 `yuki`、访问 `_` 开头属性或保存 Host 内部对象。

`register()` 得到的是声明型 `PluginRegistrar`，没有运行时 Facade；`start()` 才得到已绑定
`plugin_id`、真实运行主体/场景和已批准权限的 `PluginContext`。SELF 不需要真人 Inbound；
普通、SELF 和定时 Main 的插件工具使用同一声明与后端，权限沿原主体和实际批准核验。

## Conversation Runtime 主聊天

[聊天策略](../../src/yuki/services/policies.py)先核入口与群聊是否启用。获准的私聊、群里提及或回复 Yuki、按角色名或别名直接呼叫等都可直接触发。开放群还可接纳普通消息。直接准入不意味着立即取得会话锁，后续还要处理[答复和插话归属](../architecture/main-agent-runtime.md#直接请求与插话归属)。

群聊自主提议由[语义参与控制器](../architecture/semantic-participation.md)处理。插件不能给群消息打分、否决直接请求、改变工具声明或授予执行权限。确定性 `/ai` 命令独立处理。

## 独立插件 AI 会话

`ctx.agent_sessions` 用于跑团、游戏主持、插件向导等需要独立连续历史的功能：

- 会话键为 `plugin-session:<plugin_id>:<uuid>`；
- 历史只在 `plugin_agent_messages` 中，默认不读取 Yuki 主聊天、人物记忆或群记忆；
- 不写入 `chat_events`；
- 不向插件返回隐藏推理；
- 会话只调用已配置模型，不提供工具后端；Host 服务权限仍沿实际插件批准核验；
- 插件会话永远不能伪造 Person 的超管资格。

这不是第二套 Yuki 人格或管理员路由，而是插件拥有的隔离任务会话。完整用法见 [服务 Facade](service-facades.md)。

## 数据所有权

| 数据 | 所有者 | 插件访问方式 |
|---|---|---|
| 主聊天账本、人物、记忆 | Yuki Core | 对应只读/写 Facade + 权限 |
| 插件配置 | Host，按插件/作用域隔离 | `ctx.config` |
| 插件 Secret | Host/部署者 | `ctx.secrets`，只按名称读取 |
| 插件 KV | 插件命名空间 | `ctx.storage` |
| 准入与会话观测 | Yuki Core | 无原始数据库访问 |
| 独立插件 AI 历史 | Host，按插件和会话隔离 | `ctx.agent_sessions` |

所有 Facade 都是能力边界，不是 Repository 的别名；插件永远不能获得 SQLAlchemy Session。

Host 的主库写入共用 Database 的 FIFO writer。插件回调、验证器、网络、分词和文件准备在
writer 外完成；writer 内按当前原始来源、批准、版本及回执做短提交。读取独立持有 reader，
不因查询自动 flush 或 commit；需要原子提交的 Host 服务显式共享当前 writer session。

授权插件通过 `groups.set_setting` 改群启用状态时，共享当前 writer 核权、修改 Space、唤醒等待，并把目标、实际开关、插件、原操作者与事件或执行写入管理员审计。任一步失败一并回滚。Host 保留原插件调用记录。历史插件日志缺失的目标与值不能倒推。

通知正常发送后的内部出站事件与原 outbox attempt 的 sent 状态同事务提交。平台已确认、
数据库结果未知时保留原消息号与 uncertain，不重新发送。媒体句柄登记异常先核实原 handle；
只有确认未提交才删除准备文件，未知且暂时查不到登记时保留文件并传播原错误。

独立会话创建、追加和重置在首次 DML 前解析 canonical owner 与实际消息发送者；返回 DTO 直接保留内部 Person/Space，不通过 QQ 绑定投影重建所有者。SELF 或无 Person 的插件计算保留真实 group/plugin 作用域，不伪造人类发送者。
追加的序号分配与消息写入仍在同一短事务内；身份拒绝不会消耗序号。
插件 KV 的 CAS 同样先核验所有权并准备展示字段，再按原版本条件写入。

## 管理界面的可选只读观察

需要提供插件领域状态时可实现 `yuki_plugin_sdk.observation.ObservablePlugin`：
`async observe(context: PluginObservationContext, request: PluginObservationRequest) -> JsonObject`。
这不是新的必需生命周期；只实现 register/start/stop 的旧插件仍能运行。
请求有 repository 等插件自定义 cursor（最多 512 字符）与 limit（1–20），由插件核验
分页含义，不接收任意命名空间或工具名。只有已经运行且获准的实例可被观察。

context 仅有 `get_config(key)` 和 `get_state(namespace, key)`，绑定自身插件、全局 config
及原批准权限；没有写操作、HTTP、Secret、通知或 Agent 服务。callback 必须无副作用，
从原插件状态投影审核过的字段，不返回 Secret、私有 payload 或未来执行的冻结原文。
Host 在 Manager lock/写事务外调用，工厂与 callback 最多 5 秒、JSON 结果最多 64 KiB，
生命周期发生变化则拒绝旧投影。仍是可信 Python 插件合同，不能替代 OS 隔离。
可参考独立 [GitHub Monitor 的 observation.py](https://github.com/Institute-of-Agent-Life/Yuki-GitHub-Monitor/blob/main/github_monitor/observation.py)；Host 不解释插件私有 KV。

