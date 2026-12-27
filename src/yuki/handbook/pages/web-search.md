---
name: web-search
kind: feature
summary: 联网搜索和读网页：查最新消息、价格、版本，打开你给的链接。
keywords: 全局搜索后端, 默认搜索连接, 备用模型单独联网, 搜索模式, Tavily 密钥, model search, 搜索, 上网, 联网, 查一下, 搜一下, 新闻, 最新, 网页, 链接, 打开网址, 总结这篇文章, google, 百度, search, web_search, read_webpage
---
## 做什么

- 搜索公开信息，带上来源。可以限定最近一天、一周、一月、一年，或者一段日期，也可以只搜新闻。
- 打开一个公开网页，读正文。

遇到会变的事，比如价格、版本、赛果、谁在任，她应该先查再答。

## 怎么说

- “查一下这个库的最新版本。”
- “最近一周有什么相关新闻？”
- “读一下这个链接，讲讲重点。”

## 怎么改联网搜索

超级管理员用 `/ai admin model search` 查看已保存的全局设置和各模型的选择。改动是否要重启看回执。

- `/ai admin model search mode disabled` 关闭联网。模式还可选 native、tavily、both，写 auto 恢复部署设置。
- `/ai admin model search backend model` 选择模型搜索后端，或用 tavily 选择已配好密钥的 Tavily。用 auto 恢复部署的后端选择。
- 已有独立搜索连接时，超级管理员本人私聊发 `/ai secret connection search <密钥>` 设置 Tavily 密钥，请及时撤回平台原消息。重启后生效。填密钥不会自动开启搜索或切换后端。
- `/ai admin model search default <配置名>` 指定全局默认搜索连接。写 auto 取消指定。已有的单独搜索设置优先，如需让主配置 main 使用全局默认，发 `/ai admin model search profile main auto`。
- `/ai admin model search profile spare wide bridge` 让 spare 通过 wide 单独搜索，无须先把 spare 切到主位。这里也能选 native、both、external 或 auto，取决于协议和模型能力。`/ai admin model search profile spare auto` 恢复自动选择。

## 谁能用

所有人。

## 限制

- 要登录、付费或不公开的网页读不到。需要登录的可以试[她的浏览器](computer-screen.md)。
- 搜索用的是模型服务商的搜索能力。少数服务商没有带来源的搜索接口，那时要另配一个 Tavily 密钥，否则搜不了，只能读网页。
- 没有真实来源时会报失败，不会拿记忆冒充搜索结果。
- 搜索词只写问题需要的内容，不会带上聊天记录。

## 相关

- 工具：`web_search`、`read_webpage`。
- 设置：`/ai admin config list web`，例如 `web.search_max_results`，默认 5 条，只在用 Tavily 搜索时有效。
- 搜索走哪条连接在模型配置里，见[模型](models.md)。
