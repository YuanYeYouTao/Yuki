# Yuki 验证地图

这个目录是 Yuki 用户可见行为的验证来源，维护中。驱动前先读本索引，再把对应功能文件当作配方使用。所有命令都在仓库根目录执行，`$VY` 指 `.claude/skills/verify-yuki/scripts/verify-yuki`。

## 基线前置条件

- 用 `$VY launch` 起一个新实例，并照抄执行它打印的 `export VERIFY_YUKI_RUN=…`。
- 实例只绑 `127.0.0.1:<空闲端口>`，SQLite 位于 `$VERIFY_YUKI_RUN/data/yuki.db`。它与常驻部署（Docker Compose，端口 8080）、与其他运行都互不共享。
- 种子数据：角色 `Yuki`（SOUL 为 `你是 {{name}}，说话简短清楚。`）；一个 Person `Verify Owner`（**不是**超管）；它的一台已配对聊天设备 `verify-yuki device`；以及这个设备的 App 主会话。
- 所有模型用途都走 loopback stub，按 SKILL.md“模型 stub 的脚本”回应。
- `$VY doctor` 必须全部为 `ok`。
- 不驱动不是本次 `launch` 启动的实例。

## 驱动约定

- 每个配方都从基线状态开始，除非它的前置条件另有说明。
- 设备视角一律用 `$VY http …` / `$VY send …`（自动带设备 Bearer），operator 视角用 `$VY yuki admin …`。不要直接用 curl 拼 token。
- 命令照字面执行，引号里的文本、路径和参数不要改。
- 写端点的 `request_id` 用 `$(uuidgen | tr A-Z a-z)` 生成新值；要验证幂等重放时，复用同一个值。
- 需要上一步结果时，用 `--get data.<字段>` 或 `$VY state <key>` 取值，不要手抄 ID。
- 改动了的数据（SOUL、超管、设备）只存在于本次运行目录，`cleanup` 会随运行目录一起删掉，无需单独复原。

## 证明与跳过的报告

- 同时记录用户动作和结果状态，不能只留最终画面。
- HTTP 证明 = `http/NNN-*.json`（请求 + 状态码 + body）；CLI 证明 = `cli/NNN-*.json`（命令、stdout、stderr、退出码）。
- 有写入的功能，还要有一个只读的第二视角：再读一次 API，或 `$VY db` 查表，或读回文件，或查看下一次模型请求体。
- 每个证据都要写明功能 ID 和所走的入口。
- 走不通的入口：写出尝试的命令和缺的前置条件。
- 不要把跳过的入口报告成“经另一入口已验证”。

## 功能文件契约

每个功能文件以 H1 标题开头，接一段话描述用户可见行为，然后按顺序恰好有四个 H2：

1. `Sub-features`：短 ID，每个行为一行。
2. `How to get to it (user POV)`：列出所有用户入口。
3. `Driving it with verify-yuki`：以 `Preconditions:` 开头，用带标签的条目把每个用户动作对应到确切命令和可观察结果。
4. `Gotchas`：会浪费时间或让验证失效的坑。

地图里不写实现细节，只写用户路径、稳定句柄、所需状态、命令和可观察证明。

## 功能

- [App 聊天](./app-chat.md)：发消息、Yuki 的回复、原请求查询、幂等重放与冲突、SSE 实时更新、账本副作用。
- [Work 任务](./work.md)：私聊中接纳 Work、步骤投影、结果投递、Work 目录（补充输入与取消尚未证明）。
- [设备配对](./device-pairing.md)：operator 签发配对码、设备兑换、自助签发新码、一次性码、撤销与删除。
- [角色与 SOUL](./character-soul.md)：读取角色资料；超管读写 SOUL（CAS）；下一轮提示使用新 SOUL。
- [Operator CLI](./operator-cli.md)：`yuki admin` 的健康、Person、角色和执行追溯，错误凭据，以及 `/livez`、`/healthz`。

2026-12-06：以上配方都在 `b4d04bf9` 上逐条跑过。App 聊天是一次完整的 launch → doctor → 驱动 → cleanup 证明；其余四个是在另一次运行中逐条核对的命令与结果。
