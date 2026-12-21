# S4　根 Work 下次唤醒能看到什么

2026-12-15，按 `3fa9ef63` 核对[总任务书](../../2026-12/Yuki-Agent操作系统与自主接续任务书-2026-12-15.md)中的可见范围。下文记录代码行为。协议差异限于 Yuki 发出的请求，不能据此推断供应商实际缓存命中、账单或模型采信了哪段内容。

## 已配对的根重新装配

正常重建首请求时，顺序为 **静态提示 → 当前可见公共历史 → 运行现场 → 可携带的工具媒体与未观察工具轮 → 当前工作材料及适用附件 → 本次触发 → 本轮追加输入**。可选项可缺席。公共历史来自本次编译，历史最后一条 user 消息带内部缓存标记。运行现场含当前时间、活动 Work ID 和目标，位于工作材料之前。只在没有活动 Work 时才查询 `available_work`、`recent_work`。所以 A → B → A 即使 A 的材料没变，前方聊天或时间也可能先变。[提示编译 45–74](../../../../src/yuki/prompting/compiler.py#L45-L74) · [初始布局 824–870](../../../../src/yuki/services/turn_execution.py#L824-L870) · [活动状态 2040–2063](../../../../src/yuki/runtime/work_control.py#L2040-L2063)

| 可见块 | 实际内容与边界 |
|---|---|
| [work_unobserved_tool_round](../../../../src/yuki/runtime/work_session.py#L496-L591) | 在允许沿用原观察的重组路径，取最近尚未观察的工具响应和配对结果。[调用项](../../../../src/yuki/services/turn_transcript.py#L76-L108)含调用 ID、工具名、原参数、结果和可得的原 effect_key。若拒写笔记与等待同批，失败参数可能仍在此出现，应连同结果看。反复重组可保留同一未读轮，不能按唤醒次数推算是否已读。 |
| [work_current_material](../../../../src/yuki/runtime/work_session.py#L593-L708) | 含 work_id、task_material（可含执行压缩摘要）、原要求、可见笔记与执行证据。原始入站请求已在公共历史时不再填 original_request。原要求按[每页 16 条](../../../../src/yuki/runtime/work_session.py#L748-L794)读到结束，跳过已公开正文，保留同一事件中特别分给本项的片段。open_inputs 仍待决定归属。 |
| [execution_evidence](../../../../src/yuki/runtime/work_session.py#L796-L805) | 本项及后代合计，按更新时间、效果键降序取最近 32 条，再并入全部符合[未决判定](../../../../src/yuki/runtime/effect_schema.py#L101-L125)的回执，按效果键去重。可能超过 32 条。窗口内有失败或未决项，早期已结算项会滑出。[查询与投影 2350–2414](../../../../src/yuki/runtime/work_repository.py#L2350-L2414)保留原 work_id 和 effect_key。 |

## 两条读取路径

**自动装配。** [visible_context_note](../../../../src/yuki/runtime/work_context_note.py#L140-L187) 比对主体、访问范围、人物、会话世代和隐私世代。可见时放入 payload，含 version、facts、unresolved、next_steps，否则为 null。每项有 text 和非空 refs。成功更新整份替换。[checkpoint 的 revision](../../../../src/yuki/runtime/work_control.py#L1183-L1215) 记录笔记修订次序，不随 payload 传入。payload.version 与这一次序无关。

**显式查询。** [get_tasks(id)](../../../../src/yuki/runtime/work_control.py#L1248-L1298) 能看到目录元数据，并不因此取得私有进度。[详情授权](../../../../src/yuki/runtime/work_queries.py#L132-L206)另核当前会话、世代与[原来源范围](../../../../src/yuki/runtime/work_source.py#L24-L32)，工作者租约还限于自身与后代。未获权时 progress_available 为 false。获权后按指定 Work 自身的效果分页，默认 8 条。完成根的非空内部结论仅见于首页。旧 get_tasks 的只读结果不递归嵌入 steps。[详情投影](../../../../src/yuki/runtime/work_queries.py#L219-L277)从 checkpoint 取笔记，[工具视图](../../../../src/yuki/runtime/work_control.py#L199-L205)只把非空分区放进 note。此处未调用上述自动装配函数。[S3 复现](note-access/README.md)显示，遗忘与本会话无关的人后，新查询仍带笔记，自动装配已将它隐藏。原工具轮和当前判断应分开解读。

[写入时的 refs 校验](../../../../src/yuki/runtime/work_context_note.py#L37-L137)区分目标、本项输入、获选同会话事件、本项非 prepared 效果、直属子项和获准制品。引用能关联到对象，不固定对象当时的版本，也不证明判断正确。子项结果和效果状态可变化。制品另受[读取范围、删除与保留状态](../../../../src/yuki/tool_results/artifacts.py#L410-L438)影响。仅凭引用、回执投影或已见过一次，无法保证找回全部原文。

## 五种格式怎样表示同一顺序

| 适配器 | 实际编码 |
|---|---|
| [OpenAI Responses](../../../../src/yuki/llm/openai_responses.py#L11-L38) | 按[配置能力](../../../../src/yuki/model_runtime/pool.py#L74-L94)选择。开启显式标记时，开头指令进入 input 中的 developer 文本块，指令与标记消息的末块可带断点。关闭时开头指令用 instructions。 |
| [DeepSeek Responses](../../../../src/yuki/llm/deepseek_responses.py#L127-L212) | 开头指令用 instructions，其余按序进入 input。该适配器[关闭显式断点](../../../../src/yuki/llm/deepseek_responses.py#L47)。 |
| [Chat Completions](../../../../src/yuki/llm/openai_compatible.py#L63-L120) | 逐条写入 messages，连续 user 消息保留为多项。 |
| [Gemini](../../../../src/yuki/llm/gemini.py#L207-L269) | 系统指令进入 systemInstruction。相邻 user 项合为同一个 contents 项，保留有序 parts。 |
| [Anthropic Messages](../../../../src/yuki/llm/anthropic_messages.py#L145-L245) | 前导指令进入 system，相邻同角色消息合并 content 块。可用时在系统末块、最后一个工具及对话末个 text 或 tool_result 块设置 ephemeral。 |

因此核对顺序要看协议内的文本块，单比消息条数会误判。

## 不走普通重组的情况

[恢复分支](../../../../src/yuki/runtime/work_session.py#L397-L434)先用原调用键配对。原响应仍有待派发项时，先按[原响应结算](../../../../src/yuki/services/turn_execution.py#L326-L351)，原生暂停保留精确续传，普通子项沿自己的私有链。合同或来源改变时走[专门的恢复分支](../../../../src/yuki/runtime/work_session.py#L158-L246)，不能假定旧轮仍可见。已发生的效果、计量和执行身份沿原账本保留。未决状态不构成重跑或重发依据。
