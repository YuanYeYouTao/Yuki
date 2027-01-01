---
name: preferences
kind: feature
summary: 偏好：告诉她怎么称呼你、说话长短、哪些事别做，她以后照办。
keywords: 偏好, 习惯, 叫我什么, 称呼, 说话方式, 回复短一点, 不要用表情, 以后都这样, preference, /ai preference
---
## 做什么

记下你希望她怎样对你：称呼、语气、长短、禁忌。偏好也是记忆的一种，跨平台有效。

## 怎么说

- “以后叫我阿明。”
- “跟我说话简短一点。”
- “记住，别给我发表情。”

用命令：`/ai preference list` 看，`/ai preference set <键> <值>` 写，`/ai preference delete <键>` 删。例如 `/ai preference set 称呼 阿明`。

## 谁能用

每个人管自己的。超级管理员可以管别人的：`/ai admin preference list user <Person ID>`，`/ai admin preference set|delete` 也在后面加“user 加 Person ID”，不加就是管自己的。

## 限制

- 偏好列表只在私聊里显示。群里设置或删除偏好时，回执不会显示旧值。命令本身会被群友看见。
- 这是请她照做，不是硬开关。要一定生效的设置，见[设置](settings.md)。
