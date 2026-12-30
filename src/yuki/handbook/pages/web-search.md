---
name: web-search
kind: feature
summary: 联网搜索和读网页：查最新消息、价格、版本，打开你给的链接。
keywords: 读网页, 本地直读, 读页服务, 全局搜索后端, 默认搜索连接, 备用模型单独联网, 搜索模式, DeepSeek 独立搜索, DeepSeek 搜索密钥, DeepSeek Fetch, Tavily 密钥, model search, 搜索, 上网, 联网, 查一下, 搜一下, 新闻, 最新, 网页, 链接, 打开网址, 总结这篇文章, google, 百度, search, web_search, read_webpage
---
## 做什么

- 搜索公开信息，带上来源。可以限定最近一天、一周、一月、一年，或者一段日期。仅搜新闻取决于服务商是否支持。
- 打开一个公开网页，读正文。

遇到会变的事，比如价格、版本、赛果、谁在任，她应该先查再答。

## 怎么说

- “查一下这个库的最新版本。”
- “最近一周有什么相关新闻？”
- “读一下这个链接，讲讲重点。”

## 怎么改联网搜索

超级管理员可以在本人私聊说“主聊天模型和插件都别动，只把主聊天的联网搜索换成 DeepSeek 独立接口”。可以在同一条消息里另起一行给专用密钥，明确允许使用它。她会核对各用途的连接。同一份模型配置被多个用途共用时，先分开配置再改。没有单独指定读页方式时，读网页会跟随搜索设置。

用 `/ai admin model search` 查看已保存的选择，用 `/ai admin model show` 核对已加载的配置。更换独立搜索密钥或后端可在线生效。联网已开启时，`native`、`both` 和 `tavily` 之间可以直接切换。开启或关闭整套联网工具仍需重启。修改全局后端可能同时影响主聊、插件会话和插件直接调用。

超级管理员可以直接说“把 Tavily 的搜索深度调成 basic”或“每个独立搜索接口最多同时发两条请求”。搜索深度、外部接口并发、超时和重试次数都可以在线调整。直接读网页也用 `web.timeout_seconds`。通过模型搜索时，模型请求本身的超时由对应模型配置决定。

- `/ai admin model search mode disabled` 关闭联网。模式还可选 native、tavily、both，写 auto 恢复部署设置。
- `/ai admin model search backend model` 选择模型搜索。选外部服务可把 model 换为 deepseek 或 tavily。用 auto 恢复部署的后端选择。
- 给已有独立搜索连接换密钥时，超级管理员本人私聊发 `/ai secret connection search.deepseek <密钥>` 设置 DeepSeek 搜索密钥，或发 `/ai secret connection search <密钥>` 设置 Tavily 密钥。请及时撤回平台原消息。填密钥不会自动开启搜索或切换后端。
- `/ai admin model search profile main auto external deepseek` 只让 main 用 DeepSeek 独立搜索，解除它原来的模型搜索连接。换回时恢复原选择，只有原来未指定时才用 auto。
- `/ai admin model search default <配置名>` 指定全局默认搜索连接。写 auto 取消指定。已有的单独搜索设置优先，如需让主配置 main 使用全局默认，发 `/ai admin model search profile main auto`。
- `/ai admin model search profile spare wide bridge` 让 spare 通过 wide 单独搜索，无须先把 spare 切到主位。这里也能选 native、both、external 或 auto，取决于协议和模型能力。`/ai admin model search profile spare auto` 恢复自动选择。

## 单独选择读网页的方式

可以在本人私聊说“搜索仍用 DeepSeek，主聊读网页改成本地直读”。桌面端在“设置 → 模型”里编辑对应模型，在“高级”里改“读取网页”。API 和订阅模型都能设置。

- `/ai admin model edit main read_backend direct` 让 Yuki 所在的服务器直接访问公开网址。
- 把 `direct` 换成 `tavily` 或 `deepseek`，分别使用 Tavily Extract 或 DeepSeek Fetch。选中的服务会收到网址，需有对应的密钥。失败时不会自动换服务。
- `/ai admin model unset main read_backend` 恢复跟随搜索设置。使用独立模型搜索或没有搜索服务时，默认直接读网页。用外部服务搜索时，默认由同一家读网页。

`main` 要换成实际配置名。全局关闭联网或模型只用内联原生搜索时，不提供独立读页工具。

## 谁能用

所有人。

## 限制

- 要登录、付费或不公开的网页读不到。需要登录的可以试[她的浏览器](computer-screen.md)。
- 可以用模型服务商自带的搜索，也可以另配 DeepSeek 或 Tavily。独立搜索和读页可能分别计费。搜到链接也可能读不到正文。
- DeepSeek 独立搜索不能限定只搜新闻。DeepSeek Fetch 只收到选中的公开网址，不发送阅读问题。
- 没有真实来源时会报失败，不会拿记忆冒充搜索结果。
- 搜索词只写问题需要的内容，不会带上聊天记录。

## 相关

- 工具：`web_search`、`read_webpage`。
- 设置：`/ai admin config list web`，例如 `web.search_max_results`，默认请求 5 条。实际来源数由上游决定。
- 搜索走哪条连接在模型配置里，见[模型](models.md)。
