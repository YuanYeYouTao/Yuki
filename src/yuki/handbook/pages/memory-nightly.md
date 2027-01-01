---
name: memory-nightly
kind: feature
summary: 夜间整理和自省：她每天自己写下经历，夜里把经历沉淀成记忆、更新人物画像。
keywords: 做梦, dream, 夜间整理, 自省, 反思, 日记, 经历, 人物画像, 画像, 睡觉, self-reflection, memory.dream_enabled, 自省时间, 自省时区, 自省预算, 夜间整理输出预算, memory.self_reflection_schedule_hours
---
## 做什么

- **自省**：默认每天 4 点、12 点、20 点，她回看这段时间，把值得留下的写成经历。
- **夜间整理（Dream）**：默认每天 5 点以后运行一次。从经历里提炼事实和偏好，合并重复的，更新人物画像、群里的常用记忆和经历目录。

整理完，新的内容才会出现在她随时记得的部分。

## 怎么说

- “你最近记下了什么？”
- 不需要提醒她做，到点会自己运行。

## 谁能用

自动运行。手动触发和查看进度只限超级管理员：`/ai admin memory self-reflection run`；整理先用 `/ai admin memory dream list` 看编号，再用 `/ai admin memory dream status <编号>`。

## 限制

- 时间默认按北京时间算。更换自省时区后，今日已用次数按新时区的午夜起止重新统计，保留每一笔请求。
- 这两件事会用模型，有费用。夜间整理默认每轮最多安排 48 组，提炼和合并共用 48 次请求。模型重试也占用次数，更新画像、常用记忆和经历目录另算。
- 自省遇到限流时，“最早可重试”只表示时间条件。到点后还要等定时或人工周期选中该批次，前台繁忙、待处理量和当日预算都会影响领取。超级管理员可用 `/ai admin memory self-reflection status [周期编号] [页码]` 查后续结果。省略编号会查最近一次人工周期。
- 停机错过了夜间整理，恢复后会补一次。自省不补，那段聊天留到下一次。
- 刚装好时不会回看以前的聊天。
- 一条经历和它引用的消息摘录一起放不下时，会留到以后，其他能放下的先整理。

## 相关设置

超级管理员可以直接说“把 Dream 每轮模型请求上限调到 80，再补跑昨晚因预算延后的组”。Yuki 可以用自己的 `yuki` 工具改全局设置、查任务和补跑，不用重启。

- 先用 `/ai admin config get memory.dream_max_model_calls_per_run` 看当前上限。用 `/ai admin config set memory.dream_max_model_calls_per_run 80` 调整，下一次模型请求就按新上限检查。已用次数照算，在途请求会完成。用 `/ai admin config unset memory.dream_max_model_calls_per_run` 清除覆盖。
- 改上限不会自动重跑已收尾的任务。用 `/ai admin memory dream status <编号>` 查已用次数和因预算延后的组数。要补跑时用 `/ai admin memory dream retry <编号>`，只重排原任务中失败或因预算延后的组，已经成功的组不重做。
- 看到 `stale` 表示原记忆已经变化。那组不会重试，后续增量整理会查看当前仍有效、需要处理的记忆。无需另开全量计划。
- 想让夜间整理安排更多组，改 `memory.dream_max_clusters_per_run`。这只影响接下来的规划，不能给已排完的任务追加组。收尾挑选次数由 `memory.resident_max_selections_per_run` 控制。

- `/ai admin config set memory.self_reflection_schedule_hours 5,17` 改成每天 5 点和 17 点自省。填 0 到 23 的整点，用英文逗号隔开。自省时区用 `memory.self_reflection_timezone`，每天的请求数按这个时区统计。
- `/ai admin config search self_reflection` 查自省开关、前台空闲多久再开始、每批处理量、工具回执保留和输出预算。用 `memory.self_reflection_max_daily_calls` 调每天的请求上限。
- `/ai admin config search dream` 查夜间整理开关、时区、整点、每组记忆的数量、依据和输入输出预算。改开关或时段后会重新判断是否到点。新的输入输出预算随下一次组装请求生效。

查看进度和手动运行见[记忆管理](memory-admin.md)。
