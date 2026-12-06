# App 聊天

用户在 Yuki Desktop（或任何个人设备客户端）的 App 私聊里发一条消息，Yuki 经统一主 Agent 处理后，用 `send` 回复到同一会话；客户端从事件页和 SSE 看到这条回复，也能按原 `request_id` 查询这次请求的结果。

## Sub-features

- `chat-send`：`POST /client/v1/messages` 接纳消息，返回内部 `event_id`、`conversation_id`，`replay=false`。
- `chat-reply`：同一会话出现 `direction=outbound`、`author_kind=yuki` 的回复事件，正文就是 Main 调用 `send` 的文本。
- `chat-prompt`：用户原文进入了实际的模型请求（stub 请求体里有该 nonce）。
- `chat-request-lookup`：`GET /client/v1/requests/{request_id}` 返回 `found=true`、`turn.state=ended`、`result_event_ids` 含回复事件。
- `chat-replay`：用同一 `request_id` 和同一正文再发一次，返回原 `event_id`，`replay=true`，不产生新的一轮。
- `chat-conflict`：用同一 `request_id` 但不同正文，返回 `request_conflict`。
- `chat-stream`：`GET /client/v1/stream` 推送 `sync`、`conversation`、`activity` 帧。
- `chat-ledger`：`chat_events` 中有入站与出站两行，`social_operation_receipts` 中有一行 `send_message`，`status=succeeded`。

## How to get to it (user POV)

- Desktop 主窗口的聊天输入框，回车发送（底层就是 `POST /client/v1/messages`）。
- 任何持有设备 token 的客户端直接调用 `POST /client/v1/messages`。
- 回复出现在主会话的消息列表中（底层是 `GET /client/v1/conversations/{conversation_id}/events` 与 `GET /client/v1/stream`）。

## Driving it with verify-yuki

Preconditions:

- `$VY doctor` 全部 `ok`。
- 设备主会话来自 `$VY state conversation_id`。

- **发送并等待回复（chat-send、chat-reply、chat-prompt、chat-request-lookup）。** 发一条普通消息：`$VY send "你好，今天过得怎么样？"`。退出码为 0。输出的 `reply_text` 是 `verify-yuki stub reply verify-<hex>`，其中 nonce 与 `text` 末尾括号里的相同；`model_requests_with_nonce` 非空。`chat/NNN-send.json` 里的 `request_lookup.data` 有 `"found": true`、`"turn": {"state": "ended", "outcome": "chat"}`，`result_event_ids` 等于 `[reply_event_id]`。
- **幂等重放（chat-replay）。** 用上一步输出的 `request_id` 和 `text` 原样重发：`$VY http POST /client/v1/messages --data '{"request_id": "<request_id>", "text": "<text>"}' --name replay`。状态码 200，`data.event_id` 等于原 `inbound_event_id`，`data.replay` 为 `true`。再执行 `$VY model-log`，模型请求数没有增加。
- **冲突（chat-conflict）。** 用同一 `request_id`、不同正文：`$VY http POST /client/v1/messages --data '{"request_id": "<request_id>", "text": "另一段文字"}' --name conflict`。状态码 409，`problem.code` 为 `request_conflict`。
- **实时流（chat-stream）。** 录制流的同时发一条消息：`$VY sse --seconds 6 & sleep 1; $VY send "SSE 期间的消息"; wait`。`sse/NNN-stream.txt` 依次有 `event: sync`、`event: conversation`（`latest_event_id` 增加）和 `event: activity`（`"evidence": "executing"`）。
- **账本副作用（chat-ledger）。** `$VY db "SELECT id, direction, author_kind, content FROM chat_events ORDER BY id" --name chat-events`：每一轮都有一行 `inbound/person`（含 nonce 的原文）和一行 `outbound/yuki`（回复文本）。`$VY db "SELECT action, status, target_kind FROM social_operation_receipts" --name social-receipts`：每次回复对应一行 `send_message|succeeded|person`。
- **证明。** `chat/NNN-send.json`、`http/NNN-replay.json`、`db/NNN-chat-events.json`，以及 `model-stub/requests/NNNN.json`（cleanup 后在证据目录中）。请求体里的 `messages` 有一条 user 消息，形如 `#1>你好，今天过得怎么样？ (verify-<hex>)`。

## Gotchas

- 事件里 Yuki 回复的 `sender_display_name` 是 `"Agent"`，不是角色名，不要拿它断言。角色名请看 `GET /client/v1/character`。
- stub 的最终回答 `已完成。` 不会投递，用户只看到 `send` 的文本。不要等一条 `已完成。` 事件。
- `send` 是按 nonce 匹配回复的。不要用 `$VY http POST /client/v1/messages` 发普通消息来代替：那样没有 nonce，stub 回复的是不带 nonce 的 `verify-yuki stub reply`。
- 同一会话中，较早的消息也会出现在后续请求的历史里；stub 只认最新的 nonce。
- 回复由服务器侧的 Main 异步生成，`POST /messages` 只等入账就返回。读事件之前先等（`send` 已经替你轮询了）。
