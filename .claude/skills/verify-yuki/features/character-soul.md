# 角色与 SOUL

任何有效设备都能读取角色的公开资料（名称、简介、头像）。只有当前为超管的 Person 才能读写唯一的人格文件 SOUL。保存使用文件 hash 做 CAS，保存后的下一次合法激活就用新人格装配提示。

## Sub-features

- `character-read`：`GET /client/v1/character` 返回 `display_name`（种子为 `Yuki`）、`revision`、`avatar_revision`。
- `soul-forbidden`：非超管的设备 `GET /client/v1/character/soul` 返回 403 `forbidden`。
- `soul-read`：超管设备读到 `file_name: SOUL.md`、`content`、`revision`（`sha256:…`）与 `active_revision`。
- `soul-save`：`PUT /client/v1/character/soul {request_id, expected_revision, content}` 原子替换文件，返回新的 `revision` 与 `active_revision`。
- `soul-stale`：`expected_revision` 过期时返回 409 `version_conflict`，文件保持不变。
- `soul-applied`：保存后下一次 Main 请求的 system 消息中带有新 SOUL 正文。

## How to get to it (user POV)

- Desktop 的角色页（名称、头像）与 SOUL 编辑器（只有超管能看到可编辑状态）。
- 先由 operator 授予超管：`yuki admin person superuser grant <PersonID> --revision <当前 revision>`。
- operator 也可以用 `yuki admin character soul show`、`yuki admin character soul set --file <path>` 读写 SOUL（本地图未覆盖，见 Gotchas）。

## Driving it with verify-yuki

Preconditions:

- `$VY doctor` 全部 `ok`。种子 Person `Verify Owner` 不是超管。
- SOUL 文件为 `$VERIFY_YUKI_RUN/character/SOUL.md`，内容为 `你是 {{name}}，说话简短清楚。`。

- **读取角色（character-read）。** `$VY http GET /client/v1/character --name character`：`data.display_name` 为 `Yuki`，`data.revision` 为 `1`。
- **非超管被拒（soul-forbidden）。** `$VY http GET /client/v1/character/soul --name soul-forbidden`：状态码 403，`problem.code` 为 `forbidden`。
- **授予超管。** `P=$($VY state person_id)`，先 `$VY yuki admin person show $P` 记下 `revision`（种子为 `1`），再执行 `$VY yuki admin person superuser grant $P --revision 1`。stdout 中 `success` 为 `true`，`revision` 为 `2`。`$VY http GET /client/v1/me --get data.is_superuser` 输出 `true`。
- **读取 SOUL（soul-read）。** `REV=$($VY http GET /client/v1/character/soul --get data.revision)`。退出码 0；`http/NNN-call.json` 中 `content` 为种子正文，`writable` 为 `true`。
- **保存（soul-save）。** `$VY http PUT /client/v1/character/soul --data "{\"request_id\": \"$(uuidgen | tr A-Z a-z)\", \"expected_revision\": \"$REV\", \"content\": \"你是 {{name}}，验证用人格。\\n\"}" --name soul-save`：状态码 200，`data.revision` 等于 `data.active_revision`，且不等于 `$REV`。`cat "$VERIFY_YUKI_RUN/character/SOUL.md"` 输出 `你是 {{name}}，验证用人格。`。
- **过期版本（soul-stale）。** 用旧的 `$REV` 再保存一次：`$VY http PUT /client/v1/character/soul --data "{\"request_id\": \"$(uuidgen | tr A-Z a-z)\", \"expected_revision\": \"$REV\", \"content\": \"不应写入\\n\"}" --name soul-stale`。状态码 409，`problem.code` 为 `version_conflict`，`SOUL.md` 仍是上一步保存的内容。
- **新人格生效（soul-applied）。** `$VY send "新人格生效了吗"`，然后执行 `grep -l "验证用人格" "$VERIFY_YUKI_RUN"/model-stub/requests/*.json`：至少列出这一轮的请求文件，其 system 消息以 `【角色身份】\n当前角色的名称是 Yuki。\n\n【SOUL】\n你是 Yuki，验证用人格。` 开头（`{{name}}` 已展开）。
- **证明。** `http/NNN-soul-forbidden.json`、`cli/NNN-admin-person-superuser.json`、`http/NNN-soul-save.json`、`http/NNN-soul-stale.json`、`chat/NNN-send.json`，以及证据目录中 `model-stub/requests/` 里带新 SOUL 的请求体。

## Gotchas

- 超管资格直接属于 Person：`yuki admin person superuser grant` 需要当前 `revision`，过期会被拒。先 `person show` 再 grant。
- `{{name}}` 只在装配提示时展开；文件里保留原样。断言文件时用原文，断言提示时用展开后的文字。
- 之前已经付费的请求不会被改写。只有保存之后的新一轮才用新 SOUL；不要在旧的请求体里找它。
- 本地图没有覆盖 `yuki admin character soul set|show` 和 `POST /client/v1/character/soul/reload`。走这些入口时，要单独记录证据。
- 头像写入（`PUT /client/v1/character/avatar`）需要上传 1024×1024 PNG 并带上 SHA-256，未纳入种子配方。
