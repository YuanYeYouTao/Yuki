# 设备配对

operator 为一个 Person 签发一次性配对码，新设备用它换取自己的设备 token；已配对的设备也可以为本人签发新码，或撤销、删除自己的其他设备。

## Sub-features

- `pair-operator-code`：`yuki admin client pair --person <id>` 返回一次性码（`purpose=chat`，24 小时有效）。
- `pair-redeem`：`POST /client/v1/pair {code, device_label}`（不带凭据）返回 `device_id` 和 `token`。
- `pair-one-time`：同一个码第二次兑换时返回 401 `unauthenticated`。
- `pair-self-code`：设备 `POST /client/v1/link-codes {request_id}` 为本人签发新码（十分钟有效）。
- `pair-me`：`GET /client/v1/me` 列出本人的所有设备（`label`、`purpose`、`revoked_at`）。
- `pair-revoke`：`DELETE /client/v1/devices/{id}` 撤销设备，返回 `revoked=true`，`client_devices.revoked_at` 被写入。
- `pair-delete`：`POST /client/v1/devices/{id}/delete {request_id}` 删除已撤销的设备记录；对未撤销的设备返回 `precondition_failed`。

## How to get to it (user POV)

- 安装器或 `deploy/pair.sh` 调用 `yuki admin client pair --person <PersonID>`；Desktop 粘贴配对码或打开 `yuki://pair?...`。
- Desktop 设置里的“设备”页面：签发新码、撤销、删除（底层是 `/client/v1/link-codes`、`/client/v1/devices/{id}`）。
- QQ/Telegram 私聊发送 `/ai link`（本 skill 无法驱动，见 Gotchas）。

## Driving it with verify-yuki

Preconditions:

- `$VY doctor` 全部 `ok`。launch 已用 operator 码配对了 `verify-yuki device`。

- **operator 签码（pair-operator-code）。** `$VY yuki admin client pair --person "$($VY state person_id)"`。退出码 0，stdout 中 `purpose` 为 `chat`，`expires_at` 约在 24 小时后，`replay` 为 `false`。
- **设备自助签码（pair-self-code）。** `CODE=$($VY http POST /client/v1/link-codes --data "{\"request_id\": \"$(uuidgen | tr A-Z a-z)\"}" --get data.code)`。退出码 0；对应的 `http/NNN-call.json` 中 `expires_at` 约在十分钟后。
- **兑换（pair-redeem）。** `$VY http POST /client/v1/pair --anon --data "{\"code\": \"$CODE\", \"device_label\": \"verify-yuki second device\"}" --name pair-second`。状态码 200，有 `data.device_id`，`data.token` 在证据中显示为 `<redacted>`。
- **一次性（pair-one-time）。** 用同一个码再兑换一次：`$VY http POST /client/v1/pair --anon --data "{\"code\": \"$CODE\", \"device_label\": \"reuse\"}" --name pair-reuse`。状态码 401，`problem.code` 为 `unauthenticated`。
- **设备列表（pair-me）。** `$VY http GET /client/v1/me --name me`：`data.devices` 有 `verify-yuki device` 和 `verify-yuki second device`，二者的 `revoked_at` 都是 `null`。
- **撤销（pair-revoke）。** `D=$($VY http GET /client/v1/me --get data.devices.1.device_id)`，然后 `$VY http DELETE /client/v1/devices/$D --name revoke`：`data.revoked` 为 `true`。再执行 `$VY db "SELECT label, revoked_at FROM client_devices ORDER BY created_at" --name devices`：第二台设备的 `revoked_at` 非空。
- **删除（pair-delete）。** 撤销之前先试一次：`$VY http POST /client/v1/devices/$D/delete --data "{\"request_id\": \"$(uuidgen | tr A-Z a-z)\"}" --name delete-unrevoked`，应返回 409 `precondition_failed`。撤销之后再执行一次（`--name delete-device`）：状态码 200。随后 `$VY http GET /client/v1/me --get data.devices` 只剩 `verify-yuki device`，`client_devices` 中也没有这一行了。
- **证明。** `cli/NNN-admin-client-pair.json`、`http/NNN-pair-second.json`、`http/NNN-pair-reuse.json`、`http/NNN-revoke.json`、`db/NNN-devices.json`。

## Gotchas

- 配对码明文只在签发响应里出现一次，库里只存哈希。证据中的码在本次运行结束后作废，但仍不要把证据目录贴到公开的地方。
- `/client/v1/pair` 必须不带 Authorization，所以要加 `--anon`；带了设备 token 会被拒绝。
- 删除只针对已撤销的聊天设备；先撤销再删除。Connector 设备（`purpose=connector`）不能删除。
- `/ai link` 要经过 QQ/Telegram 网关的私聊，本地无法驱动。不要把 `/client/v1/link-codes` 的结果报告成 `/ai link` 已验证。
- 撤销设备之后，`$VY http`/`$VY send` 仍然用 launch 时那台设备的 token。不要撤销 `data.devices.0`（`verify-yuki device`），否则之后的每个配方都会返回 401。
- helper 只用 launch 时那台设备的 token；第二台设备的 token 在证据中已脱敏。所以“被撤销的 token 返回 401”这一项无法用本 skill 驱动，不要报告为已验证。
