---
name: group-participation
kind: feature
summary: 群里主动接话：没人 @ 她时，她怎样决定插不插话，太吵或太安静怎么调。
keywords: 插话, 主动说话, 接话, 太吵, 话太多, 太安静, 不要插嘴, 潜水, 自主参与, 冒泡, participation, conversation.autonomous_enabled, 话少一点, 突然说话
---
## 做什么

群启用后，她会看没有点名她的群消息，觉得有话可说就接一句，也可能什么都不说。刚聊完时更容易继续接话。

## 怎么说

- “别插话了”“少说点”：她会照着收敛。想从设置上关掉，需要超级管理员。
- “你觉得呢”这类不点名的话，她可能会接，也可能不接。要她一定回，就 @ 她。

## 怎么调

超级管理员可以按全局或按群设置：

- `conversation.autonomous_enabled`：她自己主动说话的总开关。全局关掉以后，[定时醒来](self-wakeup.md)也停。
- `conversation.auto_reply_enabled`：允许群里开放接话。
- `conversation.autonomous_admission_threshold`：本地评分的门槛，默认 80。越高越安静，0 几乎每次都插话。
- `conversation.interrupt_autonomous_on_new_message`：有新消息时，放弃还没发出去的主动接话。
- `conversation.semantic_participation_enabled`：改用语义判断，需要另配一条语义连接，默认关。

例子：`/ai admin config set conversation.autonomous_enabled false group current`。看全部：`/ai admin config list conversation`。

## 谁能用

调整只限超级管理员。

## 限制

关掉主动接话不影响 @、引用、叫名字，也不影响已有任务和定时安排。
