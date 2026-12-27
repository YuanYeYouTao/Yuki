---
name: arch-memory-search
kind: architecture
summary: 记忆的查找和来源：你怎样搜到一条记忆，谁能看到什么，过期和听来的怎么处理。
keywords: 记忆搜索原理, 搜不到记忆, 向量, 语义搜索, 证据, 来源, 谁说的, 听来的, 过期, 隐私边界, 别人的记忆, embedding, evidence, retrieval, 第三方, 从记忆里找
---
## 怎么找

先按权限圈出能看的，再同时用两种办法找，把结果合在一起排：

- **按字面**：词出现在内容、标题或人名里。长查询会分批查，末尾的词也参与。
- **按意思**：需要部署者配置向量模型。没配也能用，只是要说得更接近原话。

没有自动带入：不搜就看不到，除非它在常驻的那部分里。

## 谁能看到什么

- 本人的：本人能看。
- 别人的：和对方同在过一个群的人，能查到关于对方的事实，包括对方私聊里告诉你的。
- 群的：在过那个群的人。
- 你自己的：公开的到处能用，私聊和群里产生的只留在原处。

依据的原话管得更严：群里说过的都能显示，别人的私聊和工具的回执只告诉你有几条。

## 来源和期限

- 听别人说的，记成转述，不会进画像，也不会写成本人说过。
- 夜间整理写某个人的事，必须有那个人自己说过的话。
- 只有明确带期限的才会到期。时间久、很少用，都不会让记忆自动消失。

## 为什么这样

先圈权限再搜，意思再接近也越不过权限。向量只是索引，坏了可以重建，不影响记忆本身。

## 怎么判断

- 搜不到，但原话里有：记忆里没沉淀过，用 `read_chat` 查原话。
- 显示有隐藏的依据：来自别的私聊或工具回执，如实说“有别的来源，但这里不能看”。
- 结果写着降级：向量服务出问题了，字面搜索还正常。
- 查索引状态：`/ai admin memory index status`、`/ai admin memory embedding status`。检查一致性：`/ai admin memory doctor`。

## 原文

`docs/architecture/memory-v2-retrieval.md`、`docs/architecture/memory-v2-embedding.md`、`docs/architecture/memory-v2-lifecycle.md`、`docs/architecture/memory-v2-quality.md`、`docs/architecture/memory-v2-third-party-facts.md`。
