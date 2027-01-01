# 现行架构

改代码先读[共同约束](development-contract.md)，按[架构原语](development-contract.md#架构原语)确定事实归谁写，再选下表的模块。查旧决定和复验步骤去[历史索引](../history/README.md)。模块描述跟随当前检出的源码。发布版和生产环境另核对应提交与运行记录。

| 排查的问题 | 先查 | 再查 |
| --- | --- | --- |
| “继续”为什么多出一个任务 | [接纳与插话](main-agent-runtime.md#直接请求与插话归属) | [等待条件](main-agent-runtime.md#等待条件与唤醒) |
| 新消息为什么还在等 | [会话锁](main-agent-runtime.md#会话锁与抢占) | [调度顺序](main-agent-runtime.md#根-work-选择顺序) |
| 唤醒后首请求为什么变了 | [根 Work 的恢复点](main-agent-runtime.md#根工作唤醒与精确恢复) | [公共与私有覆盖范围](conversation-compact.md#原件与两种覆盖范围) · [真实用量](model-providers.md#用量与-http-请求口径) |
| 记忆已写入，为什么提示里没有 | [事实写入](memory-v2.md#事实写入) · [从经历沉淀](memory-v2.md#从经历沉淀) · [检索](memory-v2.md#检索与使用) | [常驻记忆段](memory-v2.md#常驻记忆段) · [经历目录](memory-v2.md#经历目录) |
| 同一请求为什么多次扣预算 | [传输重试](model-providers.md#传输超时与断连) · [备用链](model-providers.md#显式备用链) | [根预算](main-agent-runtime.md#根预算与实际计量) · [执行过程](execution-trace.md) |
| Agent 结束了，用户收到了吗 | [外部委派](main-agent-runtime.md#外部-agent-委派) · [结算](main-agent-runtime.md#结束决定与结算) | [显式发送](provider-output-boundary.md) · [原操作回执](chat-history.md#范围与页) |

## 模块索引

| 现行文档 | 范围 |
| --- | --- |
| [开发约束](development-contract.md) | 原语、跨模块关系、删除优先、事务和验证原则 |
| [Canonical runtime](canonical-runtime.md) | Yuki、Person、Space、Presence、Conversation 与网关 |
| [平台适配与升级](platform-adapters.md) | 公共领域、原生传输、新平台入口与既有数据迁移 |
| [飞书与 Lark 接入](../operations/feishu.zh-CN.md) | 企业自建应用、长连接、群消息权限与媒体 |
| [个人客户端 API](client-api.md) | 设备身份、消息、Work 接续、SSE、文件与参考客户端 |
| [主 Agent](main-agent-runtime.md) | 统一循环、Work 控制、恢复、预算和交付 |
| [Tool Kernel](tool-kernel.md) | 固定完整清单、目录与执行授权 |
| [模型供应商与协议](model-providers.md) | 显式 Profile、结构化模式、思考、方言和私有续跑状态 |
| [Provider 输出](provider-output-boundary.md) | 思考、正文、真实工具调用与显式发送 |
| [持久工作者](persistent-subagents.md) | 子任务生命周期、Main 完整能力、真实来源恢复与根预算 |
| [工具结果](tool-results.md) | 结果预算、共享 artifact、媒体和证据 |
| [聊天记录读取](chat-history.md) | 共享 ID 页、字面搜索、原回执锚点与离线索引升级 |
| [会话 Compact](conversation-compact.md) | 独立整理触发值、Profile 硬容量、公共检查点、私有执行尾部与已付恢复 |
| [聊天媒体](chat-media-workspace.md) | 附件索引、缓存、工作区提升与发送 |
| [画图](drawing.md) | `draw`、画图供应商、付费一次与结果不明、保存与发送 |
| [Memory](memory-v2.md) | 独立事实、证据、读取和写入权限 |
| 记忆专题 | [检索](memory-v2-retrieval.md) · [向量索引](memory-v2-embedding.md) · [失效](memory-v2-lifecycle.md) · [来源审计](memory-v2-quality.md) · [第三方事实](memory-v2-third-party-facts.md) |
| [技能](skills.md) | 教学来源、版本、目录发布与导入导出 |
| [记忆变更](memory-change.md) | 按 fact ID 的日常修改和原回执 |
| [Self Reflection](self-reflection.md) | 本批新证据创建SELF、工具回执、周期预算与原批次恢复 |
| [语义参与宿主](semantic-participation.md) | 普通持续接话、SELF 自主行动、Jev 与真实反馈 |
| [自主参与模型](autonomous-participation-model.md) | 连续状态、回执与机会参数 |
| [管理控制面](control-plane-foundation.md) | 管理主体、装配、原回执与领域服务 |
| [管理 API](admin-api.md) | Bearer operator、管理 CLI、原回执与领域服务 |
| [执行过程](execution-trace.md) | 实际模型请求、工具、消息与投递的限期查询 |
| [插件架构](../plugin-development/architecture.md) | Host、SDK 与隔离插件会话 |
| [持久环境](../operations/persistent-environment.zh-CN.md) | 工作区、终端、Manager 与交付 |
| [桌面电脑与有头环境](../operations/desktop-computer.zh-CN.md) | 可选有头镜像、VNC、控制租约与本机原生 Agent |
| [本机连接器](../operations/local-agent-connector.zh-CN.md) | 电脑连接器、Codex/Claude/ACP 委派与权限范围 |
| [独立原生搜索](../deepseek-search-bridge.md) | 独立搜索连接、三种原生协议、网页提取与升级 |

## 功能手册

Yuki 用来回答“你会什么、你怎么运转”的页面随 `yuki` 包发布，在 [`src/yuki/handbook/pages/`](../../src/yuki/handbook/pages/)，由 [`yuki.handbook`](../../src/yuki/handbook/__init__.py) 读取。一页一个主题，分功能页和架构页，写法和核对规则见[手册的 E2E](../../tests/integration/test_handbook_e2e.py)。

- 新增或改名工具、`/ai` 命令、配置类别、自带插件，或往上面的模块索引加一行，要在同一个 PR 里改到对应页面，并往[问法清单](../../tests/fixtures/handbook_questions.json)补两句日常问法，否则 CI 失败。
- 页面里的名字都从运行中的注册表核对。只写功能本身，不写版本、当前模型、告警等实时状态，也不写任何部署或个人数据。
- 手册讲结论和原因，完整合同仍在本目录。

## 放置规则

- 跨模块语义只在[共同约束](development-contract.md)定义。默认值、接口和可观察行为由所属模块维护，变更时直接更新原文。
- 任务书、调研、评审和验收写入 `docs/history/YYYY-MM/`。实验和配套证据按组归档，在[历史索引](../history/README.md)登记。旧方案不覆盖现行合同。

## 版本与升级

数据库版本查[迁移链](../../migrations/versions/)，Plugin API 查[SDK 定义](../../src/yuki_plugin_sdk/api.py)，个人 API 查[客户端协议](../../src/yuki/client_api/version.py)。工具声明查[工具清单](tool-kernel.md#声明与目录)。

本版见 [4.2.3 发布说明与全部 PR](../releases/v4.2.3.md) 和 [升级指南](../upgrade-4.2.3.md)。上一版见 [4.2.2 发布说明](../releases/v4.2.2.md) 和 [4.2.2 升级指南](../upgrade-4.2.2.md)。两套完整评测见 [benchmark 报告](../benchmarks/2026-10-20-yuki-flash-1017/README.md)，更早的发行见 [4.2.1](../releases/v4.2.1.md)、[4.2.0](../releases/v4.2.0.md)、[4.1.0](../releases/v4.1.0.md)、[4.0.2](../releases/v4.0.2.md) 与 [3.9.0](../releases/v3.9.0.md)。
