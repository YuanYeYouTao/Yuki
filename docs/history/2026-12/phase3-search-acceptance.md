# 第三阶段搜索专项回放记录

2026-12-29 · [任务书与原基线](phase3-search.md) · [现行配置和回退方法](../../deepseek-search-bridge.md) · [联合回放与真实采样](../experiments/phase3-replay-2026-12-29/README.md)

保留现有搜索选择。管理员可单独给主聊天选择 DeepSeek 独立 Search / Fetch，或继续用模型搜索和本地读页。实测搜索返回快，但同组六个指定网址只有四个能通过 Fetch 找到预定正文锚点，且读页尾部延迟较高。搜索、读取和最终回答需要分别比较。

## 可重放的范围

[管理至外部请求的回放](../../../tests/integration/test_external_search_e2e.py)先记录旧实现的失败，再改实现。QQ 入站、工具、管理 HTTP 与配置重载走应用实际入口。脚本模型给出可复现的工具选择，外部 HTTP 在序列化后由本地夹具记录并应答。目录 `test-results/phase3/search/` 下的本地文件只用合成输入，公开实测原始记录另行保管。

| 场景 | 证据与结果 |
| --- | --- |
| S01 路由 | `sdk.json`、`env-default.json`、`env-inline.json` 核对插件 SDK、主聊和插件会话的接收方。SDK 直调不继承调用方。任务选 native 时不能借 SDK 搜索。没有搜索段时使用专用环境变量。已有段的未设引用保持空。旧模式、关闭、模型默认、协议冲突由配置和连接回归核对。 |
| S02 私聊 | `management.json` 和管理回放核本人授权、错误目标拒绝、输入行引用、独立密钥、共用连接、首备和未选用途。原命令 search 仍指 Tavily。不会按聊天模型名称转交密钥。 |
| S03 恢复 | `wake-hot.json`、`wake-restart.json`、`wake-edited.json`、`wake-removed.json` 从 A 的等待点切至 B。新根走 B，旧 Work 保留原模型链时仍请求 A 的 Messages，原档案已改或删除时按实际恢复的 B 派发。`management.json` 验证恢复原选择。 |
| S04 来源 | `actual-payloads.json`、`errors.json` 与 `tavily.json` 覆盖空、错类型、坏 URL、重复、缺日期或标题、混合失败、摘要与正文。保留首次出现顺序，合并缺项。单次按 URL 归并，不补抓。 |
| S05 条件 | 真实序列化核对结果数、含起点排终点到 UTC+8 同日、相对周、时间偏移。日期约束保留待核标识，DeepSeek 只搜新闻在派发前明确拒绝。 |
| S06 读取 | 历史 URL 单独读取，只发目标网址。拒绝本机地址、空正文、404 与逐项失败，直读代理沿原回归。登录态及动态站点是否有有效正文仍依站点而定。 |
| S07 插件和长结果 | `sdk.json` 与插件权限、搜索和读取分离、引用形状、工具回执回放核对两种独立授权、来源去重、正文及原件。未把摘要填成抓到的正文。 |
| S08 并发 | `parallel.json` 让第一项必须等第二项进入 HTTP 才返回，核对两项的查询和结果配对。现有 Bridge 和直读缓存分离，REST 未新增缓存。未由这个并发样本推算整体吞吐。 |
| S09 请求结果 | `errors.json` 核对 401、403、429、503、取消和发送后超时。仅未建立连接或限流拒绝可按现有次数重试。联合回放核对中断前的搜索与读取回执。没有为外部 REST 生成模型用量。 |
| S10 跨端 | `setup.json`、`admin.json`、手册回归、Electron 设置与订阅页。主聊天协议保持不变。首次新建搜索段保留部署别名。凭据分开保存，变更待重启。旧 Desktop 只有 Tavily 输入，管理 DeepSeek 要使用配套新版。新端按服务端连接字段显示选项。未运行全系列旧二进制交叉矩阵。 |
| S11 真实搜索 | [逐题结果](../experiments/phase3-replay-2026-12-29/public-summary.json)包含中英文、自由查询与站点限定，DeepSeek、Tavily、Flash Bridge 各六次均返回。前五个可见来源中严格匹配目标主机和路径的题数分别为零、三、零。等效链接可能漏计，Bridge 展示次序不能视为排名。 |
| S12 真实读取 | 同六个预选网址，DeepSeek Fetch、Tavily Extract、直读命中锚点分别为四、五、五。Fetch 发布页有内容未见锚点，社区页被拒。各组中位及 P95 见联合采样。六次样本的 P95 等于最大值，含失败。 |

未取得原订阅主模型同题 Bridge、逐次账单、同题首个有效答复与最终投递的整轮对照。不能据接口耗时判定生产端到端加速比、平均答案成本或应替换哪个默认后端。

## 复跑

后端在项目环境执行。首次扩大回归 282 例通过。补充部署环境创建搜索段后重启的回放后，以下定向组 78 例通过，两组有重叠。Ruff 检查所改 Python 文件，mypy 检查 40 个相关源文件。另有既存的 SQLAlchemy 相互外键排序警告。

```sh
python -m pytest -q tests/integration/{test_external_search_e2e,test_yuki_model_auxiliary_e2e,test_search_connection_mode,test_model_secrets_e2e,test_management_provider_e2e,test_model_impact_e2e,test_handbook_e2e,test_reflection_progress_e2e}.py
python -m pytest -q tests/integration/{test_search_configuration,test_yuki_model_switch_e2e,test_plugin_agent_domain_grants,test_search_citation_shape_e2e,test_web_search_read_separation,test_web_page_proxy,test_tool_surface_prep2_e2e,test_yuki_runtime_settings_e2e,test_yuki_image_model_e2e}.py tests/unit/{test_independent_search_connections,test_web_result_integrity,test_deployment_setup,test_desktop_deployment_setup}.py
```

Desktop 分支提交 `eb23c33` 与 `08be3df`。从 Desktop 目录将 `YUKI_BACKEND_TEST_ROOT` 指向本后端，`YUKI_BACKEND_TEST_PYTHON` 指向安装了依赖的 Python。实际 Electron 两项通过，补充新建段别名后重跑用途页通过。类型检查、定向 ESLint 与构建通过。本地留存 `model-search-deepseek.png`、`model-purposes.json` 和 `chatgpt-plan.json`。

```sh
npm run typecheck
node_modules/.bin/electron-vite build
YUKI_E2E_OUTPUT="$PWD/test-results/search-electron" node_modules/.bin/playwright test tests/e2e/model-purposes.spec.ts tests/e2e/chatgpt-plan.spec.ts -g 'model purposes save|a subscription is signed'
```
