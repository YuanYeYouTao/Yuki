# 群内补图与发送确认复核

2027-01-01，基线 `c0b286c8`。[#1018](https://github.com/YuanYeYouTao/Yuki/issues/1018) · [原现场](../2026-12/phase1-inbox.md#1018-现场对照) · [观察合同](../../architecture/main-agent-runtime.md) · [回放](../../../tests/integration/test_private_schedule_group_delta_e2e.py)

原名 `during_send` 的样本把图放在模型请求已提交且答复尚未返回时，实际发送仍未派发。`after_send` 已经拿到平台确认。原产物只记录发送计数和交付事件，无法比对平台看到的最终文案。

补回放时先区分三个时点。模型在途收到图片时不能偷改已提交的请求。网关收到发送、确认尚未返回时，图片入账不能触发第二次发送或提前写入已确认事件。原发送结束后补图也不能改写原回执。保留原有继续思考、先图后问、引用、同人换题、其他人、不同话题和失效媒体的对照。

## 实验与结果

在隔离库用真实消息处理器和 Social 写入，模型与 QQ 网关使用脚本。网关已记录群消息时暂扣应答，读原操作，再允许应答返回。由事件控制先后，不以固定延时模拟边界。

| 样本 | 观测顺序 | 模型看到的图片索引 |
| --- | --- | --- |
| `after` | 提交请求、补图、返回查询调用、续轮、派发、确认 | 首次无，续轮有 |
| `during_model` | 提交请求、补图、返回发送调用、派发、确认 | 首次无，没有续轮 |
| `awaiting_confirmation` | 返回发送调用、网关已收到、补图、确认 | 首次无，没有续轮 |
| `after_confirmation` | 返回发送调用、派发、确认、补图 | 首次无，没有续轮 |

四种顺序均只发送一次，原操作确认前为 `executing`，尚无出站事件号。确认后按同一操作号读到 `succeeded` 和最终事件，网关与账本中的样例均为“群消息回复”。补图仅作为旁听入账，没有普通接纳或 Work 输入。此前已入账的图在首个请求可见，引用保留原内部事件号。其他话题及已清退的事件没有进入续轮。

本次只补证据，未改变运行时。已提交请求无法看到稍后入账的图，直接发送后结束的决定也不会因此自动重买请求。图片和前一句是否相关、是否继续查看原图由 Yuki 决定。脚本验证事件顺序与实际交付，不能推断线上模型下次如何选题。

## 复验

```sh
.venv/bin/python -m pytest -q tests/integration/test_private_schedule_group_delta_e2e.py
```

17 项通过，含 10 项群聊对照。产物在 `test-results/private-schedule-group-delta/test_group_question_and_passive_media[样本].json`。用 `observed_at`、`model`、`accepted_at`、`acknowledged_at` 核对插图时点，用 `direct` 和 `passive` 对照实际请求中的内部事件行，用 `pending`、`delivery`、`wire_text` 复核原操作及最终文案。
