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

- `/ai admin memory dream list` 查夜间整理编号。`/ai admin memory dream status <编号>` 看任务和已用次数，`/ai admin memory dream show <编号> [页码]` 看各组的结果和错误。
- `/ai admin memory dream plan` 建全量整理计划，`/ai admin memory dream preview <编号> <组号>` 预览一组，`/ai admin memory dream start <编号>` 启动计划。`/ai admin memory dream rollback <run|operation> <ID>` 撤回整个任务或其中一步。
- 用 `/ai admin memory dream cancel <编号>` 取消后，`/ai admin memory dream resume <编号>` 接着跑剩下的组。要补跑原任务里的失败或因预算延后的组，用 `/ai admin memory dream retry <编号>`。已完成的任务也可能有因预算延后的组。快照已变化的组标为 `stale`，后续增量整理按当前有效记忆重新分组。补跑沿用已花的次数，可以先[调高请求上限](memory-nightly.md)。
- `/ai admin memory self-reflection status [周期编号] [页码]` 查自省进度。不填编号时查最近一次人工周期。历史失败项和因前台抢占或当日额度延后的批次会列出最近的领取和结果。老报告只记了延后数量时，无法据此追踪原批次。查不到现状时显示未知。
- `/ai admin memory self-reflection retry <批次编号>` 让失败批次恢复等待，保留原有额度和回执。`/ai admin memory self-reflection run` 登记一次人工周期，可能产生费用。
- `/ai admin memory doctor`、`/ai admin memory maintenance status|run`：一致性和日常维护。维护任务按全局设置运行。调整 `memory.maintenance_enabled`、`memory.maintenance_interval_seconds` 会唤醒它，`memory.maintenance_batch_limit` 决定下一批检查多少条。
- `/ai admin memory index status|rebuild`：全文索引。
- `/ai admin memory embedding status|doctor|retry|rebuild|purge-old`：语义索引。

超级管理员也可以直接说，例如“看看记忆索引正不正常”。

## 怎么给记忆整理和自省单独配密钥

用 `/ai admin model show` 看夜间整理和自省分别用哪个配置。若沿用已有 API，直接让 Yuki 帮你切换。超级管理员也可以在私聊[接入新供应商](models.md)，再让她只切换夜间整理和自省的模型。

想手动填密钥，先建独立的 API 配置，例如 nightly。超级管理员本人私聊发 `/ai secret model nightly <密钥>`，再让她把夜间整理切到 nightly。也可以直接发 `/ai admin model route memory_dream nightly`，自省用 `/ai admin model route memory_self_reflection nightly`。共用 nightly 的用途都会使用这把密钥。自省和夜间整理都要求模型能返回 JSON。普通文本模式可用 `/ai admin model edit nightly structured_output_mode text_json` 设置。使用函数工具或 JSON Schema 时，需要分别声明工具调用或结构化输出能力。备用也要能处理主模型发出的同一种请求。详见[模型](models.md)。

## 怎么新建记忆向量连接，记忆向量的 key 怎么填

记忆向量用来按意思找记忆。先让她查有没有独立连接，或用 `/ai admin model connection` 自己看。已有可用的 API 配置时，告诉她用哪个配置、哪个向量型号和多少维即可。

- 超管本人可私聊给出向量服务地址、模型、维度与新值，见[直接接入](models.md)。普通正文进入聊天模型和历史。要隐藏原值时用 `/ai secret embedding`。
- 首次接入新的 OpenAI 兼容服务，超级管理员本人私聊发 `/ai secret embedding <基础地址> <模型名> <维度> <密钥>`。填服务商给的 API 基础地址和向量模型实际输出的维度。这条命令不会覆盖已有连接。
- 只换已有连接的密钥，超级管理员本人私聊发 `/ai secret connection embedding <密钥>`。不会更改原先共用密钥的聊天配置。

夜间整理、自省和向量检索可以分别切换。说清要改哪些连接、是否也换备用。只添加供应商会保留原设置。向量模型可以在线切换，生效时会保留原索引并切换到对应的索引。只换密钥不需要重建索引。

发过密钥请及时撤回平台原消息。保存后用 `/ai admin memory embedding status` 查看状态。要验证服务能否返回向量，用 `/ai admin memory embedding doctor`，会实际请求接口，可能收费。

## 怎么改记忆向量维度和记忆查询指令

- `/ai admin model connection add embedding main <模型ID>` 沿用已有 API 配置 main 的地址和密钥。用 `/ai admin model connection edit embedding model <模型ID>` 换型号。
- `/ai admin model connection edit embedding provider openai_compatible` 使用兼容接口，这是从聊天连接创建时的默认值。用 `/ai admin model connection edit embedding provider qwen_dashscope` 切换千问原生接口，需要该接口的地址和密钥。
- `/ai admin model connection edit embedding dimensions 1024` 改向量维度。千问原生接口只支持 1024 维，用 `/ai admin model connection edit embedding query_instruct <指令>` 改千问的查询指令。
- `/ai admin model connection disable embedding` 停用，改成 enable 再开。移除独立连接用 `/ai admin model connection delete embedding`，保留密钥并恢复原设置。

独立连接的开关和型号优先于原设置。超级管理员可以让 Yuki 用 `yuki("config set memory.embedding_enabled false")` 暂停向量服务，用 `yuki("config unset memory.embedding_enabled")` 恢复原配置。独立连接已停用时，需先启用该连接。新索引就绪前仍可按关键词查找记忆。

## 今天记了什么

在私聊中用 `yuki("memory list")` 看最近写入的记忆，追加日期可查某天。超级管理员可用 `yuki("memory list all")` 查看所有人的记录。日期看实际写入时间，夜里整理昨天的对话时，新记忆算在整理那天。

## 向量索引怎么调

用 `/ai admin config search embedding` 查后台索引开关、每批任务数、轮询和重试间隔、文本长度、请求超时、并发和查询向量缓存。这些设置都可在线修改。超级管理员可以让 Yuki 用 `yuki("config set memory.embedding_http_concurrency 3")` 把并发数调到 3。已发出的请求和已领取的任务会继续完成。改文本长度会切换索引，已有记忆可能需要重新生成向量，可能收费。

缓存能用多久看 `memory.embedding_query_cache_ttl_seconds`，能放多少条看 `memory.embedding_query_cache_max_entries`。缩短有效期或调低容量会清理过期或多余的缓存。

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
- 没有配记忆向量连接时只按文字搜，其他功能照常。
- 重建语义索引会调用付费接口。

## 相关

- 设置：`/ai admin config list memory`。
- 重建画像或改经历目录，在服务器上做，见[记忆维护工具](memory-tools.md)。
