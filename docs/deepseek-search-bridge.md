# 独立模型搜索和外部搜索服务

主对话与搜索分别选择连接。例如，主 Agent 通过 AGM 的 Chat Completions 执行完整函数合同，
其 `web_search` 单独请求同一网关的 Gemini Google Search；也可使用显式 Anthropic Messages
或 Responses 搜索连接。搜索只收到查询及检索条件，不携带主对话历史、私有协议或函数清单。
本文件保留原有路径，旧 DeepSeek 搜索文档链接继续有效。

## 选择连接

安装向导、Admin API 与 `yuki admin model apply` 使用同一套模型搜索配置生成和校验逻辑。
未配置的搜索项按主连接补齐；显式关闭、搜索模式、外部后端和手选连接保留原选择。
默认生成沿用用户模型、密钥引用与超时，在配置加载或保存时完成，不在搜索失败后重猜路由。
全局 `WEB_MODE=native` 允许联网，连接的 `search_mode="native"` 则专指内联原生工具。

| 主连接 | 模型搜索默认配置 |
| --- | --- |
| 官方 DeepSeek Chat Completions / Responses | 保留主协议，生成 DeepSeek Anthropic Messages 独立搜索连接，共用原密钥引用，无需 Claude 账户 |
| Gemini GenerateContent、Anthropic Messages、Responses（含中转） | `search_mode="bridge"`，沿自身连接另发一次只带搜索工具的请求 |
| Chat Completions：OpenAI、Azure、xAI、千问、Kimi、MiniMax、豆包、OpenRouter 与自定义中转 | 生成 `<id>_search`，同一地址、密钥和模型，走 Responses |
| 智谱 Chat Completions | 同上，地址由 `/api/paas/v4` 换成同一主机的 `/api/v1` |
| Groq、Mistral、硅基流动、Together | 供应商没有带来源的搜索接口，不生成连接；读网页照常 |

默认不用 `native`：内联搜索的结果只有当次请求看得到，下一轮就没有了，它还会顶掉读网页的工具；
地址不支持搜索时，整条聊天请求会一起被拒。分开以后，不支持的地址只让那一次搜索报错。
豆包需先在火山方舟控制台开通联网内容插件，否则搜索返回 403。

自定义网关沿用自己的地址，不会根据 Provider 名称把密钥发送到官方服务，生成的搜索连接与聊天始终在同一主机。
DeepSeek 与智谱的聊天地址不是上述已知路径时不猜搜索地址，应明确配置独立搜索连接；主地址带用户信息（`user:pass@`）或查询串时同样不自动生成，地址里的凭据不会被复制进模型文件或读取结果。没有可用的模型搜索时，搜索如实不可用，
不因缺少无关的 Tavily 密钥阻止 Bot 启动。声明能力及本地配置验证不证明端点真实可用。

可用 `yuki admin model show` 读取现行配置与 revision，修改完整 TOML 后执行
`yuki admin model apply ./models.toml --revision <revision>`。例如，独立 Gemini 搜索连接：

```toml
schema_version = 3
search_backend = "model"
search_connection = "google_search"

[profiles.google_search]
provider = "agm"
protocol = "gemini"
base_url_env = "GEMINI_BASE_URL"
api_key_env = "AGM_API_KEY"
model_env = "GEMINI_MODEL"
timeout_seconds = 180.0
max_retries = 0
default_temperature = 0.1
default_max_output_tokens = 8192
thinking_mode = "enabled"
reasoning_effort = "medium"
```

这是新增搜索连接的片段，保留原有任务 routes 和主 Profile。主 Chat 可设置
`search_mode="bridge"` 明确使用该搜索连接，或通过 `external` 使用顶层选定的后端。
主 Profile 内的 `search_connection="连接ID"` 为本地搜索单独选择模型连接，适用于
`bridge`、`external` 和 `both`，优先于顶层后端及连接；`native` 继续使用内联搜索。
`bridge` 两处都未指定连接时，仅支持原生搜索的连接可直接沿用自身。默认生成的独立搜索连接
绑定在对应主 Profile，聊天与插件使用不同模型时分别保留各自的搜索模型及凭据。
顶层 `search_backend` 可选 `model`（默认）、`tavily` 或 `deepseek`。密钥是否存在不改变选择。全局 `WEB_MODE=disabled` 仍禁用联网能力；
未设置开关或旧 `WEB_ENABLED=true` 使用 `native`，旧 `WEB_ENABLED=false` 继续关闭。
显式 `WEB_MODE=tavily` 或 `search_backend="tavily"` 保留 Tavily 选择。

网关可明确创建 Gemini 搜索连接，沿该网关的 API key 引用；`/v1beta` 等路径需按网关实际配置核对。
修改供应商名称不会重设已有协议、地址或连接。

独立搜索支持 Gemini GenerateContent、Anthropic Messages 和 Responses。Responses 也可
在主对话中内联原生搜索，两种用途分开配置。DeepSeek Responses 原生搜索仍未
经过可用性验证，不自动启用；DeepSeek 模型搜索可由配置生成的或用户手选的 Anthropic 搜索连接执行。
OpenRouter 的搜索工具名为 `openrouter:web_search`，豆包另带 `sources`，由适配器按供应商写出。

## 外部搜索和读页

要直接请求 [DeepSeek Search](https://api-docs.deepseek.com/zh-cn/guides/search/) 和
[Fetch](https://api-docs.deepseek.com/zh-cn/guides/fetch/)，可在安装向导选 `deepseek`，
或设置 `WEB_MODE=native`、`WEB_SEARCH_BACKEND=deepseek` 和 `DEEPSEEK_SEARCH_API_KEY`。
它们各自可能计费。主模型、网关与订阅凭据不会自动转给外部服务。

已有模型文件时，将下列字段合入相应位置，保留其他连接、密钥别名、模式及路由。
顶层选择只影响继承者。仅在没有 `[search]` 段时直接取部署变量中的专用密钥。
已有此段时按后端读取对应引用，未配置引用或缺钥时该服务不可用。

```toml
search_backend = "deepseek"

[search]
deepseek_api_key_env = "DEEPSEEK_SEARCH_API_KEY"
tavily_api_key_env = "TAVILY_API_KEY"
```

若只改主聊，请保留顶层后端，在主聊自己的 Profile 内设置 `search_mode="external"` 和
`search_backend="deepseek"`，移除该 Profile 的 `search_connection`。后端也可选 `tavily`。
插件会话和主聊共用 Profile 时，先按用途分开。保留协议允许的内联工具时可以选择 `both`。
`bridge` 和指定模型连接的 Profile 继续走模型。插件 SDK 直调独立于调用它的 Agent，
只有主聊或插件会话至少一方继承顶层本地搜索时才有对应默认搜索，否则只能本地读页。
因此即使只改主聊，也要检查 SDK 是否仍有继承者。全局关闭时这些工具均不可用。

网页读取可在主聊或插件会话各自使用的 Profile 下单独选择。超级管理员可私聊说
“保持现有模型，主聊用 DeepSeek 搜索，读网页直接访问原站”。同一配置名供多个用途使用时，
先核对使用者。以下示例以 `main` 为配置名。

```text
/ai admin model search profile main auto external deepseek
/ai admin model edit main read_backend direct
/ai admin model show
```

`read_backend` 可选 `direct`（Yuki 服务器直读）、`tavily`（Tavily Extract）或
`deepseek`（DeepSeek Fetch）。后两者会收到所选网址，沿各自的独立凭据执行。
`/ai admin model unset main read_backend` 恢复默认选择。用独立模型搜索或无搜索服务时默认直读，
外部搜索默认由同一家读网页。只用内联原生搜索的模型不声明本地读页工具。插件 SDK 直调
保持自己的默认选择。若要回退到不认识该字段的旧版，先撤销各 Profile 的读页覆盖。

超级管理员可用私聊工具 `model apply` 的 `connections["search.deepseek"].key`
指定本人消息中的密钥行。`search` 仍只代表 Tavily。也可用
`/ai secret connection search.deepseek <密钥>`。添加密钥不会切换服务。
`model search profile main auto external deepseek` 只改 main，
`model search backend deepseek` 改全局后端。查看 `model show` 核对已载入配置。
恢复时还原原来的后端、模式和搜索连接，原来未指定才用 `auto`。降级前用当前版本
恢复旧版可读配置，移除新增的 Profile 后端与 DeepSeek 专用引用，保留其他后续修改和原密钥。

独立 Search 只向 `POST /v1/tools/search` 发送 `query`、`count` 和 `need_content=false`。
时间区间按含起点、排终点折为 UTC+8 日历日，查询末尾加起始前一天的 `after:` 和
末日后一天的 `before:`。最近一天从今天起算，最近一周含今天共七天，月和年按日历回推。
这些条件未经逐条验证，来源日期缺失时留空。限定只搜新闻会返回 `unsupported_filter`。
独立 Fetch 只在明确读页时向 `POST /v1/tools/fetch` 提交一个通过公开地址校验的网址，
不发送阅读问题。标题和 Markdown 正文关联原网址，无法从本机证明第三方如何解析 DNS 或跟随跳转。

## 来源、读取与失败

- Gemini 只认 `groundingMetadata.groundingChunks[].web` 的真实 URL/标题。
- Anthropic 只认与原 `server_tool_use` 配对的 `web_search_tool_result` 及结构化引用。
- Responses 识别真实 `web_search_call` 的 `action.sources`、智谱的 `result` 和引用 annotations。

模型正文的链接、总结或“已经搜索”不证明来源。没有真实来源或请求失败时直接报错，
搜索和读页失败都不会切换后端。

搜索只返回上游已经提供的来源、正文和总结；不追加网页抓取、DeepSeek Fetch 或 Tavily Extract，
不自动开启 `include_raw_content`。`read_webpage` 是单独的页面提取，可明确读取历史 URL，
不要求链接先出现在当前输入或本轮搜索中。
直读复用公共地址校验、DNS 固定和重定向检查的 HTTP
下载器，提取 HTML 或纯文本，不因存在外部服务密钥而切换提取后端。
该下载器默认使用标准系统/环境代理，支持 HTTP、HTTPS 与 SOCKS5 代理；网页下载沿
`WEB_TIMEOUT_SECONDS`，不借用搜索模型的超时。原网站域名用于 `NO_PROXY` 和 TLS 校验，
网络连接仍固定在已校验的公网 IP。原生启动、Docker 与 Mihomo 示例见[代理配置](operations/http-proxy.zh-CN.md)。
显式 Tavily 后端的搜索与页面提取分别调用；返回内容保持原来源。
插件 `WEB_SEARCH` 不包含 `WEB_READ` 权限，独立调用继续核原批准。
提取失败时明确返回错误，
不把 `provider_summary` 冒充网页原文；总结保留上游模型生成的来源说明。

模型看到的来源字段各有其义：`snippet` 是上游给出的摘录，`relevant_content` 只放真正取得的
正文，两者都没有的来源只是引用链接（可能是上游跳转地址，如 Gemini 的 grounding 跳转），
正文用 `read_webpage` 读取。没有标题时不拿 URL 充当标题，同一 URL 的多次引用合并取首个
非空标题。时间范围只是交给上游的要求，搜索结果带 `date_filter_unverified`，日期以来源的
`published_at` 或原文为准；`partial_failure` 表示原生步骤未完成或外部返回部分失败、部分来源无效。外部接口按规范 URL 首次出现顺序归并，摘要不充当正文。独立模型搜索没有可核对
来源时 `no_search_evidence` 说明上游是否执行过搜索；上游超时、限流或 5xx 返回
`search_upstream_unavailable`。本地直读的标题取页面 `<title>`，正文只出现一次。
本地直读失败按阶段返回：`dns_failed`、`proxy_virtual_address`、`private_url`、`timeout`、
`http_error`（含状态码）、`unsupported_page`（含实际内容类型）、`empty_page`，错误不带 URL、
响应正文或代理设置。

## 预算、缓存与升级

`web.search_depth` 只用于 Tavily。`web.search_max_results` 指定请求条数，实际条数由上游决定。
`web.timeout_seconds` 用于本地直读和两个外部服务。`web.max_retries` 仅用于外部服务连接未建立、
连接池等待超时或 HTTP 429 限流时的重试。已发送后超时、丢失响应和 5xx 不自动重发。
两个外部服务沿原工具计量，不产生辅助模型请求，也不使用模型搜索缓存。

模型搜索使用所选 Profile 的超时、输出预算与显式限额，实际付费调用计入原 Work 的辅助请求
预算。保留真实 request ID、来源和 token/cache 用量；上游未报告的部分仍为未知。
超时与未知结果不授予重新付费请求的资格，也不重做已确认效果。

检索结果缓存位于 `WEB_SEARCH_BRIDGE_STATE_PATH`，与模型前缀缓存分开，按实际搜索连接、
模型、参数及凭据隔离。缓存不代替执行处的来源、权限或预算核验。仅修改任务路由或搜索 Profile 时，当前 Runner 保留固定选择。新根使用新路由，等待中的 Work 唤醒时按实际恢复出的模型链选择搜索。更改 `[search]` 连接段或其有效密钥时按[配置加载规则](architecture/model-providers.md#非聊天模型连接)重启。

同一轮中并发的同键 Bridge 请求按现有缓存键等候。只有写入缓存的完整结果可供后一调用复用。
每个工具仍有自己的权限判断和回执。若在完整结果写缓存时取消，已开始的 SQLite 操作结束后才交给下一调用重新检查。失败、结果不完整及未能缓存的结果不共享。
不同查询、条件、连接或凭据照常独立。REST 检索和提取仍按各次真实请求执行。

独立搜索缓存使用 `independent-native-search-v3`，明确读页使用 `direct-page-v3`
URL/问题键（来源字段语义变化后不复用旧条目）；旧缓存自然到期，保留时间不变。这与模型前缀缓存无关。
迁移 `0130` 删除 `web.extract_max_results`、`web.source_max_runs_per_conversation`
在全部 scope 的现行覆盖，保留管理历史；对应环境变量与热配置已退出，不提供兼容开关。
新结果保存在原工具回执及 artifact 链，不再向 `web_search_runs/web_search_sources`
重复写来源索引；旧表保留原保留期清理及人物隐私删除。已付或未知请求仍按原 ID、
回执与原协议恢复，不因工具声明或缓存升级重新购买请求。

旧 `WEB_SEARCH_BACKEND=deepseek_anthropic` 与原 `search_connection` 由升级 reader 保持
原有官方 Anthropic 地址、`deepseek-flash` 和密钥来源，不改写主对话 Profile 的协议。
新配置使用独立的 Anthropic 搜索 Profile，模型、地址都来自显式配置，不在桥中写死。
旧 `WEB_TIMEOUT_SECONDS` 显式值继续生效，不因升级自动覆盖。
退役的 `native_with_tavily_fallback` 不再接受；配置应明确选择 `native`、`tavily`、`both`
或 `disabled`。`both` 只声明两种可用工具，不表示失败后切换后端或重新付费请求。

保存后查 `apply_mode`、`matches_loaded` 确认是否生效。配置生效，不证明上游模型的原生搜索、全文读取或缓存计费已验收。
真实端点能力、QQ 工具回合和费用分别核实。完整约束见[模型供应商说明](architecture/model-providers.md)。

协议参考：[DeepSeek Anthropic 兼容接口](https://api-docs.deepseek.com/guides/anthropic_api/)、
[Gemini Google Search](https://ai.google.dev/gemini-api/docs/google-search/)、
[Anthropic Web Search](https://platform.claude.com/docs/en/agents-and-tools/tool-use/web-search-tool)。
协议文档不证明某个自定义端点已通过真实搜索或计费验收。
