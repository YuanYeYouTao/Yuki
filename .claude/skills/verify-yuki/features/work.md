# Work 任务

当一条私聊请求需要多步完成时，Yuki 用 `manage_task` 接纳一个 Work，在 Work 中工作（这里是发一条消息），最后用 `manage_task` finish 结束。用户在 Work 目录里看到它的目标、状态、步骤和已投递的结果。

## Sub-features

- `work-admit`：私聊消息触发 `manage_task` start，产生一个 Work，`source.platform=app`。
- `work-result`：Work 内的 `send` 投递到原会话，并列在 Work 的 `results` 中。
- `work-finish`：`manage_task` finish 后 Work 进入 `state=completed`、`reason=completed`。
- `work-steps`：`GET /client/v1/works/{id}/steps` 依次列出 start（`manage_task`，`kind=task`）、`send`（`kind=message`）、finish（`manage_task`，`kind=task`）。
- `work-catalog`：`GET /client/v1/works?group=ended` 列出该 Work；`GET /client/v1/works/{id}` 返回同一份投影。
- `work-input`：`POST /client/v1/works/{id}/inputs` 为运行中或等待中的 Work 追加输入（**尚未用本 skill 证明**，见 Gotchas）。
- `work-cancel`：`POST /client/v1/works/{id}/cancel` 取消活动中的 Work（**尚未用本 skill 证明**，见 Gotchas）。

## How to get to it (user POV)

- 在 App 私聊里提出需要多步完成的请求；Yuki 自己决定是否开 Work（本 skill 用 stub 触发词 `verify-work` 让它开）。
- Desktop 的 Work 卡片与 Work 列表（底层是 `GET /client/v1/home`、`GET /client/v1/works`、`GET /client/v1/works/{id}`、`GET /client/v1/works/{id}/steps`）。
- Work 详情里的补充输入框与取消按钮（底层是 `POST /client/v1/works/{id}/inputs`、`POST /client/v1/works/{id}/cancel`）。

## Driving it with verify-yuki

Preconditions:

- `$VY doctor` 全部 `ok`。
- 模型 stub 是本仓库的 `stub_model.py`：一条带 `verify-work` 的消息会走 start → send → finish 的脚本。

- **接纳并完成（work-admit、work-result、work-finish）。** `$VY send "请开一个任务整理笔记 verify-work"`。退出码 0，`reply_text` 为 `verify-yuki stub reply verify-<hex>`。`$VY model-log` 中恰好依次出现 `decision` 为 `start`、`send`、`finish` 的三次请求（finish 之后 Work 结束，不再请求模型）。
- **Work 目录（work-catalog）。** `$VY http GET "/client/v1/works?group=ended" --name works-ended`：`data.works[0]` 的 `goal` 为 `verify-yuki work verify-<hex>`，`state` 为 `completed`，`reason` 为 `completed`，`step_count` 为 `3`，`budget.models` 为 `3`。用 `W=$($VY http GET "/client/v1/works?group=ended" --get data.works.0.work_id)` 取出 ID，再执行 `$VY http GET /client/v1/works/$W --name work`：`data.results[0].text` 等于上一步的 `reply_text`，`data.results[0].event_id` 等于 `reply_event_id`。
- **步骤（work-steps）。** `$VY http GET /client/v1/works/$W/steps --name work-steps`：`data.steps` 依次为 `manage_task`/`task`、`send`/`message`、`manage_task`/`task`（字段 `tool`/`kind`），`status` 都是 `succeeded`。
- **账本副作用。** `$VY db "SELECT id, state, reason, goal FROM runtime_work" --name runtime-work`：恰好一行，`state` 为 `completed`。
- **证明。** `chat/NNN-send.json`、`http/NNN-works-ended.json`、`http/NNN-work.json`、`http/NNN-work-steps.json`、`db/NNN-runtime-work.json`。

## Gotchas

- stub 在同一条请求链里一口气走完 start → send → finish，Work 没有停在 running 或 waiting，所以 `work-input` 和 `work-cancel` 没有可用的前置状态。要证明它们，得先扩展 `stub_model.py`，让 Work 停在等待（例如调用 `wait` 或 `manage_task` 的 `update`），再按 `docs/architecture/client-api.md` 的“原 Work 的个人访问与补充”驱动。在那之前，要如实报告这两项未验证。
- 普通 `send` 只回复、不开 Work；`GET /client/v1/works?group=active` 为空是正常的。
- Work 完成得很快，`GET /client/v1/home` 默认只列活动 Work。查已完成的 Work 用 `works?group=ended`。
- 步骤的 `label` 是展示文案，可能随版本变化（如“其他”“傳送訊息”），断言请用 `tool` 和 `kind`。
- `admission` 为 `null`：这个 Work 来自 `manage_task` start，不是程序为非 `send` 工具代为接纳的 `host_execution`。
