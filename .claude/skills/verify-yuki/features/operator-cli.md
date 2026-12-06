# Operator CLI

部署者用 `yuki admin …` 管理一个正在运行的 Bot：查看健康状态、创建和改名 Person、查看角色、追溯一轮实际的模型请求与工具执行。CLI 经 HTTP 调 `/admin/v1`，凭据是 `YUKI_CONTROL_CREDENTIAL` 中的 operator token。另有不需要凭据的进程探针 `/livez` 和诊断快照 `/healthz`。

## Sub-features

- `cli-health`：`yuki admin health` 列出各组件的 `enabled`、`running`、`healthy`。
- `cli-person-list`：`yuki admin person list` 返回种子 Person `Verify Owner`。
- `cli-person-create`：`yuki admin person create --display-name <名字>` 返回 `success`、`resource_id`、`revision=1`。
- `cli-person-rename`：`yuki admin person rename <id> <新名字>` 修改独立 Person 名称。
- `cli-character`：`yuki admin character show` 返回角色 `Yuki`。
- `cli-trace`：`yuki admin trace event <事件ID>` 追溯这条入站事件触发的实际执行。
- `cli-auth`：凭据错误时 CLI 以非零退出，不产生任何效果。
- `probe-livez`、`probe-healthz`：`GET /livez` 返回 `{"status":"alive"}`；`GET /healthz` 返回不含凭据的快照，其中 `status=ok`。

## How to get to it (user POV)

- 部署机上执行 `docker compose exec bot sh -c 'YUKI_CONTROL_CREDENTIAL="$YUKI_CONTROL_OPERATOR_TOKEN" yuki admin …'`（见 `docs/operations/person-admin-control-plane-upgrade.md`）。本 skill 用 `$VY yuki admin …` 在本次运行上执行同一个 CLI。
- 容器 healthcheck 与监控访问 `/livez`、`/healthz`。

## Driving it with verify-yuki

Preconditions:

- `$VY doctor` 全部 `ok`。operator 的能力集见 `verify-yuki` 中的 `OPERATOR_CAPABILITIES`。

- **健康（cli-health）。** `$VY yuki admin health`：退出码 0，stdout 是 JSON 数组，其中 `"name": "work"` 一项为 `"running": true`。
- **Person 列表（cli-person-list）。** `$VY yuki admin person list`：退出码 0，stdout 中有 `"display_name": "Verify Owner"`。
- **创建与改名（cli-person-create、cli-person-rename）。** `NEW=$($VY yuki admin person create --display-name "CLI Person" | python3 -c "import sys,json;print(json.load(sys.stdin)['resource_id'])")`；再执行 `$VY yuki admin person rename $NEW "CLI Person Renamed"`。之后 `$VY yuki admin person show $NEW` 中 `display_name` 为 `CLI Person Renamed`。
- **角色（cli-character）。** `$VY yuki admin character show`：stdout 中 `display_name` 为 `Yuki`。
- **执行追溯（cli-trace）。** 先产生一轮：`E=$($VY send "追溯这一轮" | python3 -c "import sys,json;print(json.load(sys.stdin)['inbound_event_id'])")`；再执行 `$VY yuki admin trace event $E`。退出码 0，stdout 的 `items[].kind` 依次包含 `chat_processing_start`、`turn_start`、`provider_start`、`provider_response`、`tool_start`、`tool_end`、`turn_end`，每项的 `source_event_id` 都等于 `$E`。
- **错误凭据（cli-auth）。** `YUKI_CONTROL_CREDENTIAL` 由 helper 注入，所以这一项直接调 HTTP：`curl -s -o /dev/null -w '%{http_code}\n' -H 'Authorization: Bearer wrong' "$($VY state base_url)/admin/v1/health"`。输出 `401`。
- **探针（probe-livez、probe-healthz）。** `curl -s "$($VY state base_url)/livez"` 输出 `{"status":"alive"}`；`$VY doctor` 中 `/healthz status ok` 一项为 `ok`。
- **证明。** 每条 `$VY yuki` 命令都有对应的 `cli/NNN-*.json`（命令、stdout、stderr、退出码）；探针的结果在 `doctor/NNN-doctor.json` 中。

## Gotchas

- 管理 CLI 只是 HTTP 客户端。Bot 没有运行时，它报连接错误，不会直接改库。
- `ADMIN_API_URL` 来自本次运行的 `.env`，指向本实例的端口。不要在运行目录之外执行 `yuki admin`：那样会读仓库或你 shell 里的配置，可能连到别的实例。
- 能力是逐项声明的。本 skill 的 operator 没有 `control.config.mutate`、`control.plugin.*`、`identity.person.forget` 等能力，相应命令会返回 403；这是配置所致，不是缺陷。需要时扩充 `OPERATOR_CAPABILITIES`，并重新 launch。
- `yuki model routes`/`yuki model profiles` 读的是本地 `model_profiles.toml`，显示的是 stub 路由，不代表生产配置。
- 本 skill 不覆盖 `yuki admin model apply`、`yuki setup …`、`yuki plugin …`。它们会写配置文件或需要插件目录。
