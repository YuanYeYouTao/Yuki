---
name: memory-admin
kind: feature
summary: 记忆管理：超级管理员查看和修正任何人的记忆、处理冲突、跑整理和重建索引。
keywords: 管理记忆, 别人的记忆, 合并记忆, 记忆冲突, 重建索引, 向量, embedding, 回滚整理, 记忆体检, /ai admin memory, memory.retrieval_enabled, 向量索引并发, 向量查询缓存, 向量索引重试, 后台向量索引
---
## 做什么

超级管理员可以查看和修改任何人和群的记忆，处理冲突，手动跑整理，检查索引。

## 怎么说

看和改：

- `/ai admin memory list|add|update|delete|evidence user <Person ID>`：操作某个人的记忆。
- `/ai admin memory search person <Person ID> <问题>`：试试某个问题能找到哪些记忆。
- `/ai admin memory show|explain|history|invalidate|restore <ID>`：按编号处理一条。改内容用 `/ai admin memory correct <ID> <新内容>`。
- `/ai admin memory conflicts`：看互相矛盾的。
- `/ai admin memory resolve <保留的ID> <有争议的ID>`：选定保留哪条，后面可以跟几个 ID。
- `/ai admin memory merge <源ID> <目标ID>`：把两条合成一条。

整理和体检：

- `/ai admin memory dream plan|list|show|status|preview|start|cancel|resume|retry|rollback`：夜间整理。
- `/ai admin memory self-reflection status|run|retry`：自省。
- `/ai admin memory doctor`、`/ai admin memory maintenance status|run`：一致性和日常维护。
- `/ai admin memory index status|rebuild`：全文索引。
- `/ai admin memory embedding status|doctor|retry|rebuild|purge-old`：语义索引。

超级管理员也可以直接说，例如“看看记忆索引正不正常”。

## 今天记了什么

在私聊中用 `yuki("memory list")` 看最近写入的记忆，追加日期可查某天。超级管理员可用 `yuki("memory list all")` 查看所有人的记录。日期看实际写入时间，夜里整理昨天的对话时，新记忆算在整理那天。

## 向量索引怎么调

用 `/ai admin config search embedding` 查后台索引开关、每批任务数、重试间隔、文本长度、请求超时、并发和查询向量缓存。超级管理员可以用 `/ai admin config set memory.embedding_http_concurrency 3` 把并发数调到 3。缓存能用多久看 `memory.embedding_query_cache_ttl_seconds`，能放多少条看 `memory.embedding_query_cache_max_entries`。这些全局设置重启后生效。

## 画像和常驻记忆

在私聊中选 private 看私聊画像，选 public 看群聊画像。默认查自己，超级管理员可在操作名后加 user 和人物编号来指定其他人。

- `/ai admin memory profile show|history private` 查看内容或版本历史。
- `/ai admin memory profile diff private 1 2` 比较两个版本。用 `/ai admin memory profile rollback private 1` 恢复第一版仍有依据的条目并锁定。
- `/ai admin memory profile lock|unlock private` 锁定或交还夜间整理。锁定后仍会清理失效依据。
- `/ai admin memory resident status` 看常驻记忆的使用情况，`/ai admin memory episodes status` 看经历目录的条数和锁定状态。

## 谁能用

改别人的记忆、跑整理和重建索引只限超级管理员。自己的记忆人人可以看和改，见[记忆](memory.md)。索引和维护的状态所有人都能查。

## 限制

- 改动都留历史。整理可以回滚。
- 没有配语义连接时只按文字搜，其他功能照常。
- 重建语义索引会调用付费接口。

## 相关

- 设置：`/ai admin config list memory`。
- 重建画像或改经历目录，在服务器上做，见[记忆维护工具](memory-tools.md)。
