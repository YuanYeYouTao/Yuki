---
name: group-participation
kind: feature
summary: 群里主动接话：没人 @ 她时，她怎样决定插不插话，太吵或太安静怎么调。
keywords: 语义接话模型, 语义接话超时, 语义接话密钥, 语义连接, Jev, model semantic, 插话, 主动说话, 接话, 太吵, 话太多, 太安静, 不要插嘴, 潜水, 自主参与, 冒泡, participation, conversation.autonomous_enabled, 话少一点, 突然说话
---
## 做什么

群里没有点名她时，开放接话的群可以把几条消息合起来处理。开启语义参与后，她会根据对话判断是否有人在邀请她、是否该继续聊。旧任务的补充和答复会先交给原任务。

## 怎么说

- “别插话了”“少说点”：她会照着收敛。想从设置上关掉，需要超级管理员。
- “你觉得呢”这类不点名的话，她可能会接，也可能不接。要她一定回，就 @ 她。

## 怎么调

超级管理员可以按全局或按群设置：

- `conversation.autonomous_enabled`：她自己主动说话的总开关。全局关掉以后，[定时醒来](self-wakeup.md)也停。
- `conversation.auto_reply_enabled` 控制开放群的自动接话、语义邀请和续聊。
- `conversation.autonomous_debounce_seconds` 设置合并普通接话时等待的秒数。
- `conversation.interrupt_autonomous_on_new_message`：有新消息时，放弃还没发出去的主动接话。
- `conversation.semantic_participation_enabled` 默认关。关闭时没有群自主提议，开放群仍按自己的设置接话。开启后需要配置语义连接才能取得新观察。

例子：`/ai admin config set conversation.autonomous_enabled false group current`。看全部：`/ai admin config list conversation`。

## 怎么切换语义接话模型

超级管理员用 `/ai admin model semantic` 查看已保存的语义连接。首次配置在服务器管理命令行进行，之后可以在聊天中修改。

- `/ai admin model semantic add spare first <请求型号>` 复用已有语义连接 first，添加名叫 spare 的配置。初始响应型号与请求型号相同。
- 只给 spare 换密钥，超级管理员本人私聊发 `/ai secret semantic spare <密钥>`，请及时撤回平台原消息。first 的密钥不变。
- `/ai admin model semantic edit spare response_model <响应型号>` 填服务商实际返回的型号。改请求型号用 `/ai admin model semantic edit spare request_model <请求型号>`，改超时用 `/ai admin model semantic edit spare timeout_seconds 12`，单位是秒。
- `/ai admin model semantic use spare` 切换语义接话连接。切换连接不会打开群里的语义参与开关。
- `/ai admin model semantic use none` 取消选用，保留已存连接。用 `/ai admin model semantic delete spare` 移除未使用的配置。删除最后一条后恢复部署环境里的默认连接，密钥仍保留。

## 谁能用

调整只限超级管理员。

## 限制

关掉主动接话不影响 @、引用、叫名字，也不影响已有任务和定时安排。
