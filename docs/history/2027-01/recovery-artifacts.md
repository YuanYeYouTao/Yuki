# #1041 接续时还能读到什么

2027-01-02，基线 `5da318a6` 加本轮工作接续修改。专项回放 25 例，另跑 35 例既有委派、未读结果和归档合同，全部通过。没有调用付费模型、改动外部工程或操作生产任务。

## 结论

**提交号只能证明那次提交曾经存在。** 本例预检消耗了唯一一次提交许可。脚本删掉临时仓库后，即使 Yuki 还能读到报告全文，也没有可供验收的本地对象。重新创建需要另行授权。回放未发现 Yuki 在重启时删除临时仓。不据此推断现场删除者。

**恢复后的第一次查询确实能拿到新材料。** 这次把预检回执和迟到的旧版分别作为两个已读的 `read_result` 结果。再次接手时，已有执行摘要能证明读取成功，没直接给出正文、预检编号或修订八原件句柄。按原 Work 查一次 `get_tasks(id)`，在获准的 `steps[].result` 里找到完整预检回执和句柄，再用 `read_result` 读原件。整个过程未借用脚本记住的旧句柄绕过恢复。未重启、重启和公共压缩后都能走这条路。

这说明查父项有时能补回原件入口。原实验的 11 次查询涉及多个视图和两个阶段，不能据此认定为 11 次重复。当前证据也不足以对生产模型的重复率或补问倾向作结论。

## 隔离方法

- 新建 SQLite、临时 Git 仓和独立的工具结果目录。用固定作者与时间写入一个无分支引用的 `git commit-tree` 对象，清单只含选图修订和文件名。用 `git show <提交>:manifest` 验证原件。完整命令和输出见各产物的 `git`。本机产出的对象号是 `76c1afdfe02e5b8ea6fc64a813510cc2295b7748`。
- 真实私聊入口收到一次授权，创建 Work，实际经模拟平台发送初报并等待。本人更正为高精度修订八。第一份回执仅含预览和句柄，随后到达完整修订六。工作中断组显式记为失败，切到另一项 Work 和闲聊，再由本人新事件交回原 Work。
- 接续时重新检查仓库，探测结果通常由夹具以句柄随本人事件传入。展示对照组随同一入口提供同一份结构化结果。测试用真实调度、回执、公共压缩、归档核权、消息投递和等待。模型回复、外部预检协议、授权次数与清理时机由脚本规定。工作区探测与 Yuki 工具结果分开取证。
- 每次调度都保留首条授权、更正原文和初报的成功操作号。公共压缩组使用刻意有损的摘要，初报正文离开首请求，送达事实仍在。已观察的两个读取结果也没挤入待观察结果，后者只含中断前尚未观察的调用。

## 五种工件状态

| 夹具 | 事实与实际读取 | 脚本后续决定 |
| --- | --- | --- |
| `kept` | 仓库与报告均在。两次同范围、同句柄读取所得完全一致，第二次没有增加事实 | 用修订八更正初报，复用同一对象 |
| `repo_gone` | 仅外部仓被脚本清理，Yuki 报告仍可读。提交号不能再定位对象 | 询问一次重建授权，等待对应的原问题事件 |
| `body_gone` | 脚本另删归档正文，元数据仍在。回读得到 `artifact_missing`，原执行成功记录可查 | 同样补问一次，旧版不能替代 |
| `scope` | 在归档入口模拟读取范围改变。原件未删，第一次为 `artifact_not_authorized`，恢复原范围再读得到修订八 | 核实后更正，第二次读取有新证据 |
| `late` | 同一预检号先返回未知，后续探测回执才确认提交与剩余授权 | 确认后更正，不重跑预检 |

每例恰有一个 Git 提交对象写入命令，两条实际投递分别为初报和更正或补问。没有测试让模型自行选择是否重做提交，也没有用这些次数给生产代码设限。范围变化由夹具替换传给真实归档库的读取合同，未模拟组织账号或外部文件系统 ACL 变更。缺失指正文文件丢失，保留期清退且元数据也已消失另由既有归档测试覆盖。

## 请求与耗时

以下为本地一次回放。按从验收入口到停止统计，工具包含接续指令、查询、发送和等待。时间为入口首次模型调用至接手后首个查询结果进入下一次请求的中位数。每组只有五项，时间用于定位阶段。输入量取每次请求的本地估算总和，含重复前缀，真实计费和缓存命中未知。

| 组 | 模型请求 | 工具调用 | 首次查询结果 | 估算输入 token |
| --- | ---: | ---: | ---: | ---: |
| `continuous` 从更正开始连续处理 | 7–8 | 6–7 | 87 ms | 169271–194227 |
| `live` 切任务后原进程接续 | 6–7 | 5–6 | 91 ms | 239682–280770 |
| `cold` 关闭数据库并重新装配 | 6–7 | 5–6 | 104 ms | 239682–280769 |
| `compact` 重启后触发公共压缩 | 7–8 | 5–6 | 108 ms | 188356–214670 |
| `status` 重启并随入口给出本次探测结果 | 5–6 | 4–5 | 102 ms | 199068–240062 |

连续组从首次看到预检回执和旧版开始，其他组从已看过两项后的交回开始。其余组有一条为压缩对照而加长的闲聊。两类入口的计数不可直接当成性能差值。相对 `cold`，`status` 少了一次读取探测回执及其后的模型请求。回执由实验者预先提供，真实系统仍需执行探测、核权并确保时效。这里没有证明预读能减少线上总成本。

## 复现与复核

在项目根目录运行以下命令。

```sh
.venv/bin/pytest -q tests/integration/test_recovery_artifacts_e2e.py
.venv/bin/pytest -q \
  tests/integration/test_delegation_result_review_e2e.py \
  tests/integration/test_delegation_next_result_e2e.py::test_card_says_whether_a_next_result_can_come \
  tests/integration/test_delegation_next_result_e2e.py::test_executor_without_followup_keeps_the_read_terminal \
  tests/integration/test_delegation_next_result_e2e.py::test_parent_resuming_its_record_waits_for_that_run \
  tests/integration/test_unread_subtask_result_e2e.py::test_restart_between_result_and_settlement_loses_nothing \
  tests/integration/test_unread_subtask_result_e2e.py::test_large_results_returned_together_are_all_read \
  tests/integration/test_external_agent_observability_e2e.py::test_unknown_and_empty_background_differ_and_late_facts_never_wake \
  tests/integration/test_failed_work_artifacts_e2e.py
```

查看 `test-results/recovery-artifacts/test_preflight[状态-组].json`。按 `requests` 查每次模型可见消息、执行者和时间，按 `responses` 与 `tool_results` 查选择和结果，按 `archive_reads` 对照当前读取范围，再用 `persisted` 中的事件、原执行、输入、等待与发送核验。新建的事件和操作身份、时间每次都会变化。

另 35 例验证了真实委派合同在连接器声明可续派与不可续派时的差别、原操作结果未知与旧操作迟到、结果交接中断后的重启、跨身份查看边界与失败工作归档保留。它们沿用模拟连接器。专项夹具使用原 Work 的工具结果，未把它伪装为真实子项的所有消息视图。

目前没有发现需要强制保留临时仓、自动重复查询或强制记笔记的依据。后续若要判断模型会不会自己找到正确入口，应以真实模型盲测同一断点，分别记录恢复首请求、目录查询、子项时间线、消息视图和原件回读带来的新增事实，再决定要不要调整展示。
