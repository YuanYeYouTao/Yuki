---
name: sharing
kind: feature
summary: 共享电脑和 Agent：把自己的 Agent 或收文件的文件夹授权给别人用。
keywords: 授权, 共享, 借用, 给朋友用, 分享 agent, 别人的电脑, 传文件给别人电脑, 撤销授权, Yuki-Received, share, grant, Codex 分享, 把自己的 Codex 借给别人, 让别人用我的 Codex, 分享给别人
---
## 做什么

有两种授权，互不影响：

- **Agent 授权**：让某个人通过她使用你电脑上的一个编码 Agent。
- **传文件授权**：让某个人往你电脑的 `Yuki-Received` 文件夹放文件，也能从里面取文件。文件夹以外都碰不到。

## 怎么说

电脑主人可以在 Yuki Desktop 里选人、选 Agent 或电脑、确认授权。超级管理员也能在私聊里直接请她分享自己的设备。

- 用 `/ai admin share list` 看 Agent 实例和授权，用 `/ai admin share grant <实例ID> <人物ID> <名称>` 分享。
- 用 `/ai admin share revoke <授权ID>` 收回授权。已经在跑的任务需要另外发 `/ai admin share stop <授权ID> [运行ID]`，看停止回执。
- 用 `/ai admin computer list` 看电脑和文件授权，`/ai admin computer grant <设备ID> <人物ID> <名称>` 允许互传，`/ai admin computer revoke <授权ID>` 收回。
- 普通成员在私聊里用这两个 list 命令就能看到别人给自己的授权。

被授权的人直接对她说：

- “用小明的 Codex 看看这个问题。”
- “把这张图传到小明电脑上。”
- “把那边做好的图拿回来发我。”

## 谁能用

电脑主人授权给具体的人，不是授权给群。被授权的人在私聊、群里、桌面端都能用。

## 限制

- 被授权的人不能直接在你电脑上跑命令、看屏幕，也不能持续盯着你的会话。但能翻看和接着用这个 Agent 以前的会话，包括你自己开的。
- 但 Agent 默认以完整权限在你电脑上工作，等于间接能做很多事。只给信得过的人。
- Agent 向主人要权限时，由主人批，被授权的人批不了。
- 接着做以前的会话时，被授权的人只能维持或缩小原来的范围。
- 传文件需要那台电脑的连接器够新，并打开“完整访问”。收到的文件不会自动删。

## 相关

工具：`get_tasks(agents)`、`copy_file(to_device)`、`start_subtask`。
