# Provider 输出与可见消息边界

Responses 的 `reasoning` item 与 `message/output_text` 分别解析；Chat 的
`reasoning_content/reasoning_details`、Claude 的签名 thinking blocks、Gemini 的
thoughtSignature 保留独立通道及私有续跑状态，见[模型供应商合同](model-providers.md)。
文本中的 DSML 不再转换成工具调用；执行只接受真实协议调用。

普通聊天、SELF、定时安排和插件主入口通过显式 `send` 交付。
模型最终正文是内部结果，不自动投递，也不购买“漏发纠正”请求。存在原 Work 时，
合法无工具 final（包括空正文）的结束范围按[插话归属](main-agent-runtime.md#直接请求与插话归属)确定。属于原请求的 final 进入与 `manage_task(action=finish)` 相同的结束路径，只收拢真正活动的所属执行和真实新输入。历史 unknown 和产出分类不否决完成。内部结束不证明 QQ 已回复。
模型在同一份响应中先 `manage_task(action=finish)` 再 `send` 时，普通结束提案不截断后面的获准发送；原调用按顺序执行、保存实际回执并配对后，由共同出口结算。不靠额外模型纠正、消息补发或 Provider 专属路由完成交付。
固定文字提醒同样到点激活 Main 后显式发送。管理命令沿原发送入口及持久回执执行。查[结束决定与结算](main-agent-runtime.md#结束决定与结算)及[按原操作取回执](chat-history.md#范围与页)。

思考开关、effort 和预算沿显式请求或 Profile，不再强制开启或抬到 low。
关闭思考后，DeepSeek 的 [Responses 适配器](../../src/yuki/llm/deepseek_responses.py)省略 `reasoning`，[Chat 适配器](../../src/yuki/llm/openai_compatible.py)不主动添加 `thinking` 或 `reasoning_effort`。省略参数后由上游决定默认行为。
[Issue #55](https://github.com/YuanYeYouTao/Yuki/issues/55) 的旧样本记录上游把规划
放进正文；客户端不能根据文字可靠还原丢失的通道。如果模型主动把不合适的内容放进
`send.text`，仍须按模型生成质量处理，不增加关键词过滤或第二个判断模型。

协议回放、隔离数据库与假网关能验证通道、显式发送、原回执和不重复投递，
不能证明实际 Provider 的正文质量、缓存比例或真实 QQ 效果。执行诊断保存实际返回的
可读思考，权限、期限与隐私删除遵循[执行过程查看](execution-trace.md)。

## 出站计划、物理发送与回执

一次 `send` 可能按平台布局拆成多条物理消息。原工具调用对应一份计划，每段有独立操作和回执。单段图文只计一次，旧文件附言按原独立调用计，异步表情按自身操作结算。父行和 Work 预留均不计作发送成功。

[Social 仓库](../../src/yuki/social/repository.py)按原来源、会话、目标、父计划和分段键归并。已知计划中未领取或缺行的段显示 `not_sent`，缺行另标证据缺失。在途和领取后失联对外均为 `unknown`，内部保留区别。核实成功和明确失败分别为 `succeeded`、`failed`。只有计划完整且所有段成功才能确认整次送达。定时历史、主动回合、移动后的工作和客户端按各自权限取同一组事实。旧计划缺总数时不按现存成功行推断。查询和重放不触发补发。

子段派发保留原操作号、状态和事件锚点。父项一次读取各段的原出站事件，核对归属后再向工具返回已送达正文。领取时在当前事务核验原来源和目标入口，只读取所需列。发言者账号转属不改变原群目标，私聊原绑定失效后禁止改投新主人。

### 谁能推进下一段

1. [发送服务](../../src/yuki/social/service.py)先固定布局、提及、目标入口和附件版本。首段完成授权、代次和撤销校验并领取时，在同一事务登记原来源。有 Work 时同步按原执行预留全部物理段，只计量一次。无 Work 的直接回复仍归原会话。仅保存布局、拒绝或回滚均不授予后台发送权。
2. 每段按父计划、确切序号、前序确认、原入口和当前来源资格独占领取。外部调用在提交后发生。确认与出站事件一起结算，成功只开放紧随其后的一段。App 和 ACP 的本地账本在同一事务里完成领取、追加与确认，回滚不产生外部未知。命令保留原先的正文保留规则；插件通知仍由插件执行器按原租约派发和结算。
3. 原同步派发者持有段间间隔和收尾。[接续路径](../../src/yuki/social/continuation.py)在冷启、连接恢复和原派发者交接时按索引发现可继续的计划。复用原附件和入口，在短写事务复验原身份、会话代次、撤销和预留。结束的原轮次可以结算已受理的段，不重开任务或调用模型。临时断连保留未领取的后段。取消、原来源失效、明确失败或改投不能放行后段。
4. 失主的外部领取保留未知，即使可能还未写出网络字节也不重试。与原物理操作匹配的真实平台确认或明确拒绝只能结算一次。迟到成功不会复原已删除的正文。成功后仍须复验后段资格。没有平台证明时允许一直未知，查看历史、刷新客户端、再次提交同一请求都不构成确认。

### 升级与验收

[迁移 0188](../../migrations/versions/0188_social_dispatch.py)扩展原 `social_operation_receipts`。原来源与调用键仍唯一。子段的 `parent_operation_id` 指向冻结计划，`dispatch_source_json` 保存未结操作的来源和撤销依据，去掉指令和提及列表。父计划的 `next_part` 只在可接续时有值。确认完成或明确停止时清除临时来源和候选。部分索引 `ix_social_dispatch_ready`、`ix_social_dispatch_claims` 分别定位可派发计划和在途操作。旧行均不回填发送权。

切换前停旧进程，备份数据库及原媒体。回退前停新派发并核对在途和未决回执。0187 无法表达仍需结算的来源，有未结依据时迁移拒绝降级，保留数据向前修复。不可拿旧库覆盖切换后的消息和授权。

在测试环境运行 `python -m pytest tests/integration/test_social_outbox_recovery_e2e.py --junitxml=test-results/phase2/outbox/junit.xml`。合成网关和独立数据库记录领取、实际调用、故障点与冷启后的查询结果，产物位于 `test-results/phase2/outbox/`。实机仍需分别核对具体平台的回执能力和收件端显示。
