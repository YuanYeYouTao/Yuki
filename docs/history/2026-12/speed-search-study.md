# 检索与读页分别选路的调研

2026-12-29，基线 `c6832396`。[#985 搜索对照](https://github.com/YuanYeYouTao/Yuki/issues/985#issuecomment-8187766624) · [开发约束](../../architecture/development-contract.md#3-provider-与模型任务) · [联网合同](../../deepseek-search-bridge.md) · [第三阶段验收](phase3-search-acceptance.md)

## 判断及边界

要量的是从入站到首次有来源支持的有效回答，同时量后续完整投递。前者可能晚于第一条进度消息。搜索速度、来源质量和正文提取速度是三个不同的问题。

[原六题采样](../experiments/phase3-replay-2026-12-29/README.md)每条路径每题一次。下表中的检索质量只核前五个可见来源里有无预定主机和路径，等效链接可能漏计，Bridge 返回次序不能当排名。读页用同六个预定网址，含失败。两列中位数不能相加推断整轮收益。

| 路径 | 检索中位耗时 | 目标匹配 | 读页中位耗时 | 找到正文锚点 |
|---|---:|---:|---:|---:|
| DeepSeek 独立 Search、Fetch | 0.807 秒 | 0/6 | 8.003 秒 | 4/6 |
| Tavily advanced、Extract | 2.226 秒 | 3/6 | 0.753 秒 | 5/6 |
| Flash Bridge、本地直读 | 6.293 秒 | 0/6 | 1.530 秒 | 5/6 |

DeepSeek Fetch 最慢一次 21.707 秒。读站点存在拒绝、正文不完整和动态内容，单看 HTTP 成功会低估未解决问题。优先对照“独立 Search + 本地直读”，另测“独立 Search + 已有 Tavily Extract”。前者保留本地获取正文、原地址核验与代理，后者会把阅读网址交给 Tavily。两种外部读页接口均不发送阅读问题。管理员显式决定接收方。测试前不改部署默认值。原订阅同题 Bridge、逐次结算、完整投递与答案质量缺少实测，不能宣称独立 Search 在真实问题上总是更好。

MiniMax 公开仓库的[共享搜索定义](https://github.com/MiniMax-AI/minimax-code/blob/83d6ef829e74471eef2ab0adfac9fad361c71967/packages/agent-tools/src/shared/web-search.ts#L5-L11)明确区分发现来源与核对正文，[桌面读页](https://github.com/MiniMax-AI/minimax-code/blob/83d6ef829e74471eef2ab0adfac9fad361c71967/packages/agent-tools/src/desktop/local-webfetch.ts#L25-L51)沿原会话与轮次调用适配器，失败单独交回。它们是同仓工具实现，不能据此推断 Bunny 每次都启用。Yuki 的 [Agent 工具](../../../src/yuki/services/agent_tools.py#L1693-L1762)已分别接收检索条件与已知网址。保留这种分工，不复制沙盒、工具名或自行猜测是否要再搜、再读。

## 从真实调用回溯

1. [AgentRunner](../../../src/yuki/services/agent_runner.py#L312-L332)先恢复或选择本轮模型链，再固定 Web 提供方与调用上下文。[路由](../../../src/yuki/model_runtime/search_routes.py)已分主聊、插件会话和 SDK 直调。插件直调在[宿主](../../../src/yuki/plugin_host/facades.py#L1649-L1700)明确退出调用 Agent 的上下文。
2. 基线 [WebModule](../../../src/yuki/application/modules/web.py#L149-L190) 的读页直接复用搜索对象。选外部检索就绑定同一外部提取器。Bridge 使用自身的本地直读，未设搜索后端时仍有本地直读。环境开关、模式、独立连接与 Profile 都没有独立的读页选择。第三阶段的[并发试验](../../../tests/integration/test_external_search_e2e.py#L281-L302)直接并发调用服务，不能代替 Main 调度验收。
3. [REST 请求](../../../src/yuki/web/external.py#L21-L91)已有长连接、并发控制及 HTTP 阶段计量。[Bridge](../../../src/yuki/web/native_bridge.py#L85-L160)还会调用辅助模型，沿原 Work 计入预算。让模型明确选择同批查询和已知的独立网址，可以缩短串行路径。必须等检索结果才能决定是否读、读哪个网址时，保持依赖顺序。既不推测性预取，也不省略原权限与回执。
4. 协调器只处理原调用号冲突，两个不同调用号仍须分别授权、准入、配对。基线普通会话下的[独占门](../../../src/yuki/services/effect_gate.py)间接挡住同键并发未命中。[BridgeState](../../../src/yuki/web/bridge_state.py)对完整结果缓存 600 秒、最多 128 项、单项最多 32768 字节。放开读并行后，同一轮同时请求相同 Profile、凭据与完整规范化请求，可能各买一次原可顺序命中的辅助模型请求。REST 原来就没有这层缓存。直读也有缓存，但无辅助模型购买。先验证 Bridge 的实购差异。

## 最小候选方案

- 在 [ModelProfile](../../../src/yuki/model_runtime/models.py) 加一个可空的 `read_backend`，沿 [WebPageExtractor](../../../src/yuki/web/base.py) 复用 `direct` 或已经支持的外部提取器。既有工具声明、全局模式、环境变量、密钥槽、请求协议和错误处理保持不变。复用同一 WebModule 已装配的服务、限流和关闭流程，不因多种组合创建重复连接。已选读页失败、缺密钥或无正文时原样交回，不切后端、不补抓、不把摘要当正文。
- 无显式选择时保留原路径。Bridge、external、both 和未配置搜索时，显式选择只改读页。没有可用的搜索服务时仍可独立读取已经知道的网址。disabled 仍禁用，native-only 保持排除两个本地函数。SDK 直调保持自己的默认逻辑，不因主会话单独改变读页设置而改投他处。
- 运行时与 [search_consumers](../../../src/yuki/model_runtime/search_routes.py) 共用去向解析。查询保存值与实际加载值分别沿 `model search`、`model show`、`model inventory` 投影。复用 [model options、edit、unset](../../../src/yuki/services/commands/model_settings.py) 和 [Profile 编辑](../../../src/yuki/admin/operations/model_profiles.py) 的原操作与撤销路径。现有 Profile 用 `model edit main read_backend direct`，恢复继承用 `model unset main read_backend`。新建时允许在 `model apply` 指定。共同使用一个 Profile 的多个任务要先核对影响范围。图片专用副本及自动生成搜索模型不携带原读页覆盖。
- [Admin 文档](../../../src/yuki/admin_api/model_models.py)增加可空可省略字段。[HTTP](../../../src/yuki/admin_api/http.py#L641-L655)已保留 omitted 与 null 区别。[保存](../../../src/yuki/admin/config_files.py#L511-L546)对同名旧配置收到缺字段时保留原选择，显式 null 按原规范移除。Desktop 按服务端 schema 支持情况展示选项，主动恢复跟随用 null。未配置时不改变旧链[指纹](../../../src/yuki/model_runtime/executor.py#L183-L221)。已提交请求不能因编辑被改写。新 Runner 走新选择，原 Runner 仍有旧 Web 对象。独立密钥变动按原来重启流程处理。
- 在同一 Runner 内只协调同一 Bridge 的原缓存键，先到者按现有流程查、购、写，后到者独立重查原缓存。使用等待者和执行者持有的弱引用锁，不长期保存请求、共享任务、异常或调用结果。不同键、不同激活和 SDK 直调不引入互斥。等待者与模型调用可直接取消。已进入文件写入时，等本次 SQLite 操作退出才归还键锁。失败、不完整和超过原容量继续遵守原缓存未命中语义；REST 不新增缓存或去重。物理调用、[根预算](../../../src/yuki/runtime/work_control.py#L1178-L1185)与原工具各自按事实记录。

## 先证伪，再实现

[本轮复验与复跑方法](../experiments/speed-search-2026-12-29/README.md)区分旧样本核对和新调度回放。

| 可能失败 | 验收方式与证据 |
|---|---|
| 选检索服务意外改了读页，反之亦然 | 真实管理入口、Runner 与 HTTP 夹具交叉。Bridge、外部和无搜索三类各验证继承及三个独立选择。核实际路径、密钥归属、原查询、URL、阅读问题和未发生的请求。记录无密钥、原生及禁用。 |
| 旧端普通保存、撤销和恢复清掉选择，或伪造已生效 | 保存、加载、热更新、旧端缺字段回存、显式清除、重启、旧命令回放，用原 revision 和权威出站记录核对。旧链、切换中请求与 SDK 直调分列。 |
| 插件只获搜索也取得读页，或直调继承主聊去向 | 分别只授权 WEB_SEARCH、WEB_READ、都授权及均未授权。含同批混合调用、主聊和插件使用相同及不同 Profile。拒绝的工具不能产生出站。 |
| 两次独立操作实际串行、配对错位，或需要依赖的操作被自动预取 | 在 Main 发两条独立查询或一查一读，让早请求等晚请求进入 HTTP 后才返回，再反序结算。检查调用顺序、原操作、来源与工具配对。另跑必须从首个检索结果取得 URL 的两轮调用。 |
| 同键并行多付，跨人串结果，或取消丢失原回执 | 并发同键完整结果应两条工具回执、一条辅助模型结算。不同条件、凭据或 Profile 不合并。部分、超大、缓存不可用、等待者取消、持有者取消均按原调用处理。REST 同题仍为两条独立请求。以实际外呼和预算核对，不能累计缓存返回的原 token 作为新费用。 |
| 失败被当正文、未知结果被重发、重启后重买 | 原有 429、断连、取消、空正文、错误来源、公开地址与跨跳检查继续通过。复核已付 Bridge 用量、跨轮来源、工作接续和原投递，不把订阅模型费用或 REST 成本当零。 |
| 只改路由不能提早得到包含证据的回答 | 沿管理入口配置真实后端组合，用固定回复与本地 HTTP 记录模型次数、工具并集、读页请求、来源锚点、回答及 Social 确认。保留脱敏 JSON 和 JUnit。实网同题、真实答案和成本另列，模拟数据不能证明线上加速。 |
