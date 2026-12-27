---
name: subtasks
kind: feature
summary: 子任务：她把一件大事拆成几份，派给自己的分身同时做，再汇总。
keywords: 子任务, 分身, 并行, 同时做, 拆任务, 分工, 后台做, subagent, start_subtask, message_task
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

## 相关

- 工具：`start_subtask`、`message_task`、`get_tasks`。
- 部署时可以用 `SUBAGENTS_ENABLED` 关掉，默认开。
- 派给你电脑上的 Codex、Claude Code，见[编码 Agent](coding-agents.md)。
