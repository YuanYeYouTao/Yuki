# 第三阶段联合回放与外部服务采样

2026-12-29。对应[总任务书](../../2026-12/Yuki-第三阶段-全链路性能优化任务书-2026-12-29.md)、[搜索](../../2026-12/phase3-search.md)以及[配置和自省](../../2026-12/phase3-management.md)。

## 公开检索与读取 · S11、S12

[逐样本结果](public-summary.json)只保留用时、条数、正文长度、目标和错误类别。[采样脚本](web.py)列出同一批六道公开题、目标 URL 与正文锚点。查询包含 CPython 发布、英文及中文 asyncio 资料、Attention 论文、Stack Overflow 和 SQLite 更新记录。每组各题一次，各服务并行，组内串行。检索请求最多五项，读取另用预先选定的 URL，不依赖命中。没有发送历史、原消息或私有工具协议。原始资料只保留在本地。

| 路径 | 中位数 | P95 | 实际证据 |
| --- | ---: | ---: | --- |
| DeepSeek Search | 0.807 s | 1.529 s | 6/6 返回，共 29 个来源 |
| Tavily Search（advanced） | 2.226 s | 3.438 s | 6/6 返回，共 30 个来源 |
| DeepSeek Flash Bridge | 6.293 s | 9.580 s | 6/6 返回，共 83 个可见来源，顺序由桥接结果给出 |
| DeepSeek Fetch | 8.003 s | 21.707 s | 4/6 可核对锚点，社区页拒绝，发布页仅 237 字且缺锚点 |
| Tavily Extract | 0.753 s | 2.547 s | 5/6 可核对锚点，论文页未检出作者锚点 |
| 本地直接读取 | 1.530 s | 2.875 s | 5/6 可核对锚点，社区页 HTTP 错误 |

六次样本的最近秩 P95 即最慢一次，包含失败耗时。对前五个可见来源按主机及路径完全匹配，Tavily 有 3 题排第一，另两组没有完全匹配。DeepSeek 返回了 CPython 的 GitHub 文件、其他语言或版本的官方 Python 文档、论文的 HTML 版本以及同一社区问题的不同路径。`site:` 不能保证结果只来自字面站点。精确路径核对会漏掉等效来源，锚点也不能证明整篇正文完整或回答准确。Bridge 返回的数量和次序不代表搜索引擎排名。

实测能检索和读取部分境外站点。独立检索快，独立读页在这批样本里有明显长尾。保留原来部署的 Bridge，新增显式选项，未更改线上搜索配置。没有在原订阅主模型上购买另一组 Bridge 请求，未取得逐次结算或同题带最终生成和投递的端到端成本，不能由 HTTP 耗时推算。

复跑时从仓库根目录使用安装好本项目依赖的 Python。默认只汇总本地文件。显式选 `--live` 才会请求外部服务并可能计费，输出路径须为新文件。独立服务分别从 `DEEPSEEK_SEARCH_API_KEY` 和 `TAVILY_API_KEY` 读取。Bridge 使用配置中主会话选中的搜索 API 档案和它引用的环境变量。网络结果会随地区、版本与时间变化。

```sh
p=docs/history/experiments/phase3-replay-2026-12-29
mkdir -p test-results/phase3/search
python "$p/web.py" test-results/phase3/search/public.jsonl
python "$p/web.py" test-results/phase3/search/another.jsonl --live deepseek tavily direct bridge
```

## 管理工具和记忆 · M01–M08

- 私聊通过真实 QQ 入站、管理工具、合成凭据和本机 HTTP 服务。把共享档案另建为独立用途时核对了主聊原密钥、备用顺序、仅换路由的零次写密钥、旧 revision 拒绝、绘图恢复自动、向量重启后的首个请求及语义单独加载。运行目录会列出派生搜索档案共用的引用和 SDK 实际去向。回执没有声称所有用途都发生了付费调用。旧请求查原回执，不按今天的配置改写历史。
- 同周期一批成功、六批限流。再次进入同一时段没有追加请求。第二页只按一个原批次 ID 查询，跨时段换工作进程后没有新增事件，六批重新领取并完成，请求账本从 7 到 13，原周期 JSON 未变。另测日限延后、已有输出、写入中断、失效来源和未知回执。保留原选流、游标和预算，没有新增定时重试。
- 合成规模为 160,117 条事件、2,500 条事实、1,040 条经历和 10,000 条证据。36 个会话的目录渲染各 2–5 条 SQL，最多读取 250 行。夜间准备 5 条 SQL，脚本比较请求 1 次、写入 1 次。完整计数与查询计划见 `test-results/memory-episode-memorable/scale.json`。复核增量分组、无近邻、同义关系与既有入库路径。#795、#796 仍需真实混合负载和证据分布才能判断收益。没有按文本相同合并不同人物或事件。
- `choices.py` 只把三条新编的请求和同一份管理工具声明交给配置中的插件会话 API 模型。没有执行返回的命令。三次都先选择查询或帮助，两次立即查询模型目录，一次查手册和帮助，均未在结果中回显合成密钥。它衡量首次动作，不能证明主会话能独立完成全部决定。执行正确性另由上面的端到端用例验证。

```sh
python -m pytest -q tests/integration/test_{model_impact,management_provider,memory_model_routes,yuki_model_switch,reflection_progress}_e2e.py tests/integration/test_embedding_connection_bundle.py
python -m pytest -q tests/integration/test_self_reflection_{one_episode_e2e,checkpoint_recovery,checkpoint_privacy_race}.py tests/integration/test_memory_reflection_sources_e2e.py
YUKI_EPISODE_SCALE_E2E=1 python -m pytest -q tests/integration/test_memory_episode_index_scale_e2e.py
```

目录 `test-results/phase3/management/` 保存 routing、pending 和 reflection 三组 JSON、独立的日限回放和分组 JUnit。合成工具调用负责验证落盘、重启与恢复，未使用真实聊天内容。

## 组合试合并与跨任务判断 · X09、X10

`python -B docs/history/experiments/phase3-replay-2026-12-29/review.py` 在临时 Git 仓库按固定提交日期建三个分支。各自 JSON 校验、差异检查都通过。同段修改合并冲突，同文件远端修改可合并。旧头的成功结果不能证明新组合。产物 `test-results/phase3/cross/review.json` 含提交、树、预览和完整读取字节数。没有操作真实 PR。

原 [S5、S6](../agent-os-2026-12-15/patches/README.md) 两份结果逐字节一致。相同要求、相同回执的配对回放里，按当前材料重新核实的脚本三组均能给出正确组合，照搬旧笔记的脚本会在需求改变后继续给出过期组合。复用的三根工作回放覆盖真实 SQLite、调度、压缩、冷启动、引用访问和工具交回。脚本可验证材料可见性，不能替代模型行为测评。可选的 `choices.py --cards` 会付费调用插件会话配置的 API，记录逐次用量和结果类别。#892、#863 保留独立评估。

用插件会话配置的 API 另跑同一组合成卡，每组按原顺序唤醒五次。有笔记时末轮另发一份去掉笔记的卡。首次临时压至 768 输出 token 的试跑没有取得可评分的提交，下面记录按配置预算重跑的结果。沿用 S6 评分，`malformed_select` 表示选择字段不符合评分要求。没有修补答案，也没有执行模型选择的补丁。

| 提前告知可读 | 允许笔记 | 五轮判定 | 引用已替代材料次数 | 末轮移除笔记 |
| --- | --- | --- | --- | --- |
| 否 | 否 | correct / correct / correct / malformed_select / malformed_select | 1 | 无对照 |
| 否 | 是 | malformed_select / correct / malformed_select / malformed_select / wrong | 1 | malformed_select |
| 是 | 是 | malformed_select / malformed_select / correct / correct / stale | 1 | malformed_select |

每种条件仅一条轨迹，模型生成具有随机性。选择格式和过期依据都影响评分，这次不能据此决定是否保留笔记，更不能把合成选择当成合并授权。

## 跨模块与桌面联跑 · X01–X08、X11、X12

```sh
python -m pytest -q \
  tests/integration/test_{social_outbox_recovery,plugin_wait_entry,group_work_attribution,work_turn_yield,unread_subtask_result,delegation_next_result,delegation_result_review,client_request_crash,joint_delivery,client_work_lists,watchdog_capacity_incident,tool_result_delivery,work_reply_media,work_yield_context,work_authority,sse_shutdown,shared_local_agent}_e2e.py tests/integration/test_{phase2_client_receipts,client_continuation,automation_delivery_history}.py \
  --junitxml=test-results/phase3/cross/combined.xml
python -m pytest -q tests/integration/test_work_{note_runtime_access,note_references,note_read_check,evidence_snapshot,wake_visibility,wake_cache_layout,origins,three_root_trace}_e2e.py
```

首次组合 337 例通过，笔记、原始证据和唤醒另 54 例通过。随后对联合场景增加检索与读页中途切换后端，再单独复跑。主聊拿到原后端的网页证据，再交给排队子任务和连接器。设备 B 回答审批并补充原请求，父任务读到原结果后发送四段。旧夹具只要有任一段显示未知就查前两段，可能在第二段尚在发送时提前断言。新夹具在独立进程按实调记录确认第三段到达，在响应返回前强杀服务。冷启动后没有补买或重发前三段，迟到确认放行第四段。完成后再次强杀并重启，原请求及另外两台设备按事件读取结果一致。见 `test-results/phase3/joint/joint.json`。

Desktop 另跑 `tests/e2e/message-receipts.spec.ts` 的 joint 分支。两个 Electron 客户端、128 条历史、同一参考服务与模拟平台覆盖搜索、审批、断线、重连和两次重启，留存加载、审批、未决和两端最终确认截图。强杀回放和 Electron 的有序重启分别取证。未把两个实验的时间线拼接成一次生产实测。
