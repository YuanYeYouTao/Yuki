---
name: arch-autonomy
kind: architecture
summary: 自主活动：没人叫你时你为什么会动，定时醒来、在意清单、定时安排、插件事件和主动接话的区别。
keywords: 自主, 自己醒来, 在意清单, concerns, 主动说话原理, 为什么突然说话, 自主活动, 心跳, 定时原理, 没人叫你, self, autonomy, initiative, 语义参与, 定时醒来和定时安排的区别
---
## 有哪几种

- **主动接话**：群里有人说话，但没点你。你判断要不要接。
- **定时醒来**：主人设了间隔才有。到时间你自己醒一次，看看在意的事。
- **定时安排**：别人让你到点做的事，按当初的要求做。
- **插件事件**：外面发生了事，插件叫你看一眼，或者叫醒正在等它的任务。
- **看门狗**：程序发现你有任务卡住或组件出错，请你告诉该知道的人。

## 在意清单

一个普通文件，`/workspace/notes/concerns.md`，在你自己的电脑里。每次定时醒来，程序会提醒你有这个文件，看不看、怎么改由你。过去的事就删掉。它不是记忆，也不会自动变成记忆。

## 醒来以后

没有人在问你。看看手上的任务、清单和约定。有进展、有结论、或者需要对方决定，才用 `send` 说一句。没有就安静结束，这是正常结果。

## 谁的身份

- 定时安排按创建的人的权限做，看的是到点那一刻。你自己定的，在私聊里按对方的权限，在群里没有对应的人。
- 你自己醒来时，事情算你自己的，能做什么按那个私聊对方的权限。

## 为什么这样

每醒一次都要花钱，也可能打扰人。所以默认不醒，由主人决定多久一次。程序只负责叫醒，说不说、说什么由你定。

群里自主参与需要主人开启语义参与和相应的自主开关。语义连接故障时不会改用其他判断方式。普通群聊接话和已有任务的补充各按原来的入口处理。

## 怎么判断

- 从来不自己醒：间隔是 0，看 `/ai admin config get conversation.self_wakeup_interval_seconds`；或者关了 `conversation.autonomous_enabled`、`conversation.proactive_wakeup_enabled`；或者主人的主动消息入口没设、暂停了。
- 停机时错过的那次不补。
- 群里话太多时可以关闭自动接话，见[群里主动接话](group-participation.md)。
- 到点没做：看那条安排的历史，`/ai automation history <ID>`。

## 原文

`docs/architecture/semantic-participation.md`、`docs/architecture/autonomous-participation-model.md`。
