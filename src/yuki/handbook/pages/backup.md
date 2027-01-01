---
name: backup
kind: feature
summary: 备份：要备份哪些东西才不会丢记忆和聊天，怎么搬到另一台机器。
keywords: 备份, 迁移, 搬家, 换服务器, 数据在哪, 丢数据, 恢复数据, 数据库, backup, migrate, yuki.db, 数据存在哪里
---
## 做什么

她的记忆、聊天和任务都在部署者自己的机器上，没有云端备份，要自己备份。

## 要备份什么

停下服务，把下面这些放在同一时间点备份：

- 整个部署目录。最要紧的是 `data`（数据库、任务记录）、`.env`、`character`、`config`、`webui-config`、`plugins`、`workspace` 和 `social-transfer`。用 SnowLuma 接 QQ 的，还有几个 `snowluma` 开头的目录。
- Docker 的数据卷，里面有她电脑里的文件。

只备份数据库不够，任务的执行记录和文件在别处。

## 怎么说

- “备份好了吗？”她不会自动做这个备份，要部署者来做。
- “怎么检查备份？”在她的程序镜像里运行 `python scripts/verify_work_backup.py <数据库> <数据目录>`，只读不改。

## 谁能用

部署者。

## 限制

- [电脑快照](computer-snapshots.md)只包括她的电脑，不包括记忆和聊天，不能代替备份。
- 不要用旧备份盖掉新数据，之后的聊天和回执会没有。
- 备份里有密钥和私聊，要放在安全的地方。

## 相关

升级时的完整步骤在 `docs/upgrade-4.2.3.md`，任务记录的备份说明在 `docs/operations/work-evidence-backup.md`。
