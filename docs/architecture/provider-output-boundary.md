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
