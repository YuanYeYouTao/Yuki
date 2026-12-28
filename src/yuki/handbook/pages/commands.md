---
name: commands
kind: feature
summary: 聊天命令：以 `/ai` 开头的命令一览，想知道有哪些命令、某个命令归哪一页时看。
keywords: 命令, 指令, 斜杠命令, 有什么命令, 命令大全, 命令列表, 帮助, help, commands, /ai help, /ai ping
---
## 做什么

以 `/ai` 开头的命令由程序直接处理。大多数不花模型费用。试连模型、切换聊天主备、`/ai compact`、`/ai automation run`、手动启动的记忆整理和调用模型的插件命令都可能收费。单发 `/ai` 或 `/ai help` 会列出命令。管理命令另看 `/ai admin help`。

## 怎么说

- 看帮助：`/ai help`。
- 看她在不在线：`/ai ping`，会回 pong 和耗时。
- 群里可以先 @ 她再写命令，例如 @Yuki 后面跟 `/ai status`。

一般设置可以直接跟她说，见[一句话管理她](manage.md)。超级管理员本人也能在私聊用平常的话[接入模型供应商](models.md)。发过密钥请及时撤回平台原消息。

## 命令归哪一页

- 会话：`/ai new`、`/ai compact`、`/ai stop`、`/ai status`，见[会话](sessions.md)。
- 身份：`/ai whoami`、`/ai link`，见[关联账号](account-link.md)；`/ai forgetme` 见[忘掉我](forget-me.md)。
- 记忆：`/ai memory`、`/ai preference`，见[记忆](memory.md)和[偏好](preferences.md)。
- 超管可私聊直接说明地址、型号和用途。普通明文会进入对话和历史。隐藏原值时用[模型和连接密钥](models.md)命令 `/ai secret model|provider|connection|semantic|embedding`。
- 私聊发 `/ai secret set` 保存本人的[命令密钥](command-secrets.md)。
- 定时安排：`/ai automation`，见[定时安排](schedules.md)。
- 插件：`/ai plugin run`，见[插件](plugins.md)。
- 群开关：`/ai on`、`/ai off`，见[群管理](groups.md)。
- [一键更新](install-upgrade.md)用 `/ai admin update` 查版本，在私聊用 `/ai admin update inventory` 查本人清单、`/ai admin update status` 查回执。
- 管理：`/ai admin`，见[设置](settings.md)、[人物和账号管理](people-admin.md)、[模型](models.md)、[排查](diagnostics.md)。

## 谁能用

普通命令谁都能用，只作用于自己的数据。例外是 `/ai stop`：在群里谁发都会停掉这个群里正在做的事。群里的 `/ai new`、`/ai compact`、`/ai on`、`/ai off` 只有超级管理员能用。`/ai admin` 里查状态、设置、模型和用量谁都可以，全局修改只限超级管理员。本人可以管理自己的记忆、偏好和定时安排等，具体看 `/ai admin help`。

## 限制

- 命令必须是用户自己发的消息。语音里念出 `/ai` 不会执行，她自己发的文字也不会执行。
- `/ai` 后面不是命令时，会当成普通聊天交给她。命令对但参数写错，会提示格式。
- 她要你确认时，单独回“确认”加号码就行，不用写成 `/ai confirm`。
- 命令只在聊天平台里有用。在 Yuki Desktop 和编辑器里发，会当成普通聊天。
