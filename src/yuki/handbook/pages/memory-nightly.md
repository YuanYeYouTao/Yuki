---
name: memory-nightly
kind: feature
summary: 夜间整理和自省：她每天自己写下经历，夜里把经历沉淀成记忆、更新人物画像。
keywords: 做梦, dream, 夜间整理, 自省, 反思, 日记, 经历, 人物画像, 画像, 睡觉, self-reflection, memory.dream_enabled
---
## 做什么

- **自省**：每天 4 点、12 点、20 点，她回看这段时间，把值得留下的写成经历。
- **夜间整理（Dream）**：每天 5 点以后运行一次。从经历里提炼事实和偏好，合并重复的，更新人物画像、群里的常用记忆和经历目录。

整理完，新的内容才会出现在她随时记得的部分。

## 怎么说

- “你最近记下了什么？”
- 不需要提醒她做，到点会自己运行。

## 谁能用

自动运行。手动触发和查看进度只限超级管理员：`/ai admin memory self-reflection run`；整理先用 `/ai admin memory dream list` 看编号，再用 `/ai admin memory dream status <编号>`。

## 限制

- 时间默认按北京时间算。
- 这两件事会用模型，有费用。夜间整理每晚提炼和合并，加起来默认最多 48 次请求，更新画像和常用记忆另算。
- 停机错过了夜间整理，恢复后会补一次。自省不补，那段聊天留到下一次。
- 刚装好时不会回看以前的聊天。

## 相关设置

`memory.self_reflection_enabled`、`memory.dream_enabled`、`memory.dream_schedule_hour`、`memory.dream_max_model_calls_per_run`，改完要重启。更细的管理见[记忆管理](memory-admin.md)。
