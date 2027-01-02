# 模型供应商与协议合同

## 非聊天模型连接

可编辑文档的 Profile 可选字段以 JSON `null` 表示“未设置”：保存时省略对应 TOML 字段，
解析继续使用 `ModelProfile` 的现有默认；明确的 `false`、推理 `none` 档位等值原样保留。
关闭尚未配置的 Embedding 可只提交 `enabled=false`；其未填写的 provider/维度由后端现有
DashScope 默认提供，不要求前端虚构连接。启用时仍需要真实的端点和模型。

同一 v3 `model_profiles.toml` bundle 可包含 `[embedding]`、`[vision]`、`[asr]` 与 `[search]`。
前三段显式保存 `enabled`、端点、模型和 `api_key_env`；视觉使用现有 Chat Completions 适配，
ASR 可明确选择 `chat_completions`、`audio_transcriptions`，或 `deepseek`、`minimax`、`xai`、`gemini` 各自的转写接口；Embedding 使用 DashScope 原生
或 OpenAI 兼容 `/embeddings`。`[search]` 分别用 `tavily_api_key_env` 与 `deepseek_api_key_env` 引用外部搜索密钥，另有可选的 `mode`。
`mode` 使用原有 `disabled/native/tavily/both`，与已有搜索路由共同确定运行方式。

段存在时采用该段，不用旧设置补全；`enabled=false` 明确关闭，不退回另一套连接。
表情识别与插件看图由声明了 `image_input` 的主模型完成；`[vision]` 只在当前主模型看不了图时使用，关闭它不影响主模型自己看图。
`video_input` 表示模型能直接看整段视频，按服务实际支持情况显式配置。安装向导只检查文字连接。未声明视频时，已支持图像的模型使用采帧。各协议的写法：

| 协议 | 视频部分 |
| --- | --- |
| Chat Completions（千问、Kimi、MiniMax、豆包、智谱等） | `video_url`，Base64 |
| Responses（MiniMax、豆包、OpenRouter 等） | `input_video`，Base64 |
| Gemini | `inlineData`，`video/mp4` |
| Messages（MiniMax；Claude 不收视频） | `type: video`，Base64 |
| OpenAI Responses（GPT-6.3 Astra） | 文件接口上传后用托管的 `video_read` 读取，回答后立即删除，最迟 1 小时过期 |

ChatGPT 订阅路线只收文字、图片和文件，不要给它声明 `video_input`。千问的视觉模型只看画面、不听声音。
缺少独立连接段的既有部署按下述离线升级命令迁移。并发、超时、保留期限等原行为设置
继续沿现行来源；客户端不另存配置或预设表。密钥同样只进 sidecar 或实际环境来源，不在可读文档
或接口中回传。Settings 已读取的旧凭据别名在迁移期与进程环境、sidecar 沿同一解析链处理。

一次性离线 `yuki admin model migrate-legacy`、旧聊天参数退役及下一版本的删除条件见
[模型配置升级](../upgrade-model-config-20261031.md)。普通 Main 请求直接使用所选 Profile 的
默认温度、输出额度与思考配置，调用者的显式单次参数仍保留；不再叠加旧 `llm.*` 运行覆盖。

[配置服务](../../src/yuki/admin/config_files.py)将同次保存的 Profile、任务路由与[独立连接](../../src/yuki/model_runtime/connections.py)作为一批应用。运行中的 Yuki 能直接加载独立识图、转写、向量、搜索连接及对应密钥。地址和密钥按同一份已获准配置解析。以回执中的 `apply_mode` 和 `matches_loaded` 核对本次变更，离线保存或需要重启的批次继续沿用原运行目录。已经派发的请求沿原连接完成。
新 Embedding 连接生效时切换到对应的[不可变 profile](memory-v2-embedding.md)，保留旧向量。
只换密钥复用原索引。原查询和已领取任务按原连接完成，新索引就绪前新查询继续走词法检索。

模型由 `ModelTask → ModelProfile → Provider` 显式绑定。Provider 是连接名称，协议由 Profile 显式选择；
主 Agent、插件、自动化、记忆、媒体与 Work 共用原执行层，不按消息内容自动选择模型。
每个用途还可显式配置一条有序备用链，仅在执行器判定原请求未受理、且无私有续接状态时使用，见[显式备用链](#显式备用链)。
部署向导可选择主模型供应商和协议；多个 Profile 可分别配置 endpoint、密钥环境变量和任务路由。
任务路由只有 `chat_agent`、`memory_self_reflection`、`memory_dream`、
`plugin_agent_session`。已删除的 `conversation_compaction`、`memory_extraction` 与 `utility_structured`
在旧 TOML 中的路由和备用链读取时跳过并警告，管理 API 下次保存即从文件移除。
另有一个可以不写的用途 `image_generation`：不写时直接用已有的、能画图的 key，写了就只用它和它的备用链，见[画图](drawing.md#用哪个连接)。
默认示例仍是 DeepSeek，不会自动覆盖部署中的 `.env`、模型路由或人格提示词。
部署文件统一为 `webui-config/model_profiles.toml`，API Key sidecar 与它同目录；旧部署
`config/model_profiles.toml` 的迁移步骤见[运维说明](../operations/model-profile-path-migration.md)。
指定的模型文件缺失会阻止启动；配置必须是完整 v3 TOML。环境变量仍可由
`base_url_env/model_env/api_key_env` 显式引用，不再提供无 TOML 路由回退。
热应用成功后，新任务使用新配置，已经开始的模型请求固定原连接。Work 的 journal 在协议清单
里保存本次主模型与备用 Profile 的名称顺序和原合同修订摘要，不保存连接参数或密钥。仅切换
主模型或重排备用时，等待后唤醒和重启恢复仍沿原顺序，连接和额度取当前配置。旧日志没有保存
顺序时使用当前路由。原 Profile 缺失或协议合同已改变时，日志 `work_model_route_changed` 标明
`missing` 或 `edited`，按[恢复合同](#私有状态与恢复)处理，保留原 Work ID、预算和执行证据，
不重跑已完成的工具效果。必须精确恢复的 Provider 暂停仍等待原合同恢复。

有权在当前会话恢复原任务的用户可通过 Yuki 显式选择
`manage_task(action=resume, id=…, model_route=current)`。只接受已失败、最后请求已配对且
没有待处理工具或私有暂停的根 Work。检查点的私有对象在写事务外读取，恢复时复核原任务修订和
同一份检查点。在原恢复事务中移除旧模型顺序，下一次激活按当时的主备链装配。合同改变时沿用
原有的跨合同恢复路径，只交接可移交的事实。省略这个参数仍沿用上面的顺序。
Gemini、Claude 原生协议的连接品牌名只作展示；修订按实际原生参数预设计算，改名不改变
原请求合同或续接归属。endpoint、model、密钥引用、headers、显式 wire 等真实配置变化仍
参与修订；Chat 的供应商参数预设影响实际请求，继续参与修订。

## 协议与能力

| Yuki 能力 | Chat Completions | Responses | Claude Messages | Gemini GenerateContent |
| --- | --- | --- | --- | --- |
| 固定工具声明、并行调用与逐项回执 | 支持 | 支持 | 支持 | 支持 |
| 图片输入、按需媒体工具 | 支持，需声明模型能力 | 同左 | 同左 | 同左 |
| 结构化任务 | function tool / JSON Schema | 同左 | 同左 | 同左 |
| 截断判定、同 Work 续跑与预算 | 支持 | 支持 | 支持 | 支持 |
| 独立思考通道与协议状态 | reasoning_content / reasoning_details / encrypted_content | reasoning items | 签名 thinking blocks | thoughtSignature parts |
| 外部搜索、插件、终端等本地工具 | 支持 | 支持 | 支持 | 支持 |
| 上游原生搜索 | 显式配置的搜索专用 Profile | 依 Provider 能力；DeepSeek 主调用关闭 | Claude `web_search_20250305`，需 Profile 声明且部署搜索模式为 native | Gemini 3 GenerateContent 的 Google Search，需 Profile 声明 |

这里的支持指适配器与 Yuki 执行合同通过离线协议回放，不代表任意同名模型都支持这些功能，
也不代表各家服务已完成真实 API 或 QQ 验收。Profile 的能力声明必须符合实际模型。

初次输入只列附件资料。用 `view_file` 选择当前、引用、历史附件或文件后，像素与获准工具图片共用原主模型图片输入。历史/工作区工具只准备像素，不再调用独立
Qwen；DeepSeek 使用这些工具也走自身已声明的 `image_input`，并非固定先读取视觉摘要。
使用各协议的用户图片编码：整批文字工具回执配对后追加 Host 媒体观察，保留原
call_id、工具顺序、签名和 opaque continuation。不自动尝试多模态 functionResponse 或
function_call_output.output[]，也不在上游拒绝图片后切换 Qwen。没有图片能力明确未读。
各方言的续写载荷都由 Host 重放（Responses `store: false`），已发出的观察图像随载荷重发；
超出帧/字节上限的最旧观察在发出的请求及其载荷中改为本方言的文字部分（`llm/request_media.py`），
见[结果预算](tool-results.md#工具图像与长循环)。

`user` 图片观察属于 Agent 已选取资料的协议承载，不产生新用户事件或额外授权。主请求
继续使用原 pinned Profile 和原预算；图片准备没有第二次视觉模型请求。配置图片能力仅
说明声明，不能证明实际端点可读取。适配器的 HTTP 载荷可离线回放。插件自有 handle 与显式选图沿各自的 owner、批准和委托检查。

独立视觉连接服务首次收藏表情的可选后台描述和 SDK 显式 `VISION_ANALYZE`，两者共用 VisionService 的排队、并发、限流与读取上限；选图读取本地文件索引，不调用视觉模型。Qwen 的一次分析只发一次 HTTP 请求，超时、连接失败、429 和 5xx 均不隐式重发。它不再
作为普通主 Agent 当前/引用图片缺少原生能力时的隐式回退。详见[聊天媒体](chat-media-workspace.md)。

运行设置和已加载的连接分别管理。独立的 `[vision]`、`[asr]` 有自己的开关、型号与协议。缺少相应配置段时，全局开关、型号和转写协议从下一次处理生效。全局 API 地址仍随启动加载，保持地址与凭据成对。识图使用同一批次的预处理参数、缓存标识和模型。识图缓存和并发请求合并区分服务地址、帧数、思考开关与预算。工具图像归档按内容和来源校验。派发才核对本轮帧数，降低限额不影响原归档的完整性。语音在入队时取用本次协议、时限和大小限制。调整并发保留在途请求和排队顺序。

每个外部搜索后端共用一份可调整的并发额度，包括连接切换前尚未完成的请求。Tavily 搜索深度、外部接口超时与重试次数在发起新操作时读取。已派发的请求沿用原重试预算。直接读页使用当前网页超时，模型搜索请求仍由模型自身的配置计时。

已有 `[asr]` 段时采用该连接，显式关闭也保留。缺段时按 `ASR_BASE_URL` 和 `ASR_API_KEY`
读取，二者都空才会沿用完整的 Qwen 视觉环境连接，与 `vision_enabled` 无关。
运行时不再根据聊天型号选语音连接。旧部署若靠聊天连接转写，请在升级启动前保留原配置，
离线执行 `yuki admin model migrate-legacy`。[迁移命令](../../src/yuki/model_runtime/legacy_migration.py)
只对未配置独立段且原先开启转写的旧部署，按原生效的 `llm.model` 覆盖或 `LLM_MODEL`
重现旧版最后一项借用规则，将实际地址和密钥引用写入独立段。迁移后更改聊天型号不影响语音。
已有语音段、已关闭的转写或明确配置的地址和密钥均不会触发这项借用。

原生搜索仍由供应商执行。内联方式将原生工具放入主模型请求；独立方式保留主 Agent 的
`web_search` / `read_webpage` 函数合同，仅在执行 `web_search` 时另发搜索专用请求，
不传主聊天历史或函数清单。两个入口复用原协议适配器，不按查询内容或供应商品牌改路由。
Gemini 的 Google Search 与函数工具混用曾在 Cloud Code 代理上返回 400，独立搜索可避免
这一组合；兼容协议或能力声明都不证明当前端点真实可用。

顶层 `search_backend="model"` 与 `search_connection="连接ID"` 明确选择本地搜索的独立模型；
`search_backend="tavily"` 和 `search_backend="deepseek"` 分别选择 Tavily 与 DeepSeek 独立搜索。缺省后端为 `model`，填入密钥不改变后端。`[search].mode` 明确设置时为运行模式来源，`disabled` 关闭
联网工具；选择后端或填入密钥不会自动开启。更换搜索密钥或后端可在线生效。联网已开启时，`native`、`both`、`tavily` 之间可在线切换。启用或关闭整套联网工具需要重启。
该字段缺失或为 `null` 的过渡文档继续使用原 `WEB_MODE`；原开关也未设置时，旧
`WEB_ENABLED=true` 使用 `native`、`false` 关闭。文档标准化、Provider 构造、工具目录及
每轮运行快照使用同一已选模式，TOML 后端、主连接搜索模式与独立搜索连接保留原选择。
每个主连接的 `search_mode` 可选 `external`、`bridge`、`native` 或在协议允许时选 `both`：

- `external` 使用本地搜索后端；主 Profile 的 `search_connection` 优先选择该独立模型，
  也可通过 Profile 的 `search_backend` 选 `tavily` 或 `deepseek`，两种覆盖互斥。均未指定时才继承顶层后端及连接。
- `bridge` 强制使用指定的独立原生搜索连接，主协议可为 Chat、Gemini、Anthropic 或 Responses。
  主 Profile 的 `search_connection` 优先于顶层选择；两处都未指定时，仅自身支持原生搜索的
  Profile 可沿用自身，普通 Chat 主连接必须明确选择搜索连接。
- `native` 将搜索内联到当前模型请求，`both` 在协议允许时保留内联搜索和本地搜索函数。
  `both` 的本地搜索也按 `external` 解析。`native` 不使用本地连接。
  内联须声明 `native_web_search` 能力。Claude 原生工具与本地 `web_search` 同名，不能同时声明。

插件 SDK 直调不继承调用它的 Agent。主聊或插件会话至少一方继承全局本地搜索时，SDK 才使用该默认搜索。两者均未继承时仅支持直读。旧 Work 按恢复的模型链确定 Profile。

独立搜索连接支持 Gemini GenerateContent、Anthropic Messages 与 Responses，不要求主模型
切换协议。选择该连接即是明确的搜索配置，不要求为了独立搜索向主请求增加原生工具。
Responses 既能内联搜索，也能作为独立搜索连接；Chat 主 Agent 继续使用完整函数合同，
不把 Chat 搜索专用模型或 `web_search_options` 当作通用函数与搜索混用接口。
安装向导、Admin API / CLI 与配置加载使用共享后端逻辑补齐缺省搜索项。官方 DeepSeek
Chat / Responses 保留主协议，生成共用原密钥引用的独立 Messages 搜索 Profile；无需 Claude
账户。其余连接也都默认 `bridge`：Gemini、Anthropic Messages 与 Responses 沿自身连接搜索，Chat Completions 生成同一主机、
同一密钥的 Responses 搜索 Profile，见[供应商对照](../deepseek-search-bridge.md#选择连接)。
显式搜索项不被这些默认覆盖。DeepSeek 的 Responses 内联原生搜索仍未验证，不自动开放。
默认独立搜索连接绑定到对应主 Profile，聊天和插件路由使用不同模型时各用自己的搜索模型与凭据。
旧 `deepseek_anthropic` 部署由升级 reader 保留原地址、模型与密钥来源。
自定义网关保留实际 endpoint 和凭据，不按供应商名称将 key 发往另一服务；不确定的搜索
路径由用户显式配置。供应商没有搜索接口时，搜索不可用，不要求 Tavily key
才能启动 Bot；明确配置的无效搜索连接仍返回真实配置错误。

真实搜索来源只来自上游结构化证据：Gemini 的
`groundingMetadata.groundingChunks[].web`，Anthropic 中与 `server_tool_use` 关联的
`web_search_tool_result`，以及 Responses 的 `web_search_call.action.sources` 和引用 annotations。
正文 URL 或“已搜索”的陈述不生成来源。没有真实来源或搜索请求失败时直接返回错误，
各后端均不在失败后隐式切换。
`provider_summary` 作为上游模型总结，不冒充网页原文或逐来源摘录。

搜索和网页读取分开。搜索只返回供应商已有的真实来源、内容和总结，不自动追加 HTTP 抓页或
Tavily Extract 或 DeepSeek Fetch，也不要求供应商返回 raw_content。`read_webpage` 明确读取选定的公开 URL，
可读取历史链接，无须先在本轮重新搜索。调用方 Profile 的 `read_backend` 可指定 `direct`、
`tavily` 或 `deepseek`，与搜索后端独立。未指定时，模型搜索或无搜索后端默认直读，
外部搜索默认沿用同一服务的提取接口。直读沿用公网地址、DNS 和重定向检查。
原生独占模式不声明两个本地函数。SDK 直调沿自己的默认搜索选择读页，不继承调用者的覆盖。
旧端保存同名 Profile 时省略该字段会保留原值，新端明确传 null 恢复跟随。该选择不影响
主请求指纹或独立模型搜索缓存键。同一 Runner 内的同键 Bridge 查询先等在途调用退出，
再查原缓存。只复用实际写入的完整结果，各自核验授权、记录工具回执，辅助模型只按真实请求计量。
返回正文保持原来源，
不因提取失败改变搜索供应商或推翻原搜索结果。插件 `WEB_SEARCH` 与 `WEB_READ` 继续分别授权。
本机网页下载使用标准代理发现，按每跳原网站匹配 `NO_PROXY`，保持校验后的固定公网 IP、
原 Host 与目标 TLS 名称；HTTPS 代理的 TLS 独立校验代理域名。网页沿已有 Web 超时，模型
仍沿 Profile 超时，公共页面缓存不因代理切换而失效。启动配置见[代理说明](../operations/http-proxy.zh-CN.md)。
提取失败明确报错，
不将搜索总结充当网页正文。来源、上游已返回内容和总结保留原件，再由既有结果预算器
整理展示或保存 artifact，不为保有来源额外抓页。
来源的 `snippet` 是上游摘录，`relevant_content` 只放取得的正文，二者皆无即引用链接；
日期约束只标 `date_filter_unverified`，不算 `partial_failure`。字段与错误类别见
[搜索和读页](../deepseek-search-bridge.md)。本机 DNS 被 fake-ip 代理改写成
`198.18.0.0/15` 时，网页读取可经部署配置的 `WEB_DOH_URL` 取真实地址，再按同一公网校验固定连接。

模型搜索请求沿搜索 Profile 的超时、输出预算与显式限额，沿原 Work 计入辅助请求预算；
超时或未知付费结果不盲目重试。Tavily、DeepSeek 独立接口和直读的 `WEB_TIMEOUT_SECONDS` 默认 180 秒，
显式旧值继续生效。模型配置热保存同时切换独立搜索连接，已开始的 Runner 保持原固定连接
至该轮结束。配置示例、协议边界和升级方法见[搜索和读页](../deepseek-search-bridge.md)。

## Chat 供应商预设

`provider` 用于选择参数方言，不通过模型名称猜测，不在上游 400 后自动删参数重试。

管理模型快照中的 `provider_presets` 与 `yuki setup provider-presets --json` 共用
`model_runtime/provider_presets.py` 的只读预设；初次部署向导也从这里读取供应商与默认地址。
每项包含显示名称、协议、默认地址、密钥环境变量建议、官方文档与模型清单支持情况。
同一供应商可以提供多个协议或地址，`provider` 不是预设的唯一标识。
这些字段不写入模型 TOML，已有连接继续保留实际地址和显式协议。
自定义与 Azure 资源地址留空，由用户填写；本机 Ollama、LM Studio 使用各自默认端口。

`embedding_provider` 与 `embedding_defaults` 给出已经接入的向量协议、地址和模型，
`speech_defaults` 给出同一把密钥可用的转写协议和模型，`supports_embedding` 由是否有该配置派生。
`image_model` 是同一把密钥默认使用的画图模型：空字符串表示能画、但要自己填模型名（Azure 部署名），`null` 表示没有接入画图。
OpenAI 与 Azure 的首选预设是 Responses：GPT-6 在 Chat Completions 上不接受同时使用工具和推理。Qwen 聊天兼容地址为
`https://dashscope.aliyuncs.com/compatible-mode/v1`，原生向量地址为
`https://dashscope.aliyuncs.com/api/v1`，两者不互换。预设不证明任意模型支持向量或其他能力。
快照的 `task_requirements` 直接沿用任务路由的能力要求，另列向量、独立图片理解、语音和搜索用途；
模型 ID 仍由用户或上游清单提供，能力由实际配置声明。

供应商名称和接口协议分别配置。AGM、OpenRouter 等中转连接及自定义名称使用显式
`protocol` 的原适配器；没有 AGM 专用执行器或按品牌自动换协议的分支。修改连接名称时
保留原 endpoint、model、密钥引用、协议和参数，预设只用于明确创建新连接。

| provider | 思考参数与差异 |
| --- | --- |
| openai、azure_openai | reasoning_effort、max_completion_tokens；不回传非标准 reasoning_content |
| deepseek | thinking.type=enabled + reasoning_effort；不发送 tool_choice |
| qwen | enable_thinking + thinking_budget |
| moonshot、zhipu | thinking.type=enabled；不同型号的 effort 支持须显式配置 |
| doubao | thinking.type=enabled + reasoning_effort；保留 encrypted_content |
| minimax | 声明思考专用模型；reasoning_split=true，完整保留 reasoning_details |
| openrouter | reasoning.effort、reasoning.exclude=false，保留 reasoning_details |
| groq | reasoning_effort、max_completion_tokens、include_reasoning=true；默认针对 GPT-OSS 方言 |
| mistral | 显式 reasoning_effort，保留 thinking 内容块；须选支持该字段的模型 |
| siliconflow、together、xai、openai_compatible | 通用 reasoning_effort 方言，必须选支持该字段的模型或显式覆盖 |

Azure 仅接入 `/openai/v1/` API，model 填部署名；旧的 deployment URL 和 api-version 路径不在此预设内。
本适配器使用 Bearer key，Azure v1 支持该鉴权方式。
Chat 默认省略 temperature，避免思考模型不支持或仅支持固定温度；需要时显式启用。
`model inspect` 展示运行配置，`model options` 和配置验证共用协议支持的字段与思考方式。工具截图细节在 Chat Completions 和 Responses 用 `tool_image_detail`，Gemini 用 `tool_image_media_resolution`。
上游支持多种接口不意味着可以跨协议续跑同一私有状态。

### 按模型覆盖参数

在原 Profile 内添加 `wire_options`，只覆盖声明的字段，其余仍用供应商预设。例如：

```toml
[profiles.main.wire_options]
reasoning = "effort"             # 例如使用 reasoning_effort 的 Kimi 型号
token_field = "max_completion_tokens"
send_temperature = false
```

可用 reasoning 方言：`effort`、`thinking`、`enable_thinking`、`openrouter`、`builtin`；
Claude 使用 `effort`（adaptive）或 `budget`，Gemini 使用 `gemini`（thinkingLevel）或 `budget`。
Responses 不使用此配置表；Claude 接受 reasoning/budget，Gemini 另接受 send_temperature。
Gemini 原生 Schema 直接使用 responseJsonSchema，不再投影另一套 responseSchema。
思考开关和强度沿显式请求或 Profile；省略时使用 Profile 默认，不强制开启、不设置 low 下限。
显式 false 省略启用参数，不再被后台改成 true；供应商未收到参数后的默认行为由该 Provider 决定，不保证所有协议在物理上关闭思考。
Profile 的默认 effort 为 medium；全局 LLM_REASONING_EFFORT 只作显式覆盖，未配置时保留 Profile 的选择。显式空值不补档位，显式预算不依赖 effort。
供应商名称选择现有参数预设，明确的 protocol 选择适配器；自定义名称沿同一协议并保留其续跑归属。
`thinking` 可用 `send_reasoning_effort=true` 表明该型号同时支持 effort。
`builtin` 只适用于已经验证、始终思考且不接受思考控制参数的模型，不能用来接入无思考模型。
没有 effort 控制的 `thinking` / `builtin` 方言不发送档位。聊天管理显示适配器使用的思考控制方式，`model edit <配置名> thinking_budget_tokens <数量>` 只改当前预算接口的值，保留其余协议选项。
显式 effort 原样发送，不按供应商整族抬档；实际型号不支持时如实返回上游错误。
Groq 的其他型号可显式设置 `reasoning_format="parsed"`；此时不发送 include_reasoning，
两种字段不混用，不按模型名猜测方言。

预算接口直接使用 `thinking_budget_tokens` 的显式值，不从 effort 推算倍数。
Claude 手动思考预算必须小于输出预算；实际协议参数、认证和续跑归属继续核验。

旧型号 Claude 可配置 `reasoning="budget"`；Gemini 2.5 可配置同一方言。
Gemini 3 各型号支持的 thinkingLevel 可能不同，不支持的档位由服务明确拒绝。
Claude 思考开启时不支持强制调用特定工具，适配为 auto；结构化任务仍由现有 Runner
严格检查恰好一个 emit_result 及 schema，不增加隐藏模型调用。

Responses 在构造请求和解析回复时，各按原条目类型和标识建立一次局部索引。
每次新工具结果与对应原件比对，同号同结果沿用，同号冲突按原调用拒绝。
没有标识的消息保留每次出现的位置。原件、控制消息、图片与工具回执保持原顺序，
索引不跨请求共享。API 和 ChatGPT 订阅在此处遵循同一规则。

Gemini 组装一次请求时转换一次基础历史，并在该 payload 内按原 call ID 索引工具调用，
将工具回执接回原生名称、ID 和签名。索引不跨请求保存，不重新解释已付 continuation，
不改变 opaque parts、回执顺序或模型实际收到的历史字节。

`headers` 支持 OpenRouter 的站点标识、Anthropic beta 等非鉴权 Header，不能覆盖认证字段，
不能放换行或把密钥写入 TOML。`api_key_env` 是密钥引用，值来自进程环境变量或模型文件同目录的私有 `model_profiles.secrets.json`。
显式 `api_key_env = ""` 表示该连接无需鉴权；Pool 允许调用，HTTP 不添加空 Bearer／原生 API Key Header。有声明的密钥环境变量仍必须提供真实值，缺失时在请求前报错。不按本机地址、Provider 名称或模型内容推断鉴权方式，也不填写伪造 Key。
管理查询不会回传密钥，也不回传 `base_url_env/model_env/reasoning_effort_env` 解析出的值，只显示变量名；
管理端草稿探测只用请求里原样给出的密钥；客户端不跨供应商或密钥来源共享。
新增供应商示例见 [多供应商配置](../../config/model_profiles.providers.example.toml)。
Gemini 3.8 Flash 的官方模型 ID 是 `gemini-3.8-flash`。Google Gemini 连接示例使用
`https://generativelanguage.googleapis.com/v1beta` 与原生 GenerateContent，采用该 ID、
`medium` 思考强度及文字、图片、工具、结构化输出能力。Gemini 3.8 的 Yuki 连接使用
所选思考参数；不按型号名称前缀提前禁止显式预算。代理转发仍需另行核对，不能把
代理改写误认为 Yuki 请求。适配器保留工具回合的 thought signature，
按上游 `cachedContentTokenCount` 统计缓存。Google 搜索桥须在此连接明确选择；旧连接保留
原搜索选择，未配置可用搜索后端时明确不可用。此连接不实现 Interactions API 或 Live/TTS；这些能力不能因为模型
本身支持就标成已接入。
TOML 中的显式 protocol 选择协议。额外命名的 endpoint/model/key 环境变量需要
存在于进程环境；Docker Compose 的 env_file 会加载 `.env`。本地 CLI 的标准
LLM/LLM_FLASH 设置可作为 TOML 引用值，其他变量须先导出，不扫描额外密钥文件。

OpenAI／兼容 Responses 的函数工具显式发送 `strict: false`，保留固定工具合同的
可选参数与原 `required`。省略此字段会让上游尝试严格化 schema，把可选的 `device`
等字段变成必填；模型因此填入的空字符串会改变真实目标选择。工具执行仍沿现有
schema 校验与授权，不将空设备号改路由到沙箱；原生工具不添加函数专属字段。
DeepSeek Responses 与其他协议保留各自的声明方式。

### 按配置填写密钥

**普通私聊。** 用户粘贴的明文按普通消息进入聊天模型、上下文和事件历史。Main 按本人请求决定是否调用管理工具，先查看 `model inventory` 中保存值、当前路由、主备和共用关系。接入新值时由 `model apply` 沿原委托及本工作已接收的本人补充取原件。只传事件引用、行和分隔，不在调用、回执或回复中重复值。已存密钥不提供明文读接口。

私聊目录从 ModelTask、实际路由要求和独立连接定义投影可选用途、首备、共享引用与运行选择。自动绘图复用绘图执行器的当前选择，搜索与读页按调用方分别解析。保存回执以原操作记录变更前、保存后及当时加载的路由，列出本次指定密钥的目标。未显式配置的可选路由用空链表示。回放时不按今天的目录改写旧回执。

**保存范围。** 新增指定预设或明确地址、协议和型号，移除协议已附带的请求路径，保留自定义根路径。自定义地址不复制其他连接的头和密钥。主用与备用分别提交。只新增不改变画图自动选择，旧档案仍按原顺序参与，显式画图路由优先。新增档案默认不声称工具或结构化能力。记忆按所选主档案的请求校验，function_tool 要求 tools，json_schema 要求 structured_output，text_json 两者都不要求。

已存的记忆主档案缺少所选模式要求的能力时，保持原选择。模型目录用 `missing_capabilities` 按用途列出缺项。该记忆请求在派发前报错，聊天仍可启动，管理员可以修改无关配置或逐项修复。新配置和改用其他档案仍须满足实际请求要求。[旧向导升级说明](../install.md#升级)列出历史配置差异。

保存和实际请求分开。新聊天主备继续用完整工具声明试连。原调用沿请求回执恢复，未知先查原操作。自动搜索连接只在构造运行目录时派生，编辑不回写，不猜测删除已存同名配置。同批变更以该批模型目录的加载结果为准，语义接话单独报告加载结果。

管理目录 `search` 沿运行目录的公开配置名和型号提供入口。超级管理员本人发消息可用 `model test <配置名…>` 显式试连多个聊天配置，重复名按首次出现的位置试一次。外层命令仍与配置变更有序。独立目标共用工具声明，按当前 `tooling.max_parallel_calls` 并行，各自复核原配置版本与实际派发权限，不走业务备用。批量命令只登记一份原回执，诊断按目标给出，展示按原顺序。没有已确认的回执不重试。切换、编辑和单项试连仍按各自原合同处理。

`model show` 的 `latest_success` 沿看门狗的已配置备用链和同一链首最近成功记录取数。具体执行看原轨迹。试连结果不修改业务命中。上游明确给出的 `Retry-After` 取非负十进制整秒或 HTTP 日期与收到拒绝时的差值，供本次请求诊断和原限流重排使用。它不证明额度重置，不共享为新业务链的冷却状态。

**手动填写。** 以下命令保留原来的配置方式。

| 私聊命令 | 目标 |
| --- | --- |
| `/ai secret provider <新配置名> <供应商> <模型ID> <密钥>` | 按供应商预设建新的 API Profile，与密钥一同保存。保留已有路由。 |
| `/ai secret model <配置名> <密钥>` | 已建的 API Profile，包括画图、记忆整理和自省使用的配置。订阅沿用账户登录。 |
| `/ai secret connection <embedding\|vision\|asr\|search\|search.deepseek> <密钥>` | search 只更新 Tavily 密钥，search.deepseek 只更新 DeepSeek 独立密钥。保留联网模式和搜索后端。 |
| `/ai secret semantic <连接名> <密钥>` | 已建的语义接话连接，保留当前选择。 |
| `/ai secret embedding <基础地址> <模型名> <维度> <密钥>` | 一次新建 OpenAI 兼容的记忆向量连接和凭据。已有 `[embedding]` 时保留原连接，换密钥用 `/ai secret connection embedding`。 |

手动换密钥只更新点名的配置，其他配置仍使用原来共享的密钥引用。多条路由指向同一 Profile 时共同使用更新后的凭据。管理员命令行按别名轮换密钥时，所有使用该别名的配置一起受影响。手动保存成功不代表已通过上游验证。

## ChatGPT 订阅连接

一个 Responses Profile 可以用 ChatGPT 订阅代替 API Key，走 OpenAI 的 Sign in with ChatGPT。
Yuki 自己登记、自己登录，不读取 Codex 或其他工具的凭据：

```toml
[oauth_accounts.main]
weekly_credit_limit = 1500     # 可选；不写就不限制
week_starts_on = "mon"         # 可选：mon…sun，默认 mon
week_starts_at = "00:00"       # 可选，默认 00:00
timezone = "Asia/Shanghai"     # 可选，默认 Asia/Shanghai

[profiles.chatgpt_astra]
provider = "openai"
protocol = "responses"
base_url = "https://api.openai.com/v1"
oauth_account = "main"
model = "gpt-6.3-astra"
credit_rates = { input = 200, cached_input = 10, output = 1000 }  # 每百万 token 的 credits
# 其余字段与普通 Profile 相同

[routes]
chat_agent = "chatgpt_astra"

[fallbacks]
chat_agent = ["backup"]
```

- `oauth_account` 只允许 `openai`、`responses` 与上面这个地址，且不能同时写 `api_key_env`：
  令牌只会发给 OpenAI。能选哪些模型以账户返回的目录为准：`POST /models/discover` 传
  `{"oauth_account": "main"}`，建 Profile 之前就能查。
- 模型快照的 `plan_profiles` 是现成的订阅 Profile（含 OpenAI 公布的 credits 费率），只差 `oauth_account`；
  Desktop 用它建 Profile。费率变了改 `model_runtime/provider_presets.py`，已保存的 Profile 按自己的 `credit_rates` 计算。
- 登录有两个入口。Yuki Desktop 的「设置 → 模型 → 连接 → ChatGPT 订阅」自己接住浏览器的回调，不用粘贴，
  并一起设好模型、备用和上限。命令行用 `yuki admin model oauth login`：打印授权地址，再粘贴浏览器最后停下的 `127.0.0.1` 网址。
  那个页面打不开是正常的，Bot 不监听这个端口，所以它在容器或另一台机器上也能登录。
  核验 state、PKCE、ID token 签名与声明，并确认授予了 `chatgpt.tokens.use.direct` 后才保存。
- 令牌存在模型文件同目录的 `model_oauth_accounts.json`（仅本人可读，原子替换），不进 TOML、数据库、
  bundle revision 或 Profile revision：续期不会拆开正在运行的请求链。并发请求和其他 Yuki 进程共用
  一次续期；请求被取消时，已换到的新令牌仍会保存。续期进入终态才标记为需要重新登录，网络故障不清除凭据。
- 应用启动后，模型尝试进入派发前的取授权步骤时，账户服务按签发的到期时间和原续期提前量为当前授权
  安排一次后台续期。到时在原互斥区重新核对授权。登录、查目录、传文件、独立命令和后台续期本身
  不安排下一次。没有后续模型使用就不会连续续期。关停撤销待触发的安排，已发起的轮换仍须收妥。
  后台不发模型请求，不增加模型重试。下次派发仍读取当前账户，必要时沿用按需续期。
- [适配器](../../src/yuki/llm/chatgpt_plan.py)只在订阅路线上改请求：`stream=true`，不发 `max_output_tokens`，
  函数工具放进名为 `yuki` 的 namespace，`system` 项改为 `developer`，不用 `instructions`；
  同一轮的消息顺序见[下文](#订阅路线的缓存顺序)。事件流整体收完，只遍历一次并检查终帧之后的错误。
  托管搜索终帧的输出数组为空时按原次序使用完整的 `output_item.done` 项。
  没有终止事件就是结果未知，不重发、不切换。401 且本次拒绝没有报告正用量时，可在原账户内尝试续期一次。重发仍预留原 Work 的请求预算。总量、缓存、推理或其他用量分项有正数时不续期重发，也不切换备用。
- 联网搜索默认 `bridge`，由订阅自己的连接另发一次搜索请求，结果作为 `web_search` 的回执留在本轮历史。
  不用 `native`：OpenAI 只让执行搜索的那次请求看到结果，回放时即使带上 `results` 模型也读不到。
  Yuki 用 `send` 发言后还有下一次请求，模型在那里只看到自己的话、看不到出处，会当成编造而道歉、
  重查、再改口。显式写 `native` 仍按配置执行。
- 模型写进正文和工具参数的私有引用标记会去掉，
  来源仍由 `citations` 提供。所有 OpenAI Responses 连接都这样处理。
- 额度用完（`subscription_sharing_usage_limit_exceeded` 等）归为 `LLMQuotaExhaustedError`。它也可能在流里到达：
  还没有任何输出和用量时按未受理处理，可以切换；已有输出或用量就不切换，避免买两次。
  流里的错误先认 `code`，再看 `type`：额度用完时 OpenAI 给的 `type` 也是 `invalid_request_error`。
  `subscription_sharing_usage_unavailable` 在流里与 HTTP 503 同样处理。

### 订阅路线的缓存顺序

OpenAI 不像 DeepSeek 那样复用任意公共前缀。[官方说明](https://developers.openai.com/api/docs/guides/prompt-caching)
与 2026-12-23 在订阅路线上的实测一致：

- 只在 `session-id` 请求头相同的请求之间查找；`prompt_cache_key` 和显式断点在这条路线上不起作用。
  所以整个账户用同一个固定值，各会话和各 Work 共用系统提示。
- 每个请求只存一个前缀，止于最后一条 user 消息或一组工具结果的末尾；后面的请求只在自己最近 21 个这样的位置里找。
  assistant 消息和开头之后的 developer 消息不算位置。
- `instructions` 排在输入之后，永远不命中。

Yuki 的请求不是只追加的：每轮的状态会变，Work 醒来时材料也会变。照通用顺序发送，状态排在当前这句话之前，
存下的前缀下一轮不会再出现，整段聊天每轮重付。因此适配器只调整本轮的部分，历史原文不动：

```text
规则（developer） → 聊天历史 → Work 材料（user） → 当前这句话（user） → 它的附件材料（user） → 本轮状态（developer）
```

- 当前这句话就是下一轮历史里的那一行，前缀正好停在这里。Work 材料放在全部历史之后，聊天轮存下的前缀各个 Work 都能读。
  Work 自己的首个请求带着私有材料，存不下公共前缀；有附件材料的那一轮也存不下，下一轮用更早的位置。
- 进 developer 的只有程序写的场景和状态。引用、附件、工具回执和 Work 材料留在 user，不因排在后面而得到规则的权限。
- 超过 8 条的连续发言合成一条（最后一条除外），免得群里一热闹就把 21 个位置用完；没有回复的那一轮留下的那句话也因此还找得到。
- 分段依据是 `ChatMessage.chat_span`：本轮组装的消息里，哪一段是以后会重复的那句话。它是和 `cache_breakpoint`
  同类的提示，不参与比较，存在日志的消息旁边；旧版本读到会忽略。其他连接不读它，请求字节不变。

### 官方用量和本机 Codex

Yuki 的独立登录只沿 [Sign in with ChatGPT 公开接口](https://developers.openai.com/siwc/token-sharing-open-source/models-and-inference)使用，不能把此令牌转给 ChatGPT backend-api 或其他程序。该接口未公开此连接的剩余限额窗口。`model plan` 回显本地统计与[官方用量页](https://chatgpt.com/settings/usage)。[上游用量拒绝](https://developers.openai.com/siwc/token-sharing-open-source/errors-and-recovery)也可能只针对某个应用，不能由此推算整份订阅的余量或重置时间。

本人私聊的 [`agent limits`](../operations/local-agent-connector.zh-CN.md#查询本机-codex-额度) 查询所选本机 Codex 独立登录的窗口。它不参与本地周上限、备用链选择或 Yuki 的用量估算。

### 每周用量上限

OpenAI 不提供剩余额度和重置时间，所以上限按 Yuki 自己的 `model_invocations` 计算：同一账户下所有
Profile 的输入、缓存输入和输出分别乘以 `credit_rates`，从本周起点累加。它不是 OpenAI 的账单，
也不包含同一账户在 Codex 等别处的用量；OpenAI 侧的应用上限在 ChatGPT 的 Settings → Usage 里设置。

- 周是固定的本地周，不是滚动七天：滚动窗口会让用量一点点回到上限以下，同一会话会来回换模型。
- 达到上限后只拦新链：链首记为 `skipped_usage_limit`，直接试备用；已经在订阅上跑的链继续跑完，
  因此实际用量会略微超过上限。没有备用时直接报错，不发请求，诊断带 `resets_at`。
- 每条新链只查一次。新请求把当时的本地订阅别名和估算 credits 随用量一起保存，按 `(plan_account, created_at)` 查询。API 请求的账户为空串。改上限或费率对后续请求立即生效，不改变 Profile revision。更换型号、同名配置换账户或删除配置不重新计价。
- 0185 之前的行缺少账户和当时的费率，保留 NULL，不补造归属。仍按当前同名 Profile 和费率用 `(profile_id, created_at)` 估算，改删配置可能影响这部分过渡期用量。
- 上游没报告用量的调用单独计数。未设周上限的账户可使用未知费率的型号，已报告用量但缺少费率的记录保留 token 数，无法折算 credits，不算作未报告用量。被取消的调用没有记录。
- Desktop 的「ChatGPT 订阅」与 `yuki admin model oauth status` 显示登录状态、本周用量、上限与重置时间。

## 私有状态与恢复

公共和私有 compact 都使用当前 Main Profile 的超时、输出与思考设置，沿原 system、
工具、会话元数据和协议派发。没有独立 conversation_compaction 路由或摘要输出预算。自动 compact 由统一的 `context.compact_trigger_tokens`
提前触发，默认 `96000`（`CONTEXT_COMPACT_TRIGGER_TOKENS`），同一请求链上按上一笔 Main 的真实输入加新增估值判断；触发值不充当容量上限或摘要目标。
手动命令仅处理公共历史。硬容量由 Profile 的 `max_input_tokens`、`context_window_tokens`
和本次输出额度计算，未声明项保持未知，不从模型名称猜容量，也不补隐含默认窗口。
执行器沿已知容量核验，不静默减量或换模型；仍可容纳的请求不因软触发未产生有效检查点而失败。

- 每次响应的工具 ID、签名思考和原生块按原顺序保存在私有 ProviderContinuation；
  工具回执和用户改向按到达顺序追加，不重建已有调用，不重发已确认效果。
- Gemini 无原生 call ID 时，仅在接纳响应时生成确定性内部调用 ID；原始 thoughtSignature
  原样保存，内部映射不发给上游。它不是平台 message_id。
- WorkJournal 保存完整检查点；进程重启保持执行身份、请求链、预算、调用 ID 和实际 HTTP 请求。
  协议或实际 Profile 修订变化必须显式开新链，不能把旧签名状态拼入新模型。
  原生协议的品牌改名不改写已存 provider、签名或 opaque 原件，也不阻断同一合同的续接。
- 各协议复用同一 Conversation 的公共原事件投影；说话人、入口、Profile 和工具不另建历史视图。
  本轮资料只在当前激活准备，作为 `current_inputs` 尾部接在纯形态触发之后的同一条 user 消息里
  （Gemini 适配器本就合并相邻 user Content），不冻结首份、差量或自动 snapshot，也不进入公共
  历史与摘要；公共历史里回复只写 `回复:#T`，需要原文时 `read_chat(around=#T)`。工具、签名、opaque 和
  continuation 属于原执行，不扩展为公共历史；已有私有检查点沿原合同保留。
  下一普通轮复用公共原消息，context_note 沿原 Work 私有资料入口读取。
  实际私有协议合同或来源变化按原原因建立新链，不改写旧聊天事件，
  不跨 Work 搬运原生块。
- Chat `length`、Claude `max_tokens`、Gemini `MAX_TOKENS` 均转为 INCOMPLETE；
  Runner 的既有截断处理不会执行其中的工具。不自动增加预算。
- 协议正常结束但正文为空时，适配器保留实际响应、usage 和私有 continuation，交给调用者处理，
  不因没有可见文字判为错误。Main 的合法无工具 final（包括空正文）沿共同结束路径，
  不要求先发送，也不因一次 send 成功就截断后续工作；内部结束不证明消息已经交付。
  Compact 仍要求有效摘要，空结果不替换原上下文。畸形工具调用和非 pause 的不完整响应
  （含截断的本地工具调用）按真实错误收尾，不追加强制纠正轮、Work 重排或重置预算。
  截断调用仍保存未执行回执。Claude pause 使用原 checkpoint 在主循环继续，适配器不购买额外请求；
  直接结构化任务收到 INCOMPLETE 时返回真实失败，不能假装有主循环恢复。
- 文本中的 DSML 不再转为工具调用或生成协议记录；工具执行只接受实际协议 tool_calls/function_call。
- reasoning、签名、完整工具回执不进入对外消息或普通运行日志；只有显式 send 交付。
- [执行诊断](execution-trace.md) 单独保存实际返回的可读思考和工具结果；正文权限查询，按期清理。
  不透明签名/加密状态只留摘要，原恢复 journal 继续按协议私有合同保存。
- 请求原生服务端工具时，传输结果不明不自动重试；普通有界传输重试仍计入 Work 请求预算。
- 共享执行器将真实 HTTP 派发及未知用量计数传到异常诊断。Runner 对已实际派发的原生
  超时/不可用结果停止自动重排；尚未派发的拒绝、认证失败和本地工具请求保持各自分类，
  不从工具声明或错误文字猜测效果已经发生。
- 原生事件没有正文/本地调用，或声明原生工具却未取得可确认结果，不作为无效果的空响应
  自动重发。保留实际用量和可取得的私有检查点；仅现有合法 `pause_turn` 按原协议续接，
  其他情况明确收束。Provider 声明 completed 不独立证明搜索来源或目标完成；检查点保存
  失败也不因此获得重新派发上游请求的资格。
  没有原生事件的合法空 final 沿 Main 的共同结束路径，保留付费检查点和原生状态；
  原生工具声明本身不代表已执行搜索。发送回执、截断与阻断仍保留各自事实，不能由
  空正文推断交付或原生搜索成功。
- Responses 同一响应的本地 `call_id` 重复时不派发歧义工具，保留原响应、原生状态和计量，
  非重试错误停止原链。该规则不把原生工具伪装为本地调用，也不改写原签名或 opaque。
- 错误回执依据 Host 结构化事实投影：Claude 使用 `tool_result.is_error`，Gemini 使用
  `functionResponse.response.error`，其余协议保留原结果字符串。已知进程失败可表达为错误，
  原 `ok`、进程状态、部分修改与未知事实完整保留；不按外部正文关键词猜错误，不据错误位
  授权重发。Gemini 继续使用 GenerateContent，不套用 Responses 专属字段。

## 上游拒绝分类

四种协议共用 `check_provider_response` 把 HTTP 拒绝分类，协议适配器按原生结构补充判定。
只读状态码与结构化字段，不解析错误正文文字。下列 Work 结果指未切换到可用备用 Profile 时的处理。

- 5xx（504 除外）归入传输重试类。是否重发、切换备用或重新调度，分别按下文三层条件判断。
- 504：网关超时时上游可能已受理并计费，结果未知，只发一次，见下文。
- 401/403：`LLMAuthenticationError`，Work 不重试。
- 429：限流 `LLMRateLimitError`，仅未报告正用量且各跳确认未受理时 Work 按 2/10/30 秒重排，上游给出 `Retry-After`
  时不早于它；无正文、非 JSON 正文和 Gemini 的 `RESOURCE_EXHAUSTED`（按分钟/日的配额，
  会重置）都按限流。OpenAI 的 `error.type` 或 `error.code` 为 `insufficient_quota`
  （额度或余额耗尽；2026-11-26 实际回复为 `type=insufficient_quota`、
  `code=credit_balance_exhausted`）是 `LLMQuotaExhaustedError`：充值前等待不会成功，
  Work 直接以该分类码失败、不重排（根 Work 由看门狗按失败 Work 报告），预算与回执沿原事实。
  ChatGPT 订阅的两个 `…_usage_limit_exceeded` 同样归入此类。例外见[备用链](#显式备用链)的续接请求一条。
- Gemini GenerateContent 实际返回 HTTP 402、`error.code=402` 和
  `error.status=RESOURCE_EXHAUSTED` 且没有候选输出时，归入预付额度耗尽
  `LLMQuotaExhaustedError`。这条判据只用于该原生协议。缺少上述证据的 402 不足以认定未受理。
- 其余 402 与其他 4xx 不重试。Anthropic 余额过低以 400 `invalid_request_error` 返回，按请求错误处理。

除上述订阅续期外，同一 Profile 不重试 4xx。跨 Profile 时，401、403、429、上述 Gemini 预付额度拒绝和明确的模型不存在错误码按[备用链条件](#显式备用链)继续。其他 4xx 不切换。

## 传输超时与断连

排查重复请求时分开查同一 Profile 的 HTTP 尝试、同一逻辑请求的备用跳，以及 Work 失败后的再次调度。三者的判据与预算不同。

Profile 的 `timeout_seconds` 限制单次物理请求等待回复、写请求体和等连接池名额；可选的
`connect_timeout_seconds` 只限制建立连接：TCP 连接、TLS 握手，以及经 HTTP 代理时 CONNECT
成功后隧道内的 TLS 握手。未设置时取 10 秒（`DEFAULT_CONNECT_TIMEOUT_SECONDS`），任何取值
都不超过 `timeout_seconds`。四种协议共用同一传输层，超时随每个请求携带。
[模型池](../../src/yuki/model_runtime/pool.py)按供应商、服务地址与 `api_key_env` 共享连接，订阅授权仍逐请求取得。
每池至多 20 条连接，其中至多 10 条空闲。客户端不按空闲时长主动淘汰，仍由传输层检查
对端关闭，池退出时统一关闭。不发保活请求。独立搜索 Bridge 仍有自己的客户端生命周期。
连接阶段失败（连接失败、连接超时、代理以非 2xx 拒绝 CONNECT 的 `ProxyError`）时请求还没到达
上游，按传输重试规则重发（`max_retries`，退避上限 2 秒，第 2 次起计入 Work 辅助请求预算），最坏约等 `connect_timeout_seconds ×
(max_retries + 1)` 加退避。该字段不进入 Profile revision，调整它不会让持久 Work 换链。
httpcore 读代理 CONNECT 回复时用的是读超时：代理接受 TCP 后一直不回 CONNECT 的情况仍按
`timeout_seconds` 等待。

已发出请求后连接中途断开（`RemoteProtocolError`、`ReadError` 等）时，上游可能已受理并计费，
结果未知。httpcore 在请求体写失败时会继续读回复，断开同样表现为 `RemoteProtocolError`，
所以异常类型不能证明请求体没写完，不另分发送阶段。适配器把它们统一包装为
`LLMUnavailableError`（原异常留在 `__cause__`），只发一次；读超时同样只发一次（`LLMTimeoutError`）。
[同一 Profile 的传输重试](../../src/yuki/llm/json_http.py)最多尝试 `max_retries + 1` 次。
带 `native_tools` 的请求本跳只发一次。其他请求仅在连接失败、连接超时、代理拒绝 CONNECT、
连接池等待超时，或 5xx（504 除外）且未报告正用量时可重试。

Chat、Responses、Anthropic、Gemini 共用这一判据。拒绝响应的原始用量计数或协议解析出的
任一计数大于零（包括缓存读写和推理分项），即停止本跳重发和跨 Profile 切换。
保留协议能确认的分项，未知总量不补零。Anthropic 的 `input_tokens` 只计未缓存输入，
缺少缓存读取或创建计数时，失败诊断用 `uncached_input_tokens` 保留这项，
`prompt_tokens` 与 `total_tokens` 仍未知。显式零和未报告用量沿用对应状态码的重试规则。
先收到无用量 503，再收到带用量 503，实际请求与预算各计两次，首个尝试仍记一次用量未知。是否计费以供应商账单为准。

Work 对超时和不可用类错误核对失败诊断中的 `physical_request_count` 与
`not_accepted_request_count`（备用链按各跳合计），仅两者相等时可按 2/10/30 秒重排。
读超时、504、回复中途断开或带正用量的 5xx 使 journal 停在 `dispatched`，
涉及原生服务端工具时按 `LLMNativeToolError` 处理。4xx 拒绝报告正用量时，传输层记录
`rejection_reported_usage`，Work 确认原输入并保留派发记录，不因未结输入再次排队。
普通请求错误、鉴权失败和额度耗尽保留原分类码。未报告正用量的 400 仍走原 `paired` 路径。
失败时保存 `paired` 与结算本次派发的输入共用写事务。这些输入仍可供恢复时读取，
只有此后到达的消息、子结果等新事实才会引发新的业务唤醒。传输重试仍按原调度执行。

[冷恢复](../../src/yuki/runtime/work_journal.py)按原派发的 `metadata.input_ids` 区分
已送入请求的 `staged` 输入与后到交办。已送入的输入按原 ID 结算，仍是可读取的工作材料。
单独的旧输入、唤醒或完成通知不能重买丢失的响应（`work_response_not_persisted`）；
有人明确要求恢复时，这个要求本身就是新业务输入。
Yuki 自己取消的请求不在此列，见[主运行时](main-agent-runtime.md)的换链说明。
有新业务输入时沿新链继续，包含下一次接管已暂存、尚未派发的新交办。
若派发日志缺少输入 ID 或协议对象损坏导致读不到派发证据，单凭暂存状态不能判定送达或授权重购。
读取失败仍报 `work_journal_corrupt`。无新交办而失败时，
未证实的暂存记录按原终态清理标为 `cancelled`，保留原记录，后续不作为已消费材料呈现。

## 显式备用链

`model_profiles.toml` 的可选 `[fallbacks]` 按用途列出有序备用 Profile，例如
`chat_agent = ["backup"]`；缺省或空列表就是没有备用，行为与没有该段时相同，无运行开关。
链只挂在 `ModelTask` 路由上；独立视觉、ASR、Embedding 与搜索连接没有备用链。

切换只在执行器（`TaskModelExecutor`）里发生，适配器只多记一个“未受理”计数：

- 仅当[执行器](../../src/yuki/model_runtime/executor.py)判定本跳未受理时切到下一跳：本跳每一次物理尝试都是连接失败、连接超时、
  代理拒绝 CONNECT、本地连接池等待超时，或上游明确返回 429、5xx（504 除外）、401/403、[Gemini 预付额度拒绝](#上游拒绝分类)
  且回复未报告非零用量；以及 0 次物理请求的密钥缺失。先执行上文的本跳规则，再按整跳的尝试记录决定是否切换。
- 504 网关超时、读超时、读写中断、回复中途断开等结果未知的失败不切换，也不在本跳内重发，
  沿上文的传输失败与回执路径；
  400/404 仅在服务商返回明确的模型错误码（`error.code` 为 `model_not_found` 或 `1211`）且满足未受理条件时走备用。错误正文只供诊断，其他请求形状问题、空回答、截断、畸形工具调用、内容拒绝与容量超限不切换。
  取消、被新 Turn 取代和后台让路不是 Provider 故障。缺少 usage 的拒绝不能证明上游未计费。
- 只有不带 ProviderContinuation（`continuation`、消息或 `continuation_items` 里的私有项）的请求走链（新链首请求、结构化任务的每次调用、公共 compact）。
  带续接状态的请求只发给产生它的那个 Profile（必须仍在链内），失败照常失败，不把私有状态发往
  别处；链内跟随由续接状态决定，没有计时、冷却或健康探测。每条新链都先试链首。
- 续接请求确定未受理、且该用途还配了别的 Profile 时，根 Work 按 2/10/30 秒重排一次激活：它本来就会
  开一条新的公共链，新链从链首走起，可以落到备用。已执行的工具只作为材料带入，不重跑，预算不重置。
  子 Work 续的是同一条私有链，重排只会遇到同一个拒绝，仍按失败结束；没有备用时也不重排。
- 链首（或续接所属 Profile）不满足请求能力或容量时照旧报错，不因此改选别的 Profile；
  只有切换途中的备用跳在缺能力（含原生搜索）或已知容量放不下时记为跳过。
- 密钥缺失只在该用途配了链时记一行 0 次物理请求的失败调用；未配链时照旧直接报错、不记录。
- 每跳是一次独立逻辑调用，单独写 `model_invocations` 行；第二跳起若之前已有物理派发，
  按辅助请求计入原 Work 根预算（与传输重试同一入口），预算耗尽即停止。Main 的派发守卫与
  journal `dispatched` 只记一次，冷恢复沿原回执，不因配了链而重新派发。
- 全部跳失败时抛出最后一个真正派发过（物理请求数大于 0）的跳的原异常，诊断附 `fallback_hops`，
  `physical_request_count` 为各跳之和。日志记一行 `model_fallback task= from= to= reason=`。

请求按链首生成。每个备用 Profile 都要满足用途的默认能力。记忆用途还需满足链首结构化模式所需能力（`function_tool` 需 `tools`，`json_schema` 需
`structured_output`）；备用不得重复或等于链首，用途名必须已知。聊天及插件会话的链首使用其他协议时，
备用不能是 Chat Completions。Chat 的普通工具调用不产生续接状态，同链下一次请求会回到链首，
而 Responses 等链首不接受这种工具历史。不要求原生搜索：链首是原生搜索时也可以配置没有
`native_web_search` 的备用，带原生搜索工具的请求在运行时跳过它。不比较上下文窗口：备用窗口较小只在单次请求放不下时跳过；Main 的
容量规划仍按链首，备用的上下文窗口建议不小于自动整理触发值加输出额度。

Profile revision 覆盖整条链：改链或改备用 Profile 后，持久 Work 下次激活显式开新链；链为空时
revision 与没有备用链时相同。Admin 快照回传 `fallbacks`，Desktop 原样保存不会丢链；提交的文档不含该字段（旧客户端）
时保留已存链，显式空映射才清除；热保存后
新请求立即用新链，已 pin 的激活保持原链。`yuki model routes` 显示 `fallback_profile_ids`。
空链在保存时不写 `[fallbacks]` 段；本功能之前的代码会拒绝含该段的文件，回滚代码前须先删掉该段。
`[oauth_accounts]` 与 Profile 的 `oauth_account`、`credit_rates` 同理。
看门狗对配了链的用途读最近一次成功调用：落在备用上时报告 `component:model_fallback:<task>:<profile>`，
主聊天明确报模型不存在或鉴权失败后由备用接手，备用成功记录提交后立即唤醒原看门狗检查，仍按现有通知间隔和回执处理。聊天回复不等待诊断写入。每次调用记录当时的链首，其他链首的成功不能证明当前主模型出现故障。链首再次成功即清除，不设时间窗。

## 用量与 HTTP 请求口径

适配器先准备完整 httpx Request，包括路径、Header 和 JSON 编码，再沿原派发核验与预算登记进入 send。准备失败不登记实际请求，也不调用上一条请求的失败收尾；登记后 HTTP 段的异常仍按原请求收尾。

同一次逻辑调用的协议 payload、编码字节与 wire fingerprint 只准备一次，原传输重试复用它们；
每个物理 attempt 仍分别核当前来源、登记预算和 usage，保留各自 trace 与未知事实。
Provider 的 `complete` 实现在真实派发边界调用共同 dispatch guard，非 HTTP/Fake 实现也遵循此合同；
Executor 负责原名额和逻辑优先级，不再重复核同一个物理派发。
成功 body 解码一次，以该 attempt 独有的只读 JSON 树交给 usage、finish hook 和协议 parser。
保留原 response 字节与既有 opaque 隔离复制；parser 不修改共享树，解析失败仍保存实际已报告用量。

Main 容量准备通过 `PreparedModelInput` 显式交给 Executor。只有同一归一化请求对象与原 Profile
才能复用该完整估值；请求或 Profile 改变则按实际输入重新准备，其他 Executor 入口继续核已知容量。
准备对象归本次调用所有，嵌套声明和 opaque 不在交接后原地修改；不使用全局缓存或 hash 代替输入。

`model_invocations` 一行表示一次逻辑模型调用，`calls` 继续按该行计数。`physical_request_count`
只统计实际进入 HTTP 客户端的请求尝试，包括传输重试和 Claude 原生搜索暂停后的续发；
路由、配置或本地校验失败不计入。`unknown_usage_request_count` 统计其中未获得上游总 Token
报告的尝试，不能按零 Token 或零费用处理。每次物理响应（包括兼容错误包）已明确报告的 usage 由 transport 记录，executor 是逻辑
归并的唯一边界；同一次解析重复上报不重复计数，Claude pause 每次物理请求分别记账。
输入/缓存字段只有全部物理尝试均报告该字段时才有完整总量，任一缺项保持 NULL，避免用部分
输入与完整缓存构造错误覆盖率。输出/总 Token 保留已报告的小计，并同时记录未知物理请求
数，不把小计称为完整账单。显式零仍为零，缺失仍为未知；这些合成兼容错误形状不
证明官方错误响应格式或实际账单。

历史调用的两个字段为 NULL，无法从原逻辑记录
反推出真实 HTTP 次数。缓存率只使用上游明确报告缓存量的输入作分母，并同时保留未报告计数。

同一 Main 链里的请求另记 `request_kind` 与 `request_chain_id`（0161）。`request_kind` 为
`main`、`execution_compact` 或 `public_compact`，由发起处按实际规划传给 executor，不进入
`ChatRequest`、请求正文或请求头，也不改变 compact 回执与输入摘要；`request_chain_id` 是该次
请求已有的 `ChatRequest.request_chain_id`。compact 请求带被压缩的旧链，其后的 Main 带新链；
Work 的 `runtime_work_journal.chain_id` 与进度里的 `chain_links` 记录同一换链，可据此把调用
关联到 Work。[画图](drawing.md#用量)各跳的 `request_chain_id` 使用同一个画图运行 ID，`request_kind` 为空。
记忆、SELF、Dream、搜索桥等其他任务两列为 NULL，由 `task` 区分。0161 之前的
行同样为 NULL，表示未知，不回填。写入仍是原诊断 writer 的单行条件 INSERT，不读历史；
`model_phases` 诊断带同样两项。管理用量的四维聚合不变。

管理用量按记录发生时的 task/provider/model/profile_id 四维，从一次只读快照聚合。
今日按调用方明确的 IANA 时区，近 24h/7d 为滚动窗口；全部留存不等于完整生命周期。
同一实际模型的不同 Profile 可合并，曾用同一 Profile 的不同模型不能合并；不查当前配置
重写来源，退休任务与未知标签仍贡献总量。筛选后的摘要、组与占比使用同一结果集。
逐字段 coverage 区分缺报告与显式零，缓存率只取输入和缓存均已报告的同样本。
HTTP 用量的 unknown_usage 还计入已有 unknown_usage_request_count>0 的逻辑调用，
不以已报告总量小计掩盖其他尝试未知；原零/未知输入不会生成无定义百分比。
参数、响应与修订 9 的协调发布合同见[管理 API](admin-api.md#用量读取)。

原生搜索是否启用以当次请求合同记录；Google/Claude 的原生搜索可能另有工具费用，当前账本
没有供应商账单或可靠的原生工具价格，费用显示为未知，不从 Token 用量推算为零。
独立原生搜索另记一条 `model_invocations.task=web_search`，归入搜索连接与模型，
记录上游返回的输入、输出、缓存 Token 和实际 HTTP 请求数；无可信 grounding 记失败，
失败不会切换后端。没有上游用量时保留未知。外部 REST 只计原工具调用与实际 HTTP 尝试。

缓存查证使用实际物理 HTTP 请求及上游返回的 usage，缺字段保留未知。
删除旧应用层 cache-shape 代理哈希与常态 WireRequestObserver 全量哈希/链路缓存；
需要比较前缀时在获准查询的原请求上离线比较，不为每次业务调用重复序列化历史。
相同 messages 的不同原生签名仍可能改变最终输入，代理上游最后一跳不在本机观测内。
主 Agent 从真实 Conversation、generation 与当前 Work 分支传递 `x-session-id` 请求元数据；
编号不写进模型正文，不使用每次激活的 chain UUID 或 prompt hash。每个请求单独建 Header，
不修改共享连接。没有真实代次的独立调用不借其他会话编号。
用量记录保留上游实际返回的 cache creation 与 cached input 字段；未返回的字段在原记录中
保持为空，不从 TTL 子项推断缺项。`model stats` 使用原领域聚合，原记录用于核对未知覆盖。

支持显式缓存断点的 Responses 连接在 Profile 的 `capabilities` 中声明
`prompt_cache_breakpoints`（例如 OpenAI GPT-6.1 Terra）。未声明时保留原序列化，
适配器不按模型名称猜测支持情况，也不向 DeepSeek、Gemini 或 Claude 注入 OpenAI 参数。
CLI 与 Desktop 安装、重配置和升级均不按地址或型号自动添加缓存断点。需按实际服务和协议显式启用，更换型号或端点时重新核对。Chat 适配器不传递此断点。支持范围与内容块格式见
[OpenAI 缓存文档](https://developers.openai.com/api/docs/guides/prompt-caching)。
启用显式断点后，OpenAI／兼容 Responses 将初始静态说明放入可标记的 developer 内容块。
公共通路在历史最后一条 user 消息上标记。已配对根 Work 正常唤醒时，额外标记最后一个稳定工作块。
如果工作块穿插在公共历史之间，公共断点保留在第一块之前的最后一条 user，后续聊天的公共断点只在本次私有渲染中移除。
没有可标记的历史 user 时省去公共断点。Responses 的 output_text 不支持断点，assistant 内容保持原样。
继续使用默认 implicit 缓存，工具回合沿原协议尾部追加；显式点不改变消息正文、
固定工具或执行顺序。缓存提示随原私有消息持久化，公共 FrozenFragments 只保留原事件内容；
重新装配和 compact 沿实际公共边界产生新提示，不常驻旧运行资料、不新增缓存账本。

Responses 的 `input_tokens_details.cache_write_tokens` 直接记入
`cache_creation_input_tokens`，成功与失败回执共用该来源。30 分钟／12 小时子项不映射成
Claude 的 5 分钟／1 小时字段。短固定前缀可能达不到上游缓存起点，单次结构化任务的
不同 user 批次也未必复用；不为命中率填充文本或改变业务历史。命中率和写入量须分别读取
真实 usage，受控实验不能代替生产流量或账单。

## 验证边界与协议来源

协议回放验证参数、工具配对、截断和私有状态恢复。[备用链 E2E](../../tests/integration/test_model_fallback_chain_e2e.py)覆盖传输与路由。生产连接、真实搜索来源、可见交付、前缀缓存和实际费用分别按部署配置与相应回执核验。

- [OpenAI Chat 参考](https://developers.openai.com/api/reference/resources/chat/subresources/completions/methods/create)
- [DeepSeek 思考模式](https://api-docs.deepseek.com/guides/thinking_mode/)
- [Qwen 思考参数](https://www.alibabacloud.com/help/en/model-studio/deep-thinking)
- [Kimi 思考模型](https://platform.kimi.ai/docs/guide/use-thinking-models)
- [MiniMax OpenAI 接口](https://platform.minimax.io/docs/api-reference/text-openai-api)
- [Groq 思考协议](https://console.groq.com/docs/reasoning)
- [Mistral 思考内容块](https://docs.mistral.ai/studio/conversations/reasoning)
- [GLM 思考模式](https://docs.z.ai/guides/capabilities/thinking-mode)
- [Claude adaptive thinking](https://platform.claude.com/docs/en/build-with-claude/adaptive-thinking)
- [Claude 结构化输出](https://platform.claude.com/docs/en/build-with-claude/structured-outputs)
- [Gemini thought signatures](https://ai.google.dev/gemini-api/docs/generate-content/thought-signatures)
- [Azure v1](https://learn.microsoft.com/en-us/azure/ai-foundry/openai/api-version-lifecycle?tabs=key)
