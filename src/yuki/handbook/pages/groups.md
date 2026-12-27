---
name: groups
kind: feature
summary: 群管理：新群怎么启用，怎样让她在某个群里闭嘴或回来，给单个群改设置。
keywords: 群, 启用群, 拉进群, 新群没反应, 禁言, 让她闭嘴, 关掉这个群, 开群, 群设置, /ai on, /ai off, groups.startup_enabled
---
## 做什么

每个群都有开关。关着的群，她不看、不记、不回，插件和定时安排也发不进去。

## 怎么说

由超级管理员在群里发：

- 启用：`/ai on`。
- 关闭：`/ai off`。

不在群里时用 `/ai admin group <Space ID> enable|disable`。在群里的完整写法是 `/ai admin group current enable|disable`。

## 谁能用

只限超级管理员。别人发没有用：群关着时没反应，开着时会回“操作未完成”。

## 新群

把她拉进群以后默认不启用，要发一次 `/ai on`。部署时也可以用 `ENABLED_GROUPS` 预先列出要启用的 QQ 群。其他平台的群都要发 `/ai on`。

## 只改这个群的设置

很多设置能只对一个群生效，在命令后面加“group current”。例如关闭这个群的自动接话：

`/ai admin config set conversation.auto_reply_enabled false group current`

## 限制

- 关群期间的消息没有记录，再打开也补不回来。
- 关群不会取消已经在做的任务，但结果发不进这个群，等待中的任务醒来时会失败。
- 退群要在聊天平台上操作。
- 启动时的默认在 `/ai admin config list groups` 这一类里，只能看有没有配，不能改，也不显示群号。
