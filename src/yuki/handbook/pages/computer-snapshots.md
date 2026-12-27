---
name: computer-snapshots
kind: feature
summary: 电脑快照：给她的整台电脑拍一份还原点，装坏了可以退回去。
keywords: 快照, 还原, 恢复电脑, 回滚, 备份电脑, 装坏了, 还原点, snapshot, restore
---
## 做什么

快照保存她整台电脑的软件、文件和浏览器登录状态。还原会把整台电脑退回到那一刻。

系统按部署设置的间隔自动检查，有变化时拍一份。可查看快照列表，核对最近一次成功拍摄的时间。

## 怎么说

- “装之前先拍个快照。”
- “刚才那个装坏了，还原到装之前。”

还原不能撤回，她会先说明影响，等你单独确认一次。在 Yuki Desktop 的电脑页也能拍和还原。

她用 `yuki("environment snapshots")` 查看已有快照，`yuki("environment snapshot")` 拍一份，`yuki("environment restore <快照 ID>")` 请求还原。

## 谁能用

所有人能用 `/ai admin environment` 看运行状态和资源限额，用 `/ai admin environment snapshots` 列出快照编号和状态。拍摄和还原快照只限超级管理员。请求被接收后，再查看状态确认是否完成。

## 限制

- 新的成功后才删旧的。保留份数由部署者设置 `YUKI_SANDBOX_SNAPSHOT_KEEP`；隔多久检查一次由 `YUKI_SANDBOX_SNAPSHOT_INTERVAL_HOURS` 决定。
- 还原是整台一起退，快照以后新做的文件会没有。先把要留的发出来。
- 正在跑的命令会中断。
- 不包括她的记忆、聊天记录和已经发出的文件。那些见[备份](backup.md)。

## 相关

工具：`computer(action=snapshot)`、`computer(action=restore)`、`get_environment`。
