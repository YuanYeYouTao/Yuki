---
name: people-admin
kind: feature
summary: 人物和账号管理：超级管理员合并重复的人、改名、停用、转移账号，管理她自己的平台账号。
keywords: 合并人物, 同一个人两份, 改名, 拉黑, 停用某人, 屏蔽, 账号转移, 绑错人, 授予管理员, person, binding, presence, 黑名单, 给别人管理员, 拉黑一个人
---
## 做什么

- **人物**（person）：认识的每个人。
- **账号**（binding）：某个平台账号属于谁。
- **她的账号**（presence）：她自己在各平台上的账号。

## 怎么说

超级管理员直接说就行，例如“把这个人停用”“给某某管理员”。也可以发命令，编号用内部 ID，可以先列出来看。

- 看人：`/ai admin person list`、`/ai admin person show <Person ID>`。
- 新建：`/ai admin person create <名字>`。
- 改人：`/ai admin person rename|enable|disable|merge|forget <Person ID>`。rename 后面写新名字，merge 后面写要并到谁。
- 给或收回管理员：`/ai admin person grant|revoke <Person ID>`。
- 看账号：`/ai admin binding list|show`。
- 改账号：`/ai admin binding attach|enable|disable|unbind|transfer`。
- 她的账号：`/ai admin presence list|show|register|unregister|enable|disable|transfer`，只管收不收消息用 `/ai admin presence ingest-enable|ingest-disable`。

不想让某个人用她，把那个人 disable 就行。

## 谁能用

改动只限超级管理员。每个人都能看自己的资料和账号，也能删除自己的全部数据，见[忘掉我](forget-me.md)。

让她来做合并、转移账号、授予管理员和删除数据时，她会先说明影响，再请你单独确认一次。自己打命令则直接执行。

## 限制

- 合并和 forget 都不能撤销。合并后历史保留各自的来源；forget 会删掉这个人的资料、记忆、聊天记录、安排和任务。
- 转移账号只影响以后，过去的消息还算原来的人。
- 自己绑自己的账号不用管理员，见[关联账号](account-link.md)。
