---
name: verify-yuki
description: "Launch an isolated local Yuki (real `yuki init-db` + `yuki-bot`, own port, own SQLite, loopback model stub) and drive it the way Yuki Desktop does over the personal-device HTTP API `/client/v1` plus the `yuki admin` operator CLI, capturing evidence under test-results/verify-yuki/. Use it to prove a chat, Work, pairing, character/SOUL or operator-CLI change in the running app, not only in pytest."
---

# verify-yuki

用这个 skill 在本机起一个**与生产完全隔离**的真实 Yuki 实例，像用户一样驱动它，并留下可复查的证据。

## 选定的界面

- **主界面：个人设备 API `/client/v1`**（`src/yuki/client_api/`，Yuki Desktop 走的就是它）。配对、发消息、读事件、SSE、Work、角色与 SOUL 都是纯 HTTP，本机无需任何平台账号即可完整驱动。
- **辅助界面：`yuki admin …` operator CLI**（`src/yuki/admin_api/cli.py`）。它经 `/admin/v1` 管理运行中的 Bot，用来创建 Person、签发配对码、授予超管。
- 未覆盖的界面：QQ（SnowLuma/OneBot，需要真实 QQ 账号）、Telegram/飞书网关（需要平台凭据）、ACP 适配器（`yuki acp`，stdio）、本机 Connector（`/agents/v1`，见 `packages/yuki-agent-connector`）。这些不能用本 skill 证明；不要拿 `/client/v1` 的结果冒充它们已验证。

## 安全边界（先读）

- 常驻部署跑在 Docker Compose 的 `bot` 服务里（默认宿主端口 `127.0.0.1:8080`，见 `docker-compose.yml`）。**本 skill 从不调用 docker，不碰 8080，不读写仓库或部署目录里的任何 `.env`、`data/` 或数据库。**
- 每次 `launch` 新建 `${VERIFY_YUKI_RUN_ROOT:-$TMPDIR}/verify-yuki/<run-id>/`：独立 `.env`、SQLite（`data/yuki.db`）、`character/SOUL.md`、`webui-config/model_profiles.toml`、operator 文件和随机 operator token。Bot 只绑 `127.0.0.1:<空闲端口>`。多次 launch 可以并存。
- 实例进程只拿白名单环境变量（`PATH`、`HOME`、`LANG` 等），不继承你 shell 里的 `DATABASE_URL`、`ONEBOT_ACCESS_TOKEN`、代理或模型密钥。
- **模型调用不花钱**：所有模型用途都路由到 `scripts/stub_model.py`，一个只监听 loopback 的 OpenAI Chat Completions stub。它只替换付费的 Provider 边界；Yuki 的提示装配、Chat Completions 方言、工具执行、Social 投递和 SQLite 写入都是真的。本 skill 没有真实模型模式，需要真实模型时请另行明确选择，不要改 stub 去连真实 Provider。
- 只停自己启动的进程：`cleanup` 按 `state.json` 里记录的 pid 停止，并先核对该 pid 的命令行仍是本次的 `yuki-bot` / `stub_model.py`。绝不按进程名 kill。

## Helpers

两个可执行脚本，都在 `.claude/skills/verify-yuki/scripts/`：

| 脚本 | 作用 |
| --- | --- |
| `verify-yuki` | 唯一入口：`launch`、`doctor`、`http`、`send`、`sse`、`yuki`、`db`、`state`、`model-log`、`cleanup`、`runs`。只用系统 `python3`（≥3.9）标准库，实例本身用仓库 `.venv`。 |
| `stub_model.py` | 由 `launch` 启动的模型 stub，你不需要手动运行。它按脚本回应 Main（见下文“模型 stub 的脚本”），并把每个请求体存进 `<run>/model-stub/requests/NNNN.json`，索引在 `requests.jsonl`；不记录请求头。 |

下文命令都假设在仓库根目录执行，并设了别名：

```bash
VY=.claude/skills/verify-yuki/scripts/verify-yuki
$VY --help            # 子命令一览
$VY http --help       # 任一子命令的参数
```

## Launch

```bash
$VY launch            # 约 15 秒；首次还会跑 uv sync 并构建 Vec1 扩展
```

它依次做（任何一步失败都会退出非零，并指向日志）：

1. `uv sync --all-extras --managed-python`（仓库根目录；`--skip-sync` 可跳过）。
2. 建立运行目录，并把仓库的 `alembic.ini` 与 `migrations/` 软链进去。这是**验证脚手架**，模仿 Docker 镜像 `/app` 的布局，让 `yuki` 只读本次运行的 `.env`；`cleanup` 时随运行目录一起删除。
3. 启动模型 stub，写 `model_profiles.toml`（provider `openai`、protocol `chat_completions`、`base_url=http://127.0.0.1:<stub>/v1`），写 `config/control-operators.toml`。
4. `yuki init-db --character-name Yuki`：在空库上跑完整 Alembic 迁移链到 head，并初始化角色。
5. 启动 `.venv/bin/yuki-bot`（真实 NoneBot2 + FastAPI 入口 `src/yuki/main.py`），日志写到 `<run>/logs/bot.log`。
6. **就绪判定**：轮询 `GET /healthz`，直到 `status == "ok"`，并确认监听端口属于 Bot 的 pid。
7. **种子数据**（与安装器、Desktop 走同一条路）：`yuki admin person create --display-name "Verify Owner"`，然后 `yuki admin client pair --person <id>` 签发配对码，再 `POST /client/v1/pair` 兑换成设备 token（存 `<run>/secrets.json`，权限 0600，不打印），最后 `GET /client/v1/home` 取主会话。

成功时最后一行是：

```
ready. export VERIFY_YUKI_RUN=/…/verify-yuki/20261206-010203-abc123
```

**照抄执行这行 export**。之后所有子命令都靠 `VERIFY_YUKI_RUN` 或 `--run DIR` 找到这次运行；没有“最近一次”的隐式默认，免得两个并发的 agent 驱动到彼此的实例。launch 打印的 JSON 里有 `base_url`、`version`、`person_id`、`device_id`、`conversation_id`、`stub_url`，也可以随时用 `$VY state <key>` 读取。

Teardown 见下文 Cleanup。launch 中途失败也要跑 `$VY cleanup --run <打印的运行目录>`：已启动的进程都已记入 `state.json`。

## Doctor

```bash
$VY doctor            # 只读；健康时退出 0，否则 1
```

每一项都必须是 `ok`，任何 `FAIL` 都意味着**不要驱动这个实例**：

- 端口不是 8080，`base_url` 是 `127.0.0.1`，数据库文件在运行目录内；
- `bot`、`stub` 的 pid 还活着，命令行仍是本次启动的程序；监听端口属于 Bot 的 pid；
- `/livez` 返回 `{"status":"alive"}`；`/healthz` 的 `status` 为 `ok`（同时显示 `database`、`database_writer`、`llm_configured`、`main_agent_manifest.tool_count`）；
- 运行中的 `version` 与 launch 时相同；`/client/v1/meta` 返回 200（`api_revision` 15）；设备 token 调 `/client/v1/me` 返回 200，且 `person_id` 与种子一致；
- stub 的 `/health` 正常；
- 仓库 `HEAD` 与 launch 时相同。不同则说明实例跑的是旧代码，要重新 launch 才能验证你的改动。

每次 doctor 的结果都会存进证据目录的 `doctor/`。

## Drive

驱动全部经过 `verify-yuki`，每个动作自动写证据。

| 子命令 | 用途 | 示例 |
| --- | --- | --- |
| `send TEXT [--timeout 60]` | 以已配对设备发 App 消息（`POST /client/v1/messages`），自动附带唯一 nonce `verify-<hex>`，轮询 `GET /client/v1/conversations/{id}/events?after=<入站事件>`，直到出现含该 nonce 的 `direction=outbound` 事件；再查 `GET /client/v1/requests/{request_id}`，并找出提示里带有该 nonce 的模型请求 | `$VY send "你好，今天过得怎么样？"` |
| `http METHOD PATH [--data JSON] [--anon] [--get a.b] [--name label]` | 以设备 Bearer 调任意 `/client/v1` 端点（`--anon` 表示不带凭据）；`--get` 只打印 body 中的一个字段，便于链式调用 | `$VY http GET /client/v1/home --get data.main.conversation_id` |
| `sse [--seconds 5] [--active-works]` | 录制 `GET /client/v1/stream` N 秒 | `$VY sse --seconds 6 & $VY send "…"; wait` |
| `yuki ARGS…` | 用本次运行的 `.env` 与 operator token 执行 `yuki` CLI | `$VY yuki admin person show "$($VY state person_id)"` |
| `db SQL [--name label]` | 以只读方式查询本次运行的 SQLite，用来核对副作用 | `$VY db "SELECT id, direction, author_kind, content FROM chat_events ORDER BY id"` |
| `state [KEY]` | 读取运行状态（`person_id`、`device_id`、`conversation_id`、`base_url`…） | `$VY state conversation_id` |
| `model-log` | 打印 stub 的请求索引（每次调用的 `decision`） | `$VY model-log` |

需要新 `request_id` 的写端点，用 `$(uuidgen | tr A-Z a-z)` 生成。

### 模型 stub 的脚本

`stub_model.py` 只回应提供了 `send` 工具的请求（Main），按“本条用户输入之后已发生的工具调用数”逐步走脚本：

- 普通消息：调用 `send`，`{"text": "verify-yuki stub reply <nonce>"}`，然后给出最终回答 `已完成。`。最终回答不会投递，用户只看到 `send` 的内容。
- 带 nonce 的那一行同时含 `verify-work`：依次 `manage_task` start（goal `verify-yuki work <nonce>`）、`send`、`manage_task` finish（result `verify-yuki work done <nonce>`），最后给出最终回答。
- 没有 `send` 工具的请求（记忆提取等后台用途）一律返回 `{}`，不会写入编造的事实。

要证明别的工具链路，就扩展 `decide()` 的脚本，并在对应 feature 文件里写明触发词。不要改 Yuki 源码去迁就 stub。

### 功能地图

逐功能的驱动配方在 [`features/README.md`](features/README.md)。先读它的基线和约定，再按功能文件操作。地图是维护中的验证来源：一个功能列出多个入口时，只走了其中一个不算完整证明。

## Evidence

证据目录是 **`<repo>/test-results/verify-yuki/<run-id>/`**（`/test-results/` 已在 `.gitignore`），`cleanup` 后仍然保留：

| 路径 | 内容 |
| --- | --- |
| `transcript.jsonl` | 每个 helper 动作的时间线：动作、状态码、证据文件 |
| `init-db.json` | `yuki init-db` 的命令、退出码、stdout/stderr（完整迁移链） |
| `cli/NNN-*.json` | 每条 `yuki` CLI 的命令、退出码、stdout、stderr |
| `http/NNN-<label>.json` | 请求（方法、路径、body）和响应（状态码、body）；`token` 字段已脱敏 |
| `chat/NNN-send.json` | `send` 的完整证明：发送文本与回执、Yuki 的回复事件、入站之后的事件页、原请求查询、带有该 nonce 的模型请求 |
| `sse/NNN-stream.txt` | 原样录下的 SSE 帧 |
| `db/NNN-<label>.json` | 只读 SQL 与结果行 |
| `doctor/NNN-doctor.json` | 每次 doctor 的检查结果 |
| `model-stub/requests.jsonl`、`model-stub/requests/NNNN.json` | 模型 stub 收到的每个请求体及其决策（cleanup 时复制过来） |
| `logs/bot.log`、`logs/stub.log`、`logs/uv-sync.log` | 进程日志（cleanup 时复制过来） |
| `state.json`、`cleanup.json` | 运行元数据（不含任何密钥）和清理结果 |

证明标准：

- 走真实用户路径：`/client/v1` 与 `yuki admin`。不要直接调内部服务，不要用测试专用端点（本实例也没有 `/__test/*`）。
- 既要记录动作，也要记录结果状态。`send` 的证据同时包含发送、回复事件和模型请求，不能只截最后一屏。
- 核对副作用：用 `$VY db` 查 `chat_events`、`social_operation_receipts`、`runtime_works` 等表；改文件的功能（如 SOUL）要读回磁盘上的文件，或看下一次模型请求体。
- mock 只在 Provider 边界：模型 stub 是唯一替身。stub 的请求体就是 Yuki 实际发出的 HTTP payload，可以用来证明提示里带了什么。
- 报告时写明功能 ID、入口和证据路径。走不通的入口要写出尝试的命令和缺的前置条件，不要拿别的入口顶替。

## Cleanup

```bash
$VY cleanup           # 用 VERIFY_YUKI_RUN；或 --run DIR
$VY runs              # 列出所有运行目录与 bot 是否仍在运行，找遗留实例
```

`cleanup` 依次做：先对本次记录的 pid 发 SIGTERM（Bot 等 25 秒，stub 等 5 秒，超时才 SIGKILL）；pid 已被别的程序占用时不动它。然后把 `logs/`、`model-stub/`、`state.json` 复制进证据目录，确认端口已释放，最后删除运行目录（含 SQLite、`secrets.json` 和脚手架软链；`--keep-run-dir` 可保留，用于事后排查）。它打印 `cleanup.json` 和证据文件清单，`port_released` 应为 `true`。

每次失败的尝试之后也要跑 cleanup，再重新 launch，避免遗留进程和端口。

## 已知局限

- 不经过 Docker 镜像：`scripts/start.sh` 的 `setpriv` 降权、`/app` 卷布局、healthcheck 和容器网络不在验证范围内。本 skill 运行的是同一套 `yuki init-db` / `yuki-bot` 入口，但用的是 checkout 的 `.venv`。
- 本机没有持久环境 Manager：启动日志里的 `sandbox_completion_receive_failed category=RuntimeError` 是预期内的。`computer`、`run_command` 等工具与 `/client/v1/computer*` 端点不能用本 skill 证明。
- SELF 反思、Dream、embedding、ASR、视觉、联网搜索、语义参与和插件在 `.env` 中关闭；记忆提取仍会运行，但 stub 只回 `{}`，不会产生事实。要验证这些功能，需要另行配置并扩展 stub。
