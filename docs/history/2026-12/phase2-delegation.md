# 第二阶段 · 从首次派单到补充、额度和恢复

2026-12-31，基线 `8c43348a`。对照[共同约束](../../architecture/development-contract.md)、[委派控制](../../architecture/persistent-subagents.md#外部委派的运行控制和交还)、[插话归属](../../architecture/main-agent-runtime.md#直接请求与插话归属)、[等待条件](../../architecture/main-agent-runtime.md#等待条件与唤醒)与[共享合同](../../architecture/client-api.md#授权他人使用我的-agent)。

## 现场与待证问题

- [#1030](https://github.com/YuanYeYouTao/Yuki/issues/1030) 两次首次委派遭拒，约 9、11 秒后通过。原记录没给出拒绝分支。对照首次请求、具体查询、执行处候选和交回状态，能否在归属明确时直接完成同批登记派发。
- [#1021](https://github.com/YuanYeYouTao/Yuki/issues/1021) 群聊沿用已有配置的使用场景没进首份简报，随后有运行中补话被拒。核对来源、实际简报、补充、输出的差距，不能从测试条数或接手后的最后一次成功推出交付范围。沿 [#974](https://github.com/YuanYeYouTao/Yuki/issues/974)、[#975](https://github.com/YuanYeYouTao/Yuki/issues/975)、[#874](https://github.com/YuanYeYouTao/Yuki/issues/874) 的原操作核对设备是否已回答、接受、合入当前轮或仍未决。
- [#1029](https://github.com/YuanYeYouTao/Yuki/issues/1029) 真实搜索已经限定本人，目录已经分为本人和共享。核对原委派的引用类型及其与目录、机主设置、可用能力的一致性。原操作已回传的失败类型与新发起的订阅查询各有独立来源和权限。
- [#1028](https://github.com/YuanYeYouTao/Yuki/issues/1028) 已确认等 A，实际登记时间早于 A 无时区提示中的日期，接近 B 的估计。记录等待实参与落库、首个唤醒请求、用户更改、实际执行。现场未证明调度器改写时间或自动切换。

## 先行失败场景

1. 无候选却多买一轮，查过目录等同选定目标，存在可续接候选却误挂最近一项，查询后候选变化仍沿旧资料派发。明确新目标同批登记导致两份 Work，交回旧任务后第二次派发，重启重置原预算、重复原委派。
2. 把原始消息或私有说明自动外发，丢失明确提交的 context、acceptance、files。只验证了私聊的成果遮住群聊要求，用户后补或撤销要求被历史笔记覆盖。停止、接手或迟到结果改写原父项、结果修订或确认范围。
3. 仅能排队、仅能定向、两者皆有、均无、观察、断线、刚好结束、声明变化。派发前未写入与已提交待答混淆，设备拒绝与已接纳、仍排队与已并入、原轮结果与追加操作结果混淆。重放登记二次输入，追加失联即换动作，撤销后透露新内容。
4. 同时持有同名本人和共享实例，只有共享，撤销共享，本人实例离线、未声明和确实可查询。混用引用类型、选择另一台设备、把不存在或离线推为额度耗尽，泄漏机主实例或设备标识。
5. 两执行器不同恢复时间，只有无时区提示，重建调度后提前复查仍不可用。用户先改口或取消、用户输入与到点相邻，首份请求看不到更新、重复执行、误当作恢复回执，自动换执行器或重跑。

## 复审一 · 决策归属与反例

复用 Work 的内部事件、当前要求、委派简报和执行证据。简报只送 Yuki 选择的内容。原场景未写入时不自动展开用户资料，测试只验证能查明差距。用 [#863](https://github.com/YuanYeYouTao/Yuki/issues/863) 的过期笔记和 [#892](https://github.com/YuanYeYouTao/Yuki/issues/892) 的单项成功但组合未证作反例。交接、复查或更改目标由 Yuki 决定，不扩展为必写表格、强制复审、兜底重试或新门槛。

## 复审二 · 契约、最小改动与成本

初次派单和补话均异步发送，核对原工具结果、设备回执与时间线。已有回执字段不足才补投影，保留旧端缺失值。按当前授权区分本人实例和借用引用，不扩大权限，不改变共享目录与查不到时的语义。只对照已保存的等待条件及原消息，时间由脚本显式提交，保留没有时区的原提示。保持固定工具合同，不添加时间推断、候选扫描、分支计时器或新的权限表。

使用临时库、协议 5 模拟设备和脚本模型，先跑原有案例和新增 E2E，对照脱敏事实再决定改动。计时仅为本地观测，不估算线上收益。不得从脚本判断真实模型的自主选择概率。

## 改前与改后

新增 14 项中改前 7 项失败，改后 14 项通过。对应委派、共享、恢复与可观测性回归共 120 项通过，含这 14 项。既有首次归属、交接和重放案例也已另跑。

| 议题 | 可复核事实 | 处理 |
| --- | --- | --- |
| #1030 与 #1023 的连查对照 | 三组首轮均已有原 Work、用户要求和可续接标记。实例目录能查运行中的子项，普通任务列表能查父项和原要求，按父项和单项再查子执行。重复读相同未变详情得到相同结果 | 归属未定分支给出候选，派发 0 次。明确新事项同批登记，或前一次查询后原目标结束，均只派发 1 次。保留原合同。线上五次查询缺少逐次参数，不能据此认定为重复操作 |
| #1021 | 已提交的资料、验收和文件均进了原生要求，没有自动带出隐私说明。重建后，首份父请求同时包含群聊要求和仅私聊通过的结果。原会话可补验。另有 6 组补话未收到答复时均为 unknown，实际答复中的接纳、定向和合入信息没进时间线摘要 | 复用初始派发 submitted，按操作投影真实回执与内部执行引用。保留已排队、已并入、定向成功、明确拒绝、未知、断线后补投各自的事实，各组都只送一次。没有自动给简报补内容 |
| #1029 | 实际搜索结果已有本人及实例 ID 说明。借用方的操作卡仍显示机主私有标签、设备和额度查询能力。按授权浏览会话还带出了机主的实例 ID | 共享卡用授权名和引用，剔除仅机主可用的额度查询。会话浏览沿用授权引用。两个同名本人实例、只有共享、已撤销、离线及未声明均保留各自结果，没有把授权号改投其他设备。本人原生查询另由 Codex 连接器案例验证 |
| #1028 | 显式提交的带时区复查点与持久条件一致。重建后同一 Work 仍见原选择与两端估计。定时复查时 A 仍报告失败。改口、取消样本由原会话来信先命中，重复到点无第二次执行 | 仅脚本明确切换时给 B 派单。提前查询与用户撤销均无新派单。保留等待机制，不从原生无时区提示推导时刻 |

## 终审与复跑

添加的字段来自原命令、操作回执和同一次查询已经连接的授权行。共享授权撤销后不新增回执详情。没有新消息、附加模型请求、调度扫描、连接器升级或迁移。旧未决历史按原 ID 查看，不重新执行。已有模型请求保持原样。

在 Bash 或 Zsh 执行。首条写出 `test-results/phase2-delegation/` 下 14 份脱敏 JSON。查看 `owner-undecided.json`、`addition-merged.json`、`request-and-partial-evidence.json`、`limits.json` 和 `recheck-is-not-execution-switch.json` 可分别复核视图差异、追加落点、范围差距、授权与唤醒。使用脚本模型和本地协议端，未转发真实对话。

```sh
export NO_PROXY=127.0.0.1,localhost,::1
.venv/bin/python -m pytest -q tests/integration/test_delegation_decisions_e2e.py
.venv/bin/python -m pytest -q tests/integration/test_{delegation_result_review_e2e,shared_local_agent_e2e,external_agent_delegation,delegation_owner_e2e,delegation_ownership_e2e,delegation_progress_e2e,external_agent_observability_e2e,delegation_failure_facts_e2e,codex_connector_delegation_e2e}.py
.venv/bin/python -m pytest -q tests/integration/test_{first_delegation_registers_e2e,unread_subtask_result_e2e}.py -k 'first_delegation or successor_results'
```
