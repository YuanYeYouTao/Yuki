# 查证可靠性历史执行记录（2026-09-09）

以下保留 schema 0051 的只读样本、机会分析、实现检查和当时停止点，不是当前上线验收。
旧归因、意图排名、质量门禁及样本数要求已退役；现行行为见 [Memory](../../architecture/memory-v2.md)、
[检索](../../architecture/memory-v2-retrieval.md) 与 [Provider](../../architecture/model-providers.md)。

## 线上只读核对（2026-09-09）

运行镜像为 memory-recovery-92483ab1，schema 0051，WEB_MODE 环境值为 native_with_tavily_fallback。
完整自然日窗口为北京时间 2026-09-07 00:00 至 2026-09-09 00:00，数据库 UTC 半开区间对应
2026-09-06 16:00 至 2026-09-08 16:00。未读取/输出密钥与消息正文。

- 函数调用表：Person 读取 3 次、SELF 2 次、历史搜索 4 次（2 成功/2 失败）；没有 web_search 函数记录。
- Web 运行表：**deepseek_native 11 次，其中 partial_failure 2 次**。不是零联网，不能只统计函数名。
- chat_agent 模型请求 257 次，不等于 257 个独立问题；不能直接用作应查询机会分母。
- attribution 请求 186 成功/40 失败；不能据请求成功率推算事实实际使用率。
- 当前容器日志不覆盖这两天（查询零行），不可推断历史工具未暴露。
- 函数调用 16 条均有 runtime_turn_id；关联运行观测后全部来自 user_message。
  这不代表插件/自动化未运行，只说明上述函数记录没有这些 origin。

## C1 观测语义

新增 agent_evidence 内容无关日志，以每次 AgentRunner 调用生成的 UUID 关联，包含 origin，
并携带已有 ambient runtime_turn_id（无真实关联时为 null），可与现有调用/回执表连接。
request_prepared 记录实际函数/native schema 指纹、已暴露的已知读取工具、Web route 与最终收尾状态。
tool_result_staged 区分执行/缓存复用，仅表示结果待交给模型；没有后续响应不能算确认暴露。
response_received 单独报告已接收后续响应的前批结果数，以及本次 native 完成/失败事件和 citation 数。
确认是保守口径：网络失败或取消后模型可能已接收的输入仍不标为已确认；不能当作模型未见。
prepared 不是网络发送计数，不能代替真实验证 transport 预算；native 事件数也不是去重后的调用次数。
不记录工具参数、查询词、账号、引用 URL、结果正文或 provider 原始错误。

已通过 49 项 Web/聊天目标测试；其余 C1 人工机会标注和后续 C2–C5 尚未完成。

## 固定查证合同及结果状态

人工初筛 11 条真实查证机会（原文/索引仅在仓库外），发现明确要求搜索却仅口头应答的案例，
也有明确要求搜索后确实产生 native 运行的案例。人物身份查询仍有无 Person 补查便断言不存在的案例。
其中若干连续追问可能复用前一轮材料，历史 prompt 暴露不完整，标为 context_dependent，
不强算漏查率；没有逐项核验外部来源支持度，不能把成功搜索判成回答正确。
这 11 条是机会分析试点，不是 60/30 相关性验收集；180 条原始候选也不等于 180 个合格标注样本。

Main Agent 的 core.contract 固定声明历史/人物补查、时效/明确联网、普通闲聊不强制查证。
不修改人格，不引入分类模型、强制工具调用或每轮审查；原完整 History/Rollup 结构保留。
普通记忆和受控 Web 工具结果增加 evidence_state：来源、查询状态、数量、截断、partial_failure、
后端真实 source_refs。delivery=staged 只说明待送给模型；后续响应确认仍独立记录，不能自报已注入。
native 来源仍走原有事件/citation/来源持久化，不伪造函数结果或普通记忆回执。
此状态不意味着每句事实已被语义验证；未知/弱候选必须结合正文判断。
结果预算包含新元数据，Web 被缩短时明确 truncated；记忆仍不截事实正文。
Memory 暴露确认从并发槽等待前移到模型响应收到后，避免取消/发送前预算拒绝被记成注入。
这是保守确认：已发送但未收到响应的输入仍属未确认，不能据此说模型一定没看到。

## 本地质量与停止点

- C1 `59811dc`、C2 `ed370f0`、C3 候选投影 `2b64deb` 已提交；C3 真实校准仍未完成。
- 全套 800 项测试通过；最后的暴露确认时序修正另通过 68 项相关测试以及 3 项定向复测。
- Ruff、mypy、19/19 deterministic Memory quality、既有基线比较和 3.8.1 release version validation 通过。
- 离线预算门验证累计 96 允许、第 97 次拒绝；同时修复 SQLite context manager 不关闭连接的
  Windows 文件占用问题。离线模拟使用独立临时账本，不计入外部请求。
- 实际验证账本仍为 Main 24、embedding 20、自省 3，累计 **47/96**；本轮未新增真实网络验证。
- 尚缺 60/30 真实样本标注与校准、完整 Main Agent 新合同复测、自省/Dream/attribution 真实验收，
  以及最终已提交代码 Docker smoke 和部署前检查。没有修改线上、没有构建替换镜像、没有推送。
