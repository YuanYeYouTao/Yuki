---
name: tool-results
kind: feature
summary: 长结果：查到或跑出的内容太长时，她怎样分段看，以及相关上限。
keywords: 结果太长, 截断, 没看完, 只看了一部分, 继续看, 输出太多, 分页, truncated, read_result, tooling.max_parallel_calls, agent.tool_result_max_characters
---
## 做什么

一次工具结果太长时，她先看到开头一段，完整内容另外存着，需要就接着往下看，或者在里面找关键词。

## 怎么说

- “后面的也看完再下结论。”
- “在那份日志里找 error。”

## 谁能用

所有人，不用设置。

## 限制

- 默认一次最多看 64000 个字符。
- 存着的完整结果默认留 1 天。过期就要重新查。
- 她说“只看了一部分”时是真的没看完，可以要求她继续。

## 相关

- 超级管理员可以在线调整 `diagnostics.processed_event_cleanup_seconds`，改变检查和清理过期资料的间隔。它也影响插件状态、媒体分析和诊断记录的清理频率。每种资料保留多久仍按各自的设置。
- 工具：`read_result`。
- 设置：`/ai admin config list agent` 的 `agent.tool_result_max_characters`，`/ai admin config list tooling` 的 `tooling.result_artifact_retention_seconds` 和 `tooling.max_parallel_calls`。
