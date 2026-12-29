# 第三阶段专项 · 联网搜索与网页读取

2026-12-29 · Yuki `333d603a` / Desktop `185da1b7` · [#985 搜索对照](https://github.com/YuanYeYouTao/Yuki/issues/985#issuecomment-8187766624) · [#976 配置范围](https://github.com/YuanYeYouTao/Yuki/issues/976)

## 1. 要交付的判断与改动

同一个问题，哪个路径能更早给出**有来源支持的有效回答**？能否搜到境外原站和能否读到指定网页分开回答。保留现有默认选择，先做同题兼容评估，再把兼容的 DeepSeek 独立 Search / Fetch 做成与 Tavily 并列的显式外部后端。分别报告搜索与读页适用范围、失败样本、未验证能力和撤销路径。桌面本地查找归客户端专项。

历史窗口中 Astra 的 32 次含嵌套请求的搜索工具耗时中位为 43.08 秒，内层请求占工具累计时间的 93.24%。切换后的 Flash Bridge 有一次成功的内层请求用时 3.90 秒。早前 Bridge 回执出现过 GitHub、arXiv、X 等域名。三项观察均不能推断独立 API 的覆盖、加速或费用。按[主单](https://github.com/YuanYeYouTao/Yuki/issues/985)分开核对外部等待和本地装配。

## 2. 先保全已有选择，再接入

沿[共同约束](../../architecture/development-contract.md)、[搜索合同](../../deepseek-search-bridge.md)、[模型连接](../../architecture/model-providers.md)和[工具结果](../../architecture/tool-results.md)执行。Yuki 决定是否搜索、搜索什么、是否再读、如何引用。不得从提问、语言、站点、日期、品牌、密钥是否存在或错误内容推断后端。

| 入口 | 现状与任务 |
| --- | --- |
| [工具声明与执行](../../../src/yuki/services/agent_tools.py#L600-L652) · [内联工具](../../../src/yuki/services/native_tool_binder.py) | 保留 `web_search`、`read_webpage`，不新增模型可见工具。`disabled` 继续关闭。区分部署模式和 Profile 的 `native` 内联、`bridge` 独立模型、`external` 本地后端、协议允许的 `both`。复查同名工具冲突，尤其是 Messages 协议及无显式模式的旧配置。 |
| [默认补齐](../../../src/yuki/model_runtime/search_defaults.py#L43-L99) · [装配](../../../src/yuki/application/modules/web.py#L235-L319) | 当前补齐特判 Tavily，其余可能落回 model。用后端合同统一识别显式外部选择，避免生成模型搜索连接覆盖新后端。复用 `search_backend`，不新增 WebMode，不借用旧 `deepseek_anthropic`。保留模型搜索默认生成、显式关闭、手选连接与原升级读取逻辑。 |
| [路由](../../../src/yuki/application/modules/web.py#L145-L172) · [固定本轮选择](../../../src/yuki/services/agent_runner.py#L312-L323) | 按调用任务解析。显式 Bridge 优先于全局后端，`external` 与 `both` 也优先采用 Profile 的本地搜索连接。切换外部搜索时，目标 Profile 选 `external` 并解除其本地模型覆盖，再核实实际生效后端。聊天和插件会话都用 Bridge 时，无模型任务上下文的 SDK 直调可能无默认搜索、只在本地读页。只切聊天到 external 也可能启用默认后端，让 SDK 开始付费搜索或向外部服务提交 URL。旧 Runner 保留原实例，退出后释放，热应用用新 Runner 查证。 |
| [搜索与提取接口](../../../src/yuki/web/base.py#L24-L39) · [原生搜索桥](../../../src/yuki/web/native_bridge.py#L84-L143) | 新增外部 REST 适配器，复用 `search`、`extract` 和已有关闭生命周期。外部路径直接返回来源，不引入辅助模型。模型搜索仍按所选协议读取原生证据，读页仍用[本地下载器](../../../src/yuki/web/page_extractor.py)。显式 Tavily 沿原 Search / Extract。保留仅能直读时的能力。 |

### HTTP 协议与来源

- [DeepSeek Search](https://api-docs.deepseek.com/zh-cn/guides/search/) 使用 `POST /v1/tools/search` 的文本搜索。只传工具查询、条数与可表达的检索条件，不附用户原话、会话历史、用户 IP、函数清单或私有协议。默认不索取全文，绝不遍历结果补抓。区分空结果、格式错误与没有可核验 URL。按上游顺序归并相同规范 URL，保留真实标题、摘要、时间及可用评分。`snippet` 与 `summary` 都按来源摘要处理，避免重复填入正文。无日期留空，保留时间偏移，不用本机时间回填。
- 复核 [`since`、`until` 和 `recency`](../../../src/yuki/services/agent_tools.py#L1689-L1723) 与[日期换算](../../../src/yuki/services/agent_tools.py#L1811-L1828)。输入为带时区的含起点、排终点区间，现有实现按 UTC+8 折日。按协议验证日期操作符的边界、跨日与同日查询。可表达但未经来源验证的日期保留 `date_filter_unverified`。不能等价限制时说明实际范围，尤其不能把通用网页伪称为只搜新闻。保留 Yuki 写出的查询，不用关键词猜测意图。
- [DeepSeek Fetch](https://api-docs.deepseek.com/zh-cn/guides/fetch/) 只在显式读页时向 `POST /v1/tools/fetch` 传经现有公开地址校验的单个 URL。允许历史或独立链接，不把本地阅读问题发送给只接受 URL 的接口。用原 URL 关联返回的标题和 Markdown 正文，不虚构跳转终点。直读保留 DNS 固定、逐跳校验与代理行为，第三方抓取的网络过程不可从本地推断。
- [Tavily Search](https://docs.tavily.com/documentation/api-reference/endpoint/search) 与 [Extract](https://docs.tavily.com/documentation/api-reference/endpoint/extract) 分开核验。修正[无 raw_content 时把摘录复制为正文](../../../src/yuki/web/tavily.py#L146-L168)的偏差。核对 HTTP 200 里的逐项失败。去掉[通用结果](../../../src/yuki/web/models.py)对 Tavily 的隐式归属，来源和响应均标实际后端，旧缓存及既有回执保留原义。
- [插件直调](../../../src/yuki/plugin_host/facades.py#L1649-L1699)和[插件 Agent](../../../src/yuki/services/main_agent_backend.py#L552-L555)分别核 `WEB_SEARCH`、`WEB_READ`。模型正文的链接与 `provider_summary` 不作为来源。核对[结构化结果进入后续轮次](../../../src/yuki/services/turn_execution.py#L1706-L1742)、[原件与分页](../../../src/yuki/capabilities/results.py#L255-L295)、引用与模型可见预览，保留超长内容和部分成功。读页失败不推翻原搜索结果。[模型投影](../../../src/yuki/services/agent_tools.py#L1780-L1809)与[插件投影](../../../src/yuki/plugin_host/facades.py#L3048-L3056)均省略 provider。按内部结构化结果和真实出站核实后端，不为验收扩展工具输出。

### 配置闭环与回退

1. 联动 [#976](https://github.com/YuanYeYouTao/Yuki/issues/976) 的搜索部分。超管在本人私聊说“主聊天模型别动，把联网搜索换成 DeepSeek 独立 API，插件不变”，由 `yuki` 工具查目录、消费者和当前路由。先比较全局后端及各 Profile 的实际去向，识别共用 Profile、凭据及继承者。作用域受共享设置牵连时，优先利用已有显式覆盖保留其他消费者。无法单独表达时指出具体冲突，不静默改全局。保存前后列清主聊首备、搜索、读页和插件的实际差异。
2. [独立连接](../../../src/yuki/model_runtime/connections.py)、[密钥输入](../../../src/yuki/services/commands/provider_input.py#L180-L205)、[凭据选择](../../../src/yuki/services/commands/model_secrets.py)、[加载与保存](../../../src/yuki/admin/config_files.py#L166-L194)均有 Tavily 专用字段或判断。按显式外部后端绑定命名的密钥引用，保留旧 Tavily 引用和旧命令的去向。复用现有私聊来源、sidecar 与环境解析，明确授权才共用引用。网关、订阅令牌和无关连接不得按模型品牌转交。同步核对[命令目录](../../../src/yuki/services/commands/catalog.py#L165-L173)、撤销、已加载连接的缺钥判断及[技能分享的私有内容检查](../../../src/yuki/services/commands/skills.py#L130-L154)，都沿实际引用取值。
3. 对齐 [Profile](../../../src/yuki/model_runtime/profiles.py)、[部署设置](../../../src/yuki/settings_domains.py)、[管理工具](../../../src/yuki/services/commands/model_auxiliary.py)、[管理 API](../../../src/yuki/admin_api/model_models.py)、[安装向导](../../../src/yuki/deployment_setup/command.py)和 CLI。核对安装后重读、非法候选不激活、并发 revision、仅保存、已加载、待重启和实际派发。`[search]` 连接段或其有效密钥变更沿当前重启合同。按[配置专项](phase3-management.md)显式恢复原值或原缺省状态，不把 `auto` 当作任意旧值，不以撤销提示代替实际回执。降级前先用当前版本恢复旧版可读配置，保留其他后来变更、原执行与回执。
4. Desktop 在 [ModelPurposes](https://github.com/Institute-of-Agent-Life/Yuki-Desktop/blob/185da1b7dd20bfa929408375512a6c2178b980a5/src/renderer/views/ModelPurposes.tsx#L200-L260) 和 [model-document](https://github.com/Institute-of-Agent-Life/Yuki-Desktop/blob/185da1b7dd20bfa929408375512a6c2178b980a5/src/renderer/views/model-document.ts) 有后端选项与凭据映射。同步生成 Admin OpenAPI 和类型、更新连接引用、各语言文案与 [Electron 场景](https://github.com/Institute-of-Agent-Life/Yuki-Desktop/blob/185da1b7dd20bfa929408375512a6c2178b980a5/tests/e2e/model-purposes.spec.ts)。现有界面把非 model 后端统一显示为 Tavily 密钥。[订阅编辑](https://github.com/Institute-of-Agent-Life/Yuki-Desktop/blob/185da1b7dd20bfa929408375512a6c2178b980a5/src/renderer/views/ChatGPTPlan.tsx#L110-L135)又将内联与桥接自身映射到同一选项。按实际服务能力呈现，验证编辑别项不会改写路由或误绑密钥。配套 PR 与服务端互链。同步搜索、模型、配置合同及[功能手册](../../../src/yuki/handbook/pages/web-search.md)、[问法清单](../../../tests/fixtures/handbook_questions.json)。

一并核对[运行设置手册](../../../src/yuki/handbook/pages/settings.md)、[联网手册](../../../src/yuki/handbook/pages/web-search.md)及实际帮助。说明深度、重试、超时分别由哪个后端消费，避免把 Tavily 专有选项套到其他服务。

**恢复中的搜索路由。** S03、M04、R15 共用下列反例。A 显式 Bridge，B 选择外部，保留 A 档案，只把主路由由 A 切至 B。[旧 Work 可恢复原模型链](../../../src/yuki/model_runtime/executor.py#L391-L421)，而[搜索后端按当前任务装配](../../../src/yuki/application/modules/web.py#L235-L290)。分别比较在途轮、热改后唤醒、冷启唤醒和新根，再对照 A 被修改或移除。核声明、实际搜索词和 URL 的接收方、授权、预算与回执。发现分歧时从真实生效的选择收敛，不能凭新 Runner 就断言走 B，不能把旧请求重投另一端。

## 3. 拆等待与真实请求

- 沿原轮次、工具操作、子请求、响应配对和 Social 回执关联。分别量复用判断、并发等候、HTTP 传输与上游处理、正文解析、证据投影、artifact 写入、下一请求装配和最终交付。按已有边界记录，不能分解的等待保留合计。读页[封装耗时为零](../../../src/yuki/services/agent_tools.py#L1735-L1748)，缓存可能带回原调用时长，均不用作本次实测。独立 REST 走实际 HTTP 记录，不能靠有无模型台账推算。
- [批次协调器](../../../src/yuki/capabilities/coordinator.py#L145-L215)已有连续安全读并行。保留模型选定的调用、并发配置、执行授权与原顺序配对。固定请求与输出规模，增加独立查询，比较批次总跨度、慢分支和串行等待。遇到真实前序依赖、写操作或发送保留顺序。来源条数增加时用一次归并，Yuki 自身不给搜索追加抓页，计入实际处理字节。上游已执行的 [open_page](../../../src/yuki/web/native_bridge.py#L181-L202) 与可核验来源、用量单列。先证明哪里仍在串行或重复，再动实现。
- 分清批内只读复用、[Bridge 结果缓存](../../../src/yuki/web/bridge_state.py)、直读缓存、模型前缀命中和原执行回执。对比冷请求、同参数复用、跨参数或凭据变化。完整且语义相同才复用，验权照常。缓存损坏或不可用时不改变已确认结果。独立接口先测无缓存路径，有收益再评估复用已有缓存，按后端、操作、端点、凭据和实际参数隔离。不要新建来源索引或常驻协调器。
- [原工具计量](../../../src/yuki/services/invocation_service.py#L169-L210)和 [Bridge 辅助请求](../../../src/yuki/web/native_bridge.py#L105-L126)分开。REST 不冒充模型请求，分别列工具执行、物理尝试、有效结果、服务端计费单位、主模型新增 Token 和实际账单。按 [DeepSeek 当日价格](https://api-docs.deepseek.com/zh-cn/quick_start/pricing/)，两个独立 API 各 5 元 / 千次成功请求，搜索看非空结果，抓取看返回正文。内置工具调用免单次费用，模型 Token 计费。保存实验当日价格依据，估算与实际分列，缺失保留未知，不把价格写入产品策略。
- 核实 [Tavily 的超时和错误重试](../../../src/yuki/web/tavily.py#L175-L212)是否重复付费。按实际未受理依据与显式设置处理。已发出而结果未知、已付或已确认的操作都不给自动重购资格。后端失败不改走模型、其他搜索服务或本地直读。中断沿原执行、预算和回执恢复，缓存缺失不授权重发。

## 4. 失败先行的端到端矩阵

先列每条用例的失败分支，录现状，再改实现。复用[搜索与读页分离](../../../tests/integration/test_web_search_read_separation.py)、[引用与正文](../../../tests/integration/test_search_citation_shape_e2e.py)、[模型搜索配置](../../../tests/integration/test_search_configuration.py)、[私聊管理](../../../tests/integration/test_management_provider_e2e.py)、[搜索切换](../../../tests/integration/test_yuki_model_auxiliary_e2e.py)和[真实 HTTP 保存](../../../tests/integration/test_search_connection_mode.py)的入口。脚本模型用于固定决定，合成凭据与本地可记录端点用于可重复回放。自然语言选工具的正确率和真实联网质量另外取样。

| 场景 | 注入变化或失败 | 核对依据 |
| --- | --- | --- |
| S01 路由 | 部署关闭、旧 Tavily、旧 DeepSeek 升级项、无搜索连接、同名工具冲突，主聊与插件各用独立 Bridge 后只改主聊 | 保存文件、运行目录、实际声明、HTTP 目的地和无请求分支一致。分测插件 Agent 与 SDK 直调，核对切换前后每个搜索词及读页 URL 的接收方，保留未选用途及仅能直读的能力。 |
| S02 私聊授权 | 仅给密钥、明确复用、共享引用、无授权、身份移交、目标不明、并发改动、自定义环境别名被 sidecar 覆盖、密钥轮换或缺失 | 本人来源与执行时资格正确，主聊首备和未选用途不变，无跨端点发送。按实际差异给出回执。用合成凭据核对技能分享时的密钥识别。 |
| S03 切换和撤销 | 同轮配置后立即搜，新根再搜，旧 Work 等待后唤醒，换密钥重启，待重启时提交坏配置，重放旧管理请求 | 对照已保存、内存和实际端点。原请求不改写今天的设置，撤销恢复原选择。 |
| S04 来源 | 空数组、错类型、重复链接、坏 URL、无标题、只有摘要、模型虚构链接、部分原生步骤失败 | 核对来源顺序、空字段、出错阶段及原文。无额外 Fetch，不缓存部分失败。 |
| S05 条件 | 新闻、相对时间、跨时区边界、发布时间缺失、同日区间、结果数量变化 | 比对入参、实际出站及日期证据。无等价语义的筛选如实说明。 |
| S06 读页 | 未搜索的公开 URL、私有地址、重定向、代理、空正文、404、动态壳、登录页、Tavily 逐项失败 | 核对是否向目标派发、正文锚点和阶段错误，区分抓取与内容有效性。保留[直读代理回归](../../../tests/integration/test_web_page_proxy.py)。 |
| S07 插件和长结果 | 只有搜索权或只有读页权、撤权后缓存命中、超长结果、重复来源、换链与原件过期 | SDK 与插件 Agent 分开检查。核对原件、预览、分页、引用与失效范围。用[原有来源用例](../../../tests/integration/test_tool_surface_prep2_e2e.py)核对 [portable_search 去重及截断](../../../src/yuki/runtime/work_session.py#L97-L116)和[换链恢复](../../../src/yuki/runtime/work_session.py#L170-L207)。合同变化、丢响应与来源失效分测，不补回失效证据或重新购买。 |
| S08 复用与并发 | 同批独立查询、重复只读、相同文字不同时间范围、部分限流、换凭据、缓存失效或不可用、搜索后才知道 URL、读写交错 | 对照工具调用键、真实尝试和执行跨度。独立项不互相替代，依赖项不抢跑，原配对不乱序。 |
| S09 恢复与费用 | 401/403、429、5xx、请求取消、发送后超时、预算不足、上游完成到回执入账间中断、已入账后重启 | 逐项区分未发、拒绝、未知、已确认。保留原预算与结果，已付请求和已确认投递不重做。 |
| S10 跨端 | 向导、CLI、Admin、Desktop 互改，新旧端交叉保存，订阅只改思考档或额度，重启与回退 | 核实际配置、引用消费者、重新加载和新一轮请求。不能识别的字段不得静默丢失，保留真实页面证据。 |
| S11 真实搜索 | 固定主模型、同一时段、中英文同题，原站与转载、近期与历史、自由检索与站点限定分组 | 比较独立 Search、Tavily Search、Flash Bridge 与原模型 Bridge。统一请求条件，保留完整结果与实际条数。预先选定对照深度 K，离线核前 K 个可见来源的命中、首次出现位置、时效与引用支持度。Bridge 引用次序不代表检索排序，只有原始名次可证时才报排名。 |
| S12 真实读取与整轮 | 使用相同的已知 URL，含搜索未命中项。只搜、只读、搜后读、多页与直接回答对照 | 比较 Fetch、Tavily Extract、直读的正文锚点、缺失、截断。单列搜到读不到、能读没搜到。对照整轮时间和每个有效答案的成本。 |

**产物**　按场景保存版本、执行命令、输入种子、合成或脱敏响应、原文锚点、预期与实得、工具到实际请求的时间线、配置前后差异及回滚回执。公开样本覆盖代码发布、文档、论文、社区帖和中文对照，保留样本日期与可重放快照。另列真实网络采样与不可复现的变化，不以重放声称线上成功。真实用户查询、私聊、凭据及私有协议不进入公开材料。逐组报告样本量、失败与缺样、中位数和 P95、首个有效答复、完整交付、额外读取及成本。嵌套不累加，并行按实际关键路径。数据不足时列明尚不能判断的部分，不据单次快例切换默认后端。
