---
name: subscription-monitor
kind: feature
summary: 订阅监控：自带的插件，盯着 RSS、Atom 或 JSON Feed，有合适的更新就告诉你。
keywords: 订阅, rss, atom, 盯网站, 网站更新, 新文章提醒, 博客更新, 新闻监控, 发新版, feed, monitor, subscription-monitor
---
## 做什么

隔一段时间查一次你给的订阅地址，有新内容就让她按你写的条件判断，符合才通知。

## 怎么说

由超级管理员发命令，插件 ID 是 `subscription-monitor`：

- 添加：`/ai plugin run subscription-monitor monitor add <名字> <地址> group:<Space ID> <条件>`。发到私聊就写 private 加 Person ID。名字用小写英文开头，只能有小写英文、数字、- 和 _。
- 例子里的条件可以写“只通知正式发布的新版本，说明版本号”。
- 用 `/ai plugin run subscription-monitor monitor help` 看用法。把 help 换成 list 看列表，status 看同步状态，show 后加订阅名看完整配置。暂停、恢复、删除分别用 pause、resume、remove 后加订阅名。

## 通知条件

可以先按包含或排除的关键词过滤，再请她判断。内置条件包括有更新就通知、只看正式发布、只看明确的重置时间。自定义判断条件优先。想在第一次同步时也处理最近的几条，可以在完整配置中改用回放。

状态里“已接纳”只表示她收到了事件。是否符合条件、有没有发出、平台是否确认，要看这次处理和发送的回执。

## 谁能用

只限超级管理员。

## 限制

- 要先启用，见[插件](plugins.md)。
- 默认每 300 秒查一次。第一次只记下现有内容，不通知。
- 只认 RSS、Atom、JSON Feed。普通网页、X 的主页地址不行。
- 不要把带密钥的地址放进去。
- 没有新内容时不用模型，有新内容才用。
- 一条订阅最多通知 4 个目标。要设几个目标，或者按关键词筛选，把 add 换成 set，后面写完整的 JSON。
