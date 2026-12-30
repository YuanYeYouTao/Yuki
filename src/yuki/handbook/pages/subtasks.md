---
name: subtasks
kind: feature
summary: 子任务：她把一件大事拆成几份，派给自己的分身同时做，再汇总。
keywords: 子任务, 分身, 并行, 同时做, 拆任务, 分工, 后台做, subagent, start_subtask, message_task, 子任务并发, 子任务开关, 同时跑几个子任务, agent.subagent_concurrency
---
## 做什么

她可以把一项独立的工作交给后台的自己去做，手上的事继续。可以同时派好几个。结果先回到她这里，她看过再告诉你。

## 怎么说

- “这三个方案分头调研，最后给我一张对比表。”
- “后台慢慢查，先回答我另一个问题。”
- “那个调研加一条：也看看价格。”

派不派、派几个，通常由她决定，也可以明说。

## 谁能用

所有人。

## 限制

- 子任务的权限和交办的人一样，不会更大。
- 每个子任务都要用模型，有费用。
- 子任务做完不会自动给你发消息，由她汇总。

## 怎么调整子任务并发

超级管理员可以发 `/ai admin config set agent.subagent_concurrency 4`，把她自己的子任务改成最多同时运行 4 个，默认是 2 个。模型请求的总并发还受 `global.llm_concurrency` 影响。

用 `/ai admin config set agent.subagents_enabled false` 暂停派发新的子任务，改成 true 重新打开。已有任务继续处理，委派给外部编码 Agent 的工作不受影响。开关和并发都可在线调整，调低上限会等在跑的任务腾出名额。

`agent.work_enabled` 控制普通聊天和宿主调用能否创建新工作。关闭后，之前的工作仍可继续或恢复。

## 相关

- 工具：`start_subtask`、`message_task`、`get_tasks`。
- 派给你电脑上的 Codex、Claude Code，见[编码 Agent](coding-agents.md)。
