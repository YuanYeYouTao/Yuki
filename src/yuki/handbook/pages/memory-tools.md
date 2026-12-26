---
name: memory-tools
kind: feature
summary: 记忆维护工具：部署者查看、锁定、改写她随时记得的内容、经历目录和画像。
keywords: 常驻记忆, 人物画像, 画像写错, 锁定画像, 经历目录, 长期印象, 回滚画像, 记忆统计, 记忆清理, yuki memory, resident, profile, episodes, hygiene, 随时记得
---
## 做什么

她“随时记得”的内容分三块：常驻记忆、经历目录、人物画像。平时由夜间整理自动更新，这里可以手动看、改、锁定。

## 怎么说

普通的纠正不用这里，直接跟她说“你记错了”就行，见[记忆](memory.md)。在聊天里看画像、锁定或回滚，见[记忆管理](memory-admin.md)。下面是部署者在服务器上敲的命令，怎么运行见[服务器命令](server-commands.md)。

## 常驻记忆

- 看：`yuki memory resident status|show|render|check`。
- 改写并锁定：`yuki memory resident set`。交还给夜间整理：`yuki memory resident unlock`。
- 立刻重新挑一次，会用模型：`yuki memory resident select`。

## 人物画像

- 看：`yuki memory profile status|show|history|diff|check`。
- 退回旧版本：`yuki memory profile rollback`。锁定和解锁：`yuki memory profile lock|unlock`。
- 重新生成，先写进文件，看过再写入：`yuki memory profile generate`、`yuki memory profile apply`。
- 哪些人在群里会显示画像：`yuki memory profile members`。

## 经历目录

- 看：`yuki memory episodes status|show|render|check`。
- 改长期印象和标题：`yuki memory episodes set|set-title|lock|unlock`。
- 重建和补标题，会用模型：`yuki memory episodes generate|apply|backfill-titles`。

## 统计和清理

- 只读，不显示正文：`yuki memory stats`、`yuki memory audit`。
- 清理来源有问题的记忆：`yuki memory hygiene scan`，看过再 `yuki memory hygiene apply`。重建文字索引：`yuki memory hygiene rebuild-fts`。
- 按清单成批作废，能退回：`yuki memory hygiene task-scoped show|apply|revert`。

## 谁能用

能登录服务器的部署者。

## 限制

- 改动在下一次夜间整理后才出现在她面前。锁定的，夜间整理不会动。
- 默认只显示编号，加 --content 才显示内容，注意隐私。

## 相关

原理见[记忆怎样运转](arch-memory.md)。聊天里的命令见[记忆管理](memory-admin.md)。
