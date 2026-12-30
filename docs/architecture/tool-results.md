# 结果预算与 Artifact

## 模型看到的结果形状

成功和失败的模型投影由 [ToolExecutionResult.model_payload()](../../src/yuki/capabilities/results.py) 生成，再由结果预算器决定完整展示或分页。

- **成功**：直接是业务数据对象（`data`，或领域另给的 `view`），不包固定信封；顶层 null 省略。
  `ok`、`retryable`、`mutation_committed`、`provider_id`、`tool_name`、`evidence_state` 等执行
  事实只留在 typed outcome 与原回执里，不再展示。没有业务数据时为 `{"ok": true}`；非对象数据为
  `{"result": …}`。
- **失败**：`{"ok": false, "error": "<snake_case>", "message": "<一句说明>"}`；可能已产生效果时
  加 `"status": "unknown"`，并带上领域给出的其余事实（例如已送达的分条）。保留 `ok: false`，
  避免与业务数据中本身含 `error` 的成功结果混淆。
- 观察到的进程（命令、编码 Agent 执行）附 `process.succeeded`；Provider 适配器（Anthropic
  `is_error`、Gemini `error`）只按 `ok: false` 与 `process.succeeded: false` 标记失败，
  不从正文推断。
- `data` 是 Host 读取者（Work journal、effect 证据、Client API、owned run）使用的 typed 事实；
  当它含有模型不需要的内部字段时，领域另给 `view` 作模型投影，`data` 不变。

旧回执按原文本回放，不改写；`normalize_legacy_result` 同时读旧信封与新失败形状。

## 预算

`ToolResultBudgeter` 对所有 Provider 生效。默认单次展示预算为 **64000 个序列化 JSON 字符**，
包括转义；显式 `tooling.result_token_budget` 按既有四倍字符换算覆盖 agent 字符预算。
Main 与公开 reader 共用 `effective_result_character_budget`，Memory 不再提前删尾或
按展示长度否定成功读取。它不是实际 tokenizer 计数；真实模型输入容量仍沿原请求合同核验。
生命周期控制（`get_tasks`、`manage_task`、`wait`、`start_subtask`、`message_task`）的结果同样是
工具结果：直调与恢复重派都经 `AgentRunner._execute_control_call` 取得 typed
`WorkControl.tool_outcome`，再由 `AgentToolBackend.render_result` 走与业务工具相同的预算和
artifact 预览；持久回执保存的就是这份有界文本，恢复按原 call_key 回放它而不重新执行。
预算前写下的旧控制回执按原文本回放，不改写。

预算内直接交付实际正文。Web 搜索／读取保留原来源归档，归档成功时直接交付同一份已编码投影。
归档失败则连同错误一起按预算重新计算。联网结果的临时缓存不影响这份原件及其展示预算。
超长原件（即上面的投影本身）保存在 SQLite 数据库同目录的 `tool_artifacts/`（默认 `data/tool_artifacts/`）；模型收到有界预览 `data`、
`truncated`、必要执行事实（失败的 `ok/error/message`、`status`、原 ID、`process.succeeded`、
send 各分条的状态与 event_id）和 `artifact_handle`。`read_more` 是可直接传给 `read_result` 的
参数列表 `{handle, path, cursor}`，各分支分别给准确 path 与 cursor（字符或子项位置）。字符串按原文 Unicode 字符，数组只展示完整子项，部分字典沿 reader 的稳定键序。
原查询的 has_more／next_cursor 与这份固定原件的展示 offset 分开。

首个数组项放不下时，数组不切坏；`preview={path,value}` 在明确子路径展示真实部分内容，
其字符串续读仍按原件路径与已展示字符数定位。标量无法容纳时返回真实 oversized 事实，
不把巨大数值原样塞出预算。必要错误、原 ID、进程状态及发送的逐条状态先于正文保留。
极小预算不足以容纳必要执行信封时沿原软目标语义保事实，不撤销已确认效果。

文件路径不暴露给模型。Artifact 关闭、I/O 失败或实际存储容量不足时仍交付真实有界内容，
没有成功保存的句柄就不承诺续读；身份、来源和隐私拒绝继续拒绝。原件与 typed outcome 保完整来源，
部分预览不宣称全文引用已被模型看见。

## 结构化 JSON

Core Tool `read_result(handle, path?, query?, structure?, limit?, cursor?)` 按内容类型自动选择
读取方式，不依赖任何外部服务的业务字段：

- JSON：默认按 `path` 精确读取对象、数组元素或分页后的数组区间；给 `query` 时在键和标量值中
  搜索，返回包含命中的完整、有界对象及其准确路径；`structure=true` 只看对象键、数组长度和浅层
  类型（对象键稳定排序）。字符串按 Unicode 字符分页。
- 文本：按字符分页，`query` 不区分大小写定位。
- 图片：把原图交给当前主模型原生查看。

`path` 是字符串和整数组成的数组，例如 `["meals", 27]`，不执行 JSONPath、
JMESPath 或任意表达式。`cursor` 是结果给出的不透明位置，没有更多时省略 `next_cursor`。
新 Artifact 的根就是结果投影本身；切换前保存的旧 Artifact 仍按原 `ok/provider/tool/data` 信封
以其中的 `data` 为逻辑根读取，路径相对该节点。

Artifact 存储沿配置计量；结构读取不再叠加固定文件大小、路径深度或搜索词长度拒绝。搜索遍历已保存JSON；分页沿请求和当前结果预算，没有另设扫描深度、节点数或固定100项帽。单个对象超过预算时
返回 `artifact_value_too_large` 和对象结构，不会从 JSON 中间截断。`read_result` 本地读取不扣业务工具次数，
也不单独请求模型。继续推理时按实际请求计入根预算，无独立的最终回复预留。免扣次数不影响[宿主接纳](main-agent-runtime.md#直接请求与插话归属)。
公开读取 limit 默认随当前有效预算，没有额外 32000 上限。inspect／get 集合按键／子项计数，
search 按匹配对象计数，get 字符串／text 按字符计数；实际整页仍受包含信封的有效字符预算约束。
持久回执不叠加展示字节拒绝。非空字符串必须前进，预算不足明确报错，不能把空页当结束。
字符串页直接返回，不再生成套娃 Artifact。

分页按实际 `ToolExecutionResult.model_payload()` 投影的 JSON 字符数计量，成功（页本身）与
错误分别使用各自的形状。内容按需计量到能够判定预算的位置，只累计已访问的分页单元；不反复编码、
删减整个候选页，也不预编码剩余的大值。对象只选稳定排序的前 `offset+limit` 个键，完整值
快路仍保原键序。搜索保原完整遍历、第一次命中路径和按路径去重，单条记录先按完整预算
决定是否省略值，再计算整页预算。整数游标、末页 `null` 和字符串 `truncated` 都计入预算；
末页元数据可能变短，字符串先核可达的实际末页。其余前缀以标准 JSON 编码器按片段计量，
把下一整数游标与片段一起核预算，只继续划分未决定的范围。游标始终沿原文字符位置。

## 模型可见文本与内部读取

模型收到的结果文本只是 `ToolExecutionResult` 的投影，Host 内部判断不解析它：

- Work 的跨模型搜索观察（`portable_search`）读本批现场执行的 typed outcome
  （`CoordinatedToolResult.outcomes` 中 `web_search` 的 `data.sources`），成败认已接受的
  typed 证据。只读回执重读没有现场 outcome，不再从原文本补记来源；原执行当时已记录。
- 新结果图像超出模型图片能力或帧/字节预算（见下文“工具图像与长循环”）时，是否保留原结果按 typed 证据的
  `mutation_committed` 判断；恢复时从 journal 读出的原回执用其历史证据。
- 已接受的生命周期控制（`manage_task`、`wait`、`start_subtask`、`message_task`）由
  `control_result_payload` 一处生成模型文本，现场返回与 effect 回执 `result` 共用；回放按原回执
  原文返回（切换前的旧回执保持旧文本）。参数不符冻结 schema 的控制调用与业务工具同形拒绝
  （`tool_input_validation_failed` 加一句说明），按当前事实拒绝的仍是领域错误码加中文说明。
- `memory_tool_receipts.result_excerpt` 存模型实际看到的有界文本，SELF 记忆的引文证据按它
  匹配，因此证据随模型实际看到的投影变化；旧行不改写。SELF 自省输入展示的工具名经
  `RECORDED_TOOL_NAMES` 映射为现役名，存储行保留原名。去掉信封后，只出现在旧信封中的引文
  （如 `provider_id`、`tool_name`）不再匹配新行。
- Provider 适配器（Anthropic `is_error`、Gemini `error`）按投影中的 `ok: false` 与
  `process.succeeded: false` 标记失败。

## 工具图像与长循环

工具结果图像（截图、`view_file`、插件媒体、`read_result` 读回的图）不进入结果 JSON，
由 `ToolExecutionResult.images` 交给 Runner，回执配对后按调用顺序追加一条 `role=user` 的
Host 观察：`[Host 工具媒体观察：call_id=…；media_artifact_handle=…；…]`（工作区图写
`path=`／`artifact_id=`，历史图写 `event_id=…，attachment=…`）。同一条已付回复内按原调用号核对已追加的观察，部分配对后补齐缺项。
同批的不同调用各有自己的观察。后续回复重读同一文件，即使调用号和像素都相同，也按新调用观察。
[Responses 的原生结果冲突规则](model-providers.md)仍按协议执行。

**归档**：`ToolResultBudgeter` 把成功结果中所有没有 `tool_handle`、来源不是 `workspace`／
`history` 的图像归档为私有工具产物，与 Provider 无关；模型在结果里看到 `media_artifact_handle`，
图像改标 `source="tool"` 并带该句柄。工作区图（按文件版本）与历史图（按原事件）在每次派发前
复核，不归档；`read_result` 读回的图已带原句柄，不再归档；`view_file(device)` 是设备读取、
没有环境版本可复核，因此标 `source="tool"` 并归档。归档失败时去掉像素、结果加
`media_read: false`／`media_error`，已发生的效果保留。来源处已定尺寸的截图不由 Host 缩放或重压缩。

**每次请求携带的图像**：组装每个主请求（及其压缩摘要请求）时，`llm/request_media.py` 的
`carry_request_media` 按上限（`vision.max_frames_per_turn` 帧，默认 32；后端 `media_max_bytes`
字节）决定携带哪些工具媒体观察。没超限就全部照带，请求只在末尾增长；帧数或字节任一超限时，
从最旧的开始一次放到余量（上限减去入站图像）的一半以内，之后又只增长，直到再次用满。每次替换都会让
Provider 前缀缓存从最旧一处改动重新开始，所以不逐张替换。最近一次模型回答之后新取得的图像
模型还没看过，只受完整上限约束，不为凑到一半而放掉。被替换的观察保留原文字（含 call_id
与句柄或路径），去掉像素，追加一句“这条观察的图像未随本次请求发送……用 read_result 重读或用
view_file 重看”；本次激活按链与原转写位置记住已替换的观察。首部消息、原生载荷与末次检查点后的
增量均指回原条目。摘要请求截取较早前缀时，载荷里的观察回到增量，仍沿用原来的替换与撤权结果。
重建时旧图保持文字，新读取不受旧位置的替换影响。Claude 在一次请求超过 20 张图时拒绝单边大于 3000 像素的图，因此
`anthropic_messages` 最多 20 张。不调用付费压缩。入站图像（current／reply）从不替换，它们单独超限时
请求准入仍报 `media_request_budget_exceeded`。请求准入 `_check_request_media_budget` 统计替换后
实际发送的全部图像（含续写载荷中的）；只复核实际携带的图像来源，被替换的旧工作区图不再复核。
派发时 `_budget_tool_media` 只要求新结果的图像与不可替换的入站图合计不超限，否则该结果
`media_read: false`（按 typed `mutation_committed` 保留效果）或未读失败；不再按整轮累计拒收。
模型不支持图像输入时仍为 `image_capability_unavailable`。

**来源已变化的旧观察**：派发前复核到某条旧工具媒体观察的来源已删除、被替换、无权读取或
Manager 暂不可达时（`MediaSourceUnavailable` 按图列出原因），只把这些观察改为文字（保留
原观察文字，追加“来源已变化、删除或当前无法核验（原因）……需要现在的文件时重新 view_file”），
记在本轮状态里并重组请求，不计入帧/字节上限，之后的请求保持同一文字。仍通过复核的观察
照常携带。固定输入核验失败、已准入请求在 HTTP 重试时发现来源失效，均保留原失败，
不得通过替换图片重新派发。已发出的请求与转写不改写。

**续写**：四种方言都由 Host 重放自己保存的续写载荷，没有 provider 侧持有的历史——Responses
`store: false` 且不发 `previous_response_id`，`input = [*inputs, *continuation_items]`；Chat
Completions（带 reasoning_details 等时）、Claude Messages、Gemini 的续写也都从本次请求逐条生成。
工具媒体观察一经发出就并入载荷，之后每次请求都重发，因此替换同时改写本次请求所带载荷中的
图像部分（Chat Completions `image_url`、Claude `image`、Gemini `inlineData`、Responses
`input_image`，各换成本方言的文字部分），计数也包括载荷中的图像。只改发出的请求：转写中原
`ChatMessage` 保留像素。私有检查点按实际已发的首部、续写载荷和未发增量保存，
换链直接取这三处仍携带的工具观察。已替换的观察在冷恢复后保持文字，不再从原转写带回旧图。
若仅发生媒体替换，共同前缀最多复用到首处变化，真实缓存命中看上游 usage。容量估算按媒体计，不按 base64 字符计。

普通文件内容由终端读取、搜索与过滤，八项通用工作区工具已退出新声明与执行。媒体用 `view_file` 交给原模型；文件用统一 `send(file={path|artifact_id})` 内部固化并交付（图片默认按聊天图片，`as_file=true` 按文件）。实际快照 ID 与逐步发送状态沿原回执进入效果证据，不以原参数缺少 ID 漏记交付。普通终端文件不附加 CAS、分页文本协议或经验文件配额。

终端查询保原run、进度游标和completion；读取成功不等于进程成功，空stdout不等于结束，非零退出也不能否定已写文件。展示预算与进程寿命分开，完整结果和原回执仍由各自存储保留。

## 显式文本读取与历史 reader

公开工具对文本 Artifact 自动按文本读取，支持 `cursor`、`limit` 和 `query`。底层库的历史
text／8000 默认不机械修改，原 accepted 调用仍按原合同恢复。Handle 由数据库映射文件并在
保留期后清理。
文本 query 不区分大小写；命中、offset 和 next_offset 均按原文 Unicode 字符定位，大小写折叠产生的扩展不改变原文坐标或内容。
无 query 的文本读取分块核完整长度和 SHA-256、增量解码 UTF-8，仅保留请求字符范围。
读取最多为登记字节数加一；长度或摘要不符先报完整性错误，再判断 UTF-8。带 query 的文本
仍按完整原文搜索，结构化操作仍完整解析 JSON；这两种读取在 worker 内完成，并在解析后
释放原始文本，未引入随机 JSON 读取或另一套索引。需要来源授权的读取均在 worker 返回后
重新核当前来源、generation、隐私代次及保留状态，才交给调用者。媒体 Artifact 在容量核验与发布间
复用同一份 UTF-8 字节，不重复编码。

## 存储与来源

[工具原件存储](../../src/yuki/tool_results/artifacts.py)供 Core、Plugin 与 Work 使用，位于数据库同目录的 `tool_artifacts/`。
默认单件 64 MiB，总登记容量 512 MiB。`tooling.result_artifact_retention_seconds` 默认 86400 秒。
该容量、保留期与 [Work 协议对象](persistent-subagents.md#提示词与缓存)、交付文件各自独立。可丢诊断不替代工具回执。

文件超过自身保留期后，清理和读取按同一规则检查保护。Work 直接拥有的原件和
`work_note` 引用的原件都查对应 Work 及其祖先。仍在执行的祖先、七天内更新的记录，
以及同一会话代次中保留恢复依据的 `failed` 根，都能保护原件。已有模型调用的失败根需仍有原
journal。只有子项失败，不能让已关闭的整棵树永久保留文件。

根完成、取消或明确放弃恢复后，七天保护期从最近更新算起。到期且没有其他有效引用的文件
可由清理任务回收。旧会话代次的失败根不会单凭失败状态继续保留原件。保护只影响保存，
读取仍需核对原授权。已经回收的文件不能通过重新执行工具冒充原结果。
[失败恢复和回收测试](../../tests/integration/test_failed_work_artifacts_e2e.py)逐项记录
恢复后的可读内容、保留文件数和字节数。

人物归并后的读取授权使用共同人物语义，仍核原Conversation、generation、实际读取scope及隐私代次；
ArtifactAccess、context_note和原Memory工具回执的来源字段与hash不重写。原事件分区继续是历史原件，
不按今日账号或当前根重新编码；已经接纳的内部工作不为写入真实工具证据重新挑选一个活跃账号。
原人物及当前根人物的真实禁用仍独立生效。

聊天历史结果的 Host 来源另存实际 `source_event_ids` 与读取隐私代次，不进入公开工具载荷或
Main 激活事件集合。新调用和原 accepted 结果重读均传递这份来源；Artifact 页保原
引用。遗忘复用现行快照清退与发布核验，覆盖跨 Conversation 的 Work、Memory 工具回执和
Artifact 副本，迟到提交不重新发布旧正文。已发送效果与原调用键不因此重放或改判。
