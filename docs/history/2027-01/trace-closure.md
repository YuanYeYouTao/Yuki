# 会话与长任务回放结案复核

2027-01-01，基线 `c0b286c8`。对照[任务书](../2026-12/trace-followup-plan.md)和前两次合并 [#1031](https://github.com/YuanYeYouTao/Yuki/pull/1031)、[#1032](https://github.com/YuanYeYouTao/Yuki/pull/1032)。生产只读取时间、计数、状态和操作类型。回放使用隔离库、脚本模型与模拟网关。

## 部署时接到新输入 · [#1017](https://github.com/YuanYeYouTao/Yuki/issues/1017)

[原切换实验](../2026-12/phase1-handover.md)覆盖空闲采样后仍有新输入、正常退出、异常退出、回滚、旧连接清理和重连过程中的文字与图片。线上一次切换后，24 个目标读回 246 条历史，3 条命中原回执，243 条被过滤，没有重新派发。另有两项私聊查历史时，网关无法把原账号解析成 UID。对应窗口的内容无法从本次返回核验。

用事件暂停这两项读取，正常私聊在它们解除阻塞前已获回复。两次重连均读取失败后，原断线窗口仍在。放开读取后，漏读的那条才第一次进账，下一次扫描没有再派发。四轮回放条数为 1、1、1、0，共三次模型请求和三次回复。可在 `test-results/onebot-handover/test_failed_peer_history_keeps_gap_without_blocking_others.json` 核对。原平台可读范围、历史页和窗口仍然限制能补到什么，不保证断线期间零丢失。

## 群内补图 · [#1018](https://github.com/YuanYeYouTao/Yuki/issues/1018)

[插图时点对照](group-media-review.md)将模型尚未返回、网关已收到但未确认和已确认分开。原请求提交后的旁听图片能在下一次符合条件的请求中出现。已经派发的答复不会改写，直接结束时没有额外模型调用。脚本不判断图片和原问题是否相关。

## 分段回执 · [#1025](https://github.com/YuanYeYouTao/Yuki/issues/1025)

[原收尾实验](../2026-12/phase1-runtime.md)核对了两种协议下下一次实际模型请求和按原操作号读取的结果。再次对照 QQ 中段和末段的 `ActionFailed` 回执、媒体明确拒绝、发送后超时、晚到结果、并发撤销与重建查询。已确认段保留原事件，确认未知的段不重发，尚未尝试的后续段保持未派发。父操作的中间状态不能替代这些逐段证据。平台应答未知时，收件人是否实际看到仍然未知。

## 首次确认与长尾 · [#1023](https://github.com/YuanYeYouTao/Yuki/issues/1023)

重新从[模型实验](../2026-12/phase2-models.md)各五轮的原产物计算。四连接试连从逐项改为一次批量后，首次确认 P50/P95 从 762.6/783.6 毫秒降到 439.7/473.1 毫秒。管理调用从 5 次降至 2 次，HTTP 请求从 11 次降至 8 次。最慢轮的四项检查并集从 349.8 降至 109.4 毫秒。网页直连和桥接对照均未测出提速。夹具未报告缓存用量，保持未知。并发读取取时间并集，桥接、试连和交付都在外层工具内，不与外层重复相加。

线上一次耗时 81.38 秒的普通回复只调用了一次模型和一次发送。会话锁等待 0.02 毫秒，准备会话 57.58 毫秒。从同一 HTTP 请求开始，68.62 秒收到响应头，69.65 秒出现有效输出，70.15 秒收完。输入 24,024 个 token 中有 23,665 个缓存命中。QQ 发送传输另用 11.02 秒。同期有其他外部连接中断，本地健康请求和网关心跳仍持续到达。随后同群两轮首次确认分别为 4.76、4.65 秒。可以区分本地等待与外部传输，单凭客户端记录无法把耗时进一步归到代理、网络节点或服务商。

多次查询的对照见[委派决策](../2026-12/phase2-delegation.md)。按原委派和任务详情判断每次增加了哪些事实，未取到旧现场的全部参数时不能按次数断言查询重复。保留原模型决定、当前权限、取消信号和预算。

## 复跑

在 Bash 或 Zsh 从仓库根目录执行。各组可独立运行。

```sh
export NO_PROXY=127.0.0.1,localhost,::1 no_proxy=127.0.0.1,localhost,::1
.venv/bin/python -m pytest -q tests/integration/test_{onebot_handover,private_schedule_group_delta}_e2e.py
.venv/bin/python -m pytest -q tests/integration/test_interrupted_completion_e2e.py::test_partial_delivery_visible_to_work tests/integration/test_{send_part_receipts,social_outbox_recovery_e2e}.py
.venv/bin/python -m pytest -q tests/integration/test_{model_handoffs,model_receive}_e2e.py
```

分段证据在 `test-results/interrupted-completion/`、`test-results/tool-result-delivery/` 和 `test-results/phase2/outbox/`。试连和接收计时在 `test-results/phase2-models/` 和 `test-results/turn-latency/model/`。单次重跑只生成当次样本，原五轮分位数按模型实验的基线和步骤对照。
