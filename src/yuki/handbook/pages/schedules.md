---
name: schedules
kind: feature
summary: 定时安排：到点提醒你，或按每天、每周、每隔一段时间自动做一件事。
keywords: 提醒, 定时, 闹钟, 到点叫我, 每天, 每周, 每隔, 自动执行, 计划任务, 自动化, 日程, 取消提醒, cron, reminder, automation, manage_schedule, get_schedules, /ai automation
---
## 做什么

到时间她会按你当初的要求做一遍，不只是发一句提醒，也可以查资料、跑命令、写总结再发给你。

支持：过一会儿、某个时刻、每天、每周几、每隔多久。可以设最多跑几次。

## 怎么说

- “半小时后提醒我关火。”
- “每天早上九点总结昨晚的群聊发给我。”
- “每周一、三、五晚上八点叫我运动，一共十次。”
- “我有哪些提醒？把运动那个停掉。”
- “早上那个总结改到八点。”时间、内容和次数都能改。
- “先把主动接话关掉，明天早上八点再打开。”到点她会替你改回来，用的是你到时候的权限。

## 用命令管理

- `/ai automation list`：进行中的。`/ai automation completed`：结束的。
- `/ai automation show|pause|resume|cancel|run|history <ID>`。其中 run 是立刻跑一次。

在私聊里，她可以用 `yuki("automation list")` 和 `yuki("automation completed")` 分别查还在执行和已结束的安排。用 `yuki("automation show|history <编号>")` 看内容或执行记录，用 `yuki("automation pause|resume|cancel|run <编号>")` 暂停、恢复、取消或立刻执行一次。取消后不能恢复。超级管理员可以用 `/ai admin automation list all` 查看所有人还在执行和已暂停的安排。列表和执行记录可在命令末尾加页码。

## 谁能用

所有人。每个人管自己的安排，超级管理员能管全部。

## 限制

- 到点时按你当时的权限执行，在当初的聊天里进行。群关了或你没权限了，就跑不了。
- 不能撤回的操作不在定时安排里做，要你自己当场要求。
- 错过几次也只补跑一次，然后等下一次。停机或暂停期间过了点的，恢复后马上跑一次。
- 没说时区时按北京时间。
- 安排的名称、创建人和下次时间对所有人可见，完整内容只有本人和超级管理员能看。别把隐私写进名称。
- 每次运行都用模型，有费用。间隔越短越贵。

## 相关

- 工具：`manage_schedule`、`get_schedules`。
- 设置：`/ai admin config list automation`，总开关是 `automation.enabled`，修改后立即唤醒调度器。关闭后暂停领取新任务，已经领到的任务会继续完成。已领取的任务沿用原来的租期。
- 等一件正在做的事，用[任务](tasks.md)就行，不必建安排。
