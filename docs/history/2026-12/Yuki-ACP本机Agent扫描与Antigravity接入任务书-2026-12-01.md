# ACP 本机 Agent 扫描、Antigravity 接入与 ACP v2 评估任务书（2026-12-01）

> 状态：**第 2 版，方案 A＋C 已合并并装到所有者的 Mac**：后端 #742（`9b6de989`，连接器 0.10.0）、Yuki-Desktop #101（`c0f89dc`）；实施与交付记录见 §13、§14。方案 B 的真实委派验收（D10）未做。服务器代码未改，没有部署 Bot，没有修改配置或生产数据。
> **所有者决定（2026-12-01）**：D1 同意，ACP v2 不做；随后所有者决定实施方案 A＋C（启动参数没有引导，没人知道要填 `acp`）。
> 补充事实：Desktop 的“选择程序”用 Electron `showOpenDialog` 且没有设 `noResolveAliases`，macOS 上选 `/opt/homebrew/bin/agy` 会被解析成带版本号的 `Caskroom/…/.homebrew-command-wrappers/agy`；`brew upgrade` 删掉旧版本目录后实例会失效，需重新选择程序。已在方案 C 中处理（§13）。
> 撰写：Claude Code，模型 Claude Opus 5.5（`claude-opus-5-5`）。
> 本机实测只做了 ACP `initialize` 握手和一次 `session/new` → `session/close`（不发 prompt、不产生模型调用）；外部事实均按 2026-12-01 当天的一手来源核对，来源列在 §1。
> 本任务书是 2026-12-01 的基线；实施合并后，现行合同以[连接器现行合同](../../operations/local-agent-connector.zh-CN.md)为准。

## 0. 结论先行

1. **“Yuki 的 ACP 不是 v2 所以接不了 Antigravity”这一前提不成立。** 连接器现在讲 ACP v1（`protocolVersion: 1`）。ACP v2 在 2026-11-20 才进入 **Preview**，官方说明“可以开始构建，但未冻结”，没有稳定日期（F1）。Antigravity CLI（`agy`）自己的 ACP 服务**只讲 v1**：本机实测提议 1 和 2 时都回 `protocolVersion: 1`，官方文档也写明讲 v1（F4、F5）。所以接入 Antigravity 不需要 v2；升级到 v2 反而必须继续保留 v1 才能接它。
2. **Antigravity 现在已经能按“通用 ACP”手动接入**：程序选 `agy`（Homebrew 是 `/opt/homebrew/bin/agy`，官方脚本安装是 `~/.local/bin/agy`），参数填一项 `acp`。本机实测握手、建会话都成功，会话能力含 `list`、`resume`、`close`、`load`，模式有 `default`（编辑和命令前询问）、`accept-edits`、`auto`、`plan`（F5）。缺的是：没有自动扫描，诊断返回 `diagnostic_not_supported`，也还没有用真实委派验收（尤其是收窄范围在 `agy` 上是否成立，见 §5）。
3. **本轮建议做三件事**（方案 A–C），**ACP v2 本轮不做**（§7 给出影响评估和启动条件，等所有者拍板）：
   - **A. 连接器：ACP 本机 Agent 扫描。** 内置一份常用 ACP Agent 清单（可执行文件名、ACP 启动参数），在 PATH、Homebrew、npm 全局（含 nvm／fnm／volta／mise／asdf／pnpm／bun）、官方安装脚本目录、`.app` 包里查找。查找目录与 Codex、Claude 的现有扫描**合并成一个函数**，Codex、Claude 也因此能在 nvm 等目录被找到。`discover --driver acp` 返回带启动参数的候选。另补一个只握手的 ACP 诊断，以及 SDK 1.0.0 → 1.1.0。
   - **B. Antigravity 真实验收。** 预计不需要专门代码。用真实 `agy` 跑无范围、收窄范围、完全范围三种委派，以及改向、交还和续接，核实 `default` 模式下用户自己的允许规则会不会越过询问。
   - **C. Desktop：ACP 也显示“查找本机 Agent”。** 选中候选后自动填入名称和参数，参数仍可编辑；ACP 实例可以做“握手检查”。
4. **服务器（Bot）不改**：服务器对驱动无感，连接器↔服务器协议版本仍是 5。改动只在连接器（源码升到 0.10.0）和 Yuki-Desktop。

## 1. 事实与来源

| # | 事实 | 来源 |
| --- | --- | --- |
| F1 | ACP v2 的 Draft 于 2026-07-20 发布，2026-11-20 转为 Preview（“ready to build on and is not frozen”），schema 标签 `schema-v2.0.0-beta.4`，没有稳定日期。 | <https://agentclientprotocol.com/announcements/acp-v2-preview>、<https://agentclientprotocol.com/rfds/v2/overview> |
| F2 | 版本协商：v1 由 Client 提议最高版本，Agent 回自己支持的最高版本，Client 不支持就应断开；v2 下 Agent 选不超过提议值的最高版本，都不支持时返回 `-32022`，Client 可以在发出其他请求前改用更低版本重新 `initialize`。官方说法是“v1 Client 看不出区别”，加入 v2 不意味着放弃 v1。 | <https://agentclientprotocol.com/protocol/initialization>、<https://agentclientprotocol.com/protocol/v2/initialization> |
| F3 | Python SDK `agent-client-protocol`：1.0.0（2026-11-09，v1 schema 1.23.0）；**1.1.0 是最新稳定版**（2026-11-26，v1 schema 1.35.0）；1.2.0rc1（2026-11-30）改用 v2 beta.4。1.0.0 和 1.1.0 都是 `acp.PROTOCOL_VERSION = 1`，v2 在 `acp.experimental.v2`。双栈路由器 `AgentProtocolRouter` 只有 **Agent 侧**有，Client 侧没有，v1 和 v2 要各写一套 Client。1.0 → 1.1 的破坏性变更只涉及不稳定特性（MCP-over-ACP、NES、`PlanUpdateFile`）。 | <https://pypi.org/pypi/agent-client-protocol/json>、<https://github.com/agentclientprotocol/python-sdk/releases>、<https://agentclientprotocol.github.io/python-sdk/experimental-v2/> |
| F4 | Antigravity CLI 的 ACP 入口是 `agy acp`（stdio JSON-RPC），文档写明讲 ACP v1，自称“Antigravity ACP Server”。没有缓存凭据时请求失败，返回 `-32000 Authentication required`，可以用 `agy acp --login` 在终端登录。安装方式：macOS／Linux 官方脚本装到 `~/.local/bin/agy`（可用 `--dir` 改），Windows 装到 `%LOCALAPPDATA%\agy\bin`，Homebrew cask `antigravity-cli` 在 `$HOMEBREW_PREFIX/bin/agy` 放一个包装脚本。配置目录是 `~/.gemini/antigravity-cli/`。ACP 自 CLI 1.5.0（2026-11-04）起提供（二手来源）。 | <https://antigravity.google/docs/cli/acp/>、<https://antigravity.google/docs/getting-started> |
| F5 | **本机实测**（agy 1.5.14，Homebrew cask）：<br>① `/opt/homebrew/bin/agy` 是 bash 包装脚本，内容是 `AGY_CLI_DISABLE_AUTO_UPDATE=true exec "/opt/homebrew/Caskroom/antigravity-cli/<版本>/antigravity" "$@"`，**真实路径里带版本号**。<br>② `initialize` 提议 1 或 2 都回 `protocolVersion: 1`。<br>③ `agentCapabilities`：`loadSession`；`sessionCapabilities` 有 `resume`、`close`、`load`、`list`、`additionalDirectories`；`auth.logout`；`_meta.antigravity.systemPrompt.append`。<br>④ `authMethods` 有四项（Google 个人、Gemini Enterprise、Gemini API key、Agent Platform）。<br>⑤ `session/new` 成功，返回 `modes`（`default`、`accept-edits`、`auto`、`plan`）、`models`、`configOptions`，之后 `session/close` 成功。 | 本机探针，脚本见 §9.4 |
| F6 | Antigravity 桌面应用（cask `antigravity`，`/Applications/Antigravity.app`）不声明 CLI，`.app` 里是否带 ACP 服务**未核实**。ACP 官方 registry 的 `antigravity-acp` 条目指向另一种分发（`dl.google.com` 的 `agy_acp_server.par` 压缩包），不是本机已装的 `agy`。 | <https://formulae.brew.sh/cask/antigravity>、registry.json |
| F7 | ACP 官方 registry：`https://cdn.agentclientprotocol.com/registry/v1/latest/registry.json`，当前 46 个 Agent。条目的分发方式只有 `binary`（压缩包内相对命令）、`npx`、`uvx`；**不含协议版本，也不含本机已安装 CLI 的可执行文件名和位置**。 | <https://github.com/agentclientprotocol/registry/blob/main/FORMAT.md> |
| F8 | Gemini CLI 用 `gemini --acp`（旧参数 `--experimental-acp` 已弃用）。官方页写明：未付费层和 Google One 用户自 2026-06-18 起由 Antigravity CLI 取代 Gemini CLI，付费 API key 仍可用；Homebrew 的 `gemini-cli` formula 已标为弃用。 | <https://geminicli.com/docs/cli/acp-mode/> |
| F9 | 目前能确认支持 v2 的只有 Claude 适配器（`claude-agent-acp`，`CLAUDE_AGENT_ACP_PROTOCOL=auto\|v1\|v2`）和 Codex 适配器（`codex-acp`），两者都同时讲 v1。 | <https://github.com/agentclientprotocol/claude-agent-acp>、<https://github.com/agentclientprotocol/codex-acp> |
| F10 | 现行连接器（0.9.9）：<br>① `drivers/acp.py:183-195` 固定发 `protocol_version=1`，回的不是 1 就报 `native_protocol_unsupported`。<br>② `pyproject.toml` 锁 `agent-client-protocol==1.0.0`，仓库根目录的 `yuki acp` 适配器另锁 0.12.1。<br>③ SDK 遇到 schema 不认识的 `sessionUpdate` 种类时，按 pydantic 校验失败处理：请求返回 `invalid_params`，通知被丢弃，连接不断开（`acp/connection.py:273`）。 | 源码 |
| F11 | 现行扫描：<br>① `discovery.candidates(driver)` 只覆盖 `codex`、`claude`，用的是 PATH、`~/.local/bin`、`/opt/homebrew/bin`、`/usr/local/bin`，以及各自的特殊来源（Codex.app、Appx、codex-package、Claude npm 包）。<br>② CLI 的 `discover --driver` 只接受 `codex`、`claude`。<br>③ Desktop 的 `supportsDiscovery` 只对 `codex`、`claude` 为真，`main/agent-connector.ts` 的 `discover()` 遇到其他驱动直接报 `validation_error`。<br>④ ACP 实例只能手填程序和逐项参数。<br>⑤ `diagnose` 对 ACP 返回 `diagnostic_not_supported`。<br>⑥ Windows 上 `instance configure` 只接受 `.exe`。 | 源码（Yuki `packages/yuki-agent-connector`、Yuki-Desktop `src/main/agent-connector.ts`、`src/renderer/views/AgentConnector.tsx`） |
| F12 | Desktop 启动连接器时继承 Electron 进程环境，只删 `PYTHONPATH`，不补 PATH。macOS 从访达启动的应用 PATH 只有 `/usr/bin:/bin:/usr/sbin:/sbin`。npm 装的 CLI（Gemini、Qwen、Augment、Cline 等）是 `#!/usr/bin/env node` 脚本，在这个 PATH 下找不到 `node`。Codex、Claude 是原生二进制，所以以前没有暴露这个问题。 | Yuki-Desktop `src/main/agent-connector.ts:186,522`；本机 `npm-cli.js` 首行 |

### 1.1 常用 ACP Agent（扫描清单草案）

启动参数取自 registry.json 和各家文档（2026-12-01）。“协议”一列除 Antigravity 有文档、Claude／Codex 适配器有 README 外，其余**未核实**，只能靠握手得知（§4.5）。

| 清单 ID | 名称 | 可执行文件 | ACP 参数 | 常见安装 | 协议 |
| --- | --- | --- | --- | --- | --- |
| `antigravity` | Antigravity | `agy` | `acp` | cask `antigravity-cli`；脚本 → `~/.local/bin`；Win `%LOCALAPPDATA%\agy\bin` | v1（实测＋文档） |
| `claude-agent-acp` | Claude Code（ACP 适配器） | `claude-agent-acp` | — | npm `@agentclientprotocol/claude-agent-acp` | v1＋v2 |
| `codex-acp` | Codex（ACP 适配器） | `codex-acp` | — | npm `@agentclientprotocol/codex-acp`；brew `codex-acp` | v1＋v2 |
| `gemini` | Gemini CLI | `gemini` | `--acp` | npm `@google/gemini-cli`；brew `gemini-cli`（已弃用） | 未核实 |
| `copilot` | GitHub Copilot CLI | `copilot` | `--acp` | npm `@github/copilot`；cask `copilot-cli`；脚本 → `~/.local/bin` | 未核实 |
| `cursor-agent` | Cursor CLI | `cursor-agent` | `acp` | cask `cursor-cli`；脚本 → `~/.local/bin` | 未核实 |
| `opencode` | OpenCode | `opencode` | `acp` | brew `opencode`；脚本 → `~/.opencode/bin`；npm `opencode-ai` | 未核实 |
| `goose` | Goose | `goose` | `acp` | brew `block-goose-cli`；脚本 → `~/.local/bin` | 未核实 |
| `qwen` | Qwen Code | `qwen` | `--acp` | npm `@qwen-code/qwen-code`；brew `qwen-code` | 未核实 |
| `kimi` | Kimi Code | `kimi` | `acp` | npm `@moonshot-ai/kimi-code`；brew `kimi-code` | 未核实 |
| `auggie` | Augment | `auggie` | `--acp` | npm `@augmentcode/auggie` | 未核实 |
| `kiro-cli` | Kiro CLI | `kiro-cli` | `acp` | cask `kiro-cli`；脚本 → `~/.local/bin` | 未核实 |
| `vibe-acp` | Mistral Vibe | `vibe-acp` | — | brew `mistral-vibe`；uv tool | 未核实 |
| `junie` | Junie | `junie` | `--acp=true` | cask `junie` | 未核实 |
| `cline` | Cline | `cline` | `--acp` | npm `cline` | 未核实 |
| `kilo` | Kilo | `kilo` | `acp` | npm | 未核实 |

不收录：
- OpenHands：官方说明 CLI 已不再积极维护。
- Docker Agent（`docker agent serve acp`）：有 `docker` 不等于装了这个插件，按文件名扫描会误报。
- 只能 `npx`／`uvx` 运行的条目：这类条目要临时下载代码，不属于“本机已安装”。
- 旧包 `@zed-industries/claude-code-acp`、`@zed-industries/codex-acp`：npm 上已标为弃用（已改名）。

## 2. 现状与缺口

| 缺口 | 现在 | 影响 |
| --- | --- | --- |
| G1 ACP 无扫描 | 只能手填绝对路径和参数 | 用户得知道 `agy` 在哪、参数是 `acp` |
| G2 扫描目录写死且重复 | Codex 和 Claude 各写一遍 PATH 与三个固定目录，nvm、fnm、volta、pnpm、bun 等都不查 | 用 nvm 装的 Claude npm 包、Codex npm 包找不到 |
| G3 node 脚本在 Desktop 下起不来 | PATH 不含 `node` 所在目录（F12） | Gemini、Qwen 等 npm Agent 握手就失败，报的是启动失败而不是原因 |
| G4 Windows 上 npm Agent 无法选择 | 只接受 `.exe`，npm 生成的是 `.cmd` | Windows 上 npm 装的 ACP Agent 一个都配不了 |
| G5 ACP 无诊断 | `diagnostic_not_supported` | 配完要等到第一次委派才知道能不能用 |
| G6 SDK schema 落后 | 1.0.0 是 schema 1.23.0；v1 在 1.23 之后稳定了 notice／compaction、client system prompt、subagent／plan 操作等 | Agent 发的新种类更新被 SDK 校验丢弃（F10 ③），进度里看不到 |
| G7 Antigravity 未验收 | 只做过握手 | 收窄范围是否成立不知道（§5） |

## 3. 决策（建议值；标★的需所有者表态）

| # | 决策 | 建议 | 理由 |
| --- | --- | --- | --- |
| D1★ | ACP v2 | **本轮不做**，等 v2 稳定、且所有者实际使用的 Agent 里至少有一个只有 v2 才有的必要能力时再立项（§7） | F1 Preview 未冻结；F4／F5 Antigravity 只讲 v1；F3 Client 侧没有双栈，做 v2 等于再写一套驱动、v1 一行也删不掉 |
| D2 | SDK | 连接器 `agent-client-protocol` 1.0.0 → **1.1.0**，wire 仍为 `protocolVersion=1` | G6；1.0→1.1 只破坏不稳定特性，连接器没用到（实施时 grep 核对） |
| D3 | 清单来源 | 连接器内置一份 JSON 数据文件，随连接器发布；**不在运行时拉取 ACP registry** | F7：registry 没有本机可执行文件名和位置；运行时联网会让扫描依赖网络并带来供应链面。registry 只作为维护清单时的参考 |
| D4 | 扫描范围 | 只看文件是否存在、是否可执行；**扫描时不运行任何候选**（与现行 Codex／Claude 一致） | 扫描不应启动陌生程序。是否真是 ACP 由显式的“握手检查”判断（D7） |
| D5 | 记录哪个路径 | 记录**找到的稳定路径**（包装脚本或符号链接本身），不记解析后的真实路径 | F5 ①：Homebrew 的真实路径带版本号，升级后就失效；现行 `path:` 来源已经这样处理 |
| D6 | node 脚本 | ACP 驱动启动时，把**命令所在目录**（不解析符号链接）放到子进程 PATH 最前面。Windows 上 npm 包改为 `node.exe` 加包内脚本启动 | Homebrew、nvm、volta、fnm、mise、asdf 的 bin 目录里，CLI 与安装它的 `node` 在同一处，这是事实，不需要另加探测；Windows 上 `.cmd` 经 `cmd.exe` 转发参数有注入风险（BatBadBut），保留 `.exe` 规则，改为直接启动 `node.exe` |
| D7 | ACP 诊断 | `diagnose` 对 ACP 只做 `initialize`，报告 Agent 名称、版本、协商版本和是否需要登录方法，然后结束进程；**不建会话** | 建会话会在用户的 Agent 历史里留下空会话；v1 没有稳定的登录状态查询，登录问题在第一次 `session/new` 时以 `native_login_required` 报出（现行映射） |
| D8 | Codex／Claude 扫描 | 改用同一个 `search_dirs()`，删除各自的目录循环；各自的特殊来源（Codex.app、Appx、codex-package、Claude npm 包）保留 | 删除重复，顺带补上 G2 |
| D9 | 服务器 | 不改 | 服务器不区分驱动（`external_agents` 里没有按驱动分支），实例名由本机配置给出 |
| D10★ | Antigravity 的真实付费验收 | 用所有者已登录的 `agy` 跑 §9.3 的真实用例，会消耗该 Google 账号的额度 | 需所有者同意后再跑 |

## 4. 方案 A：连接器 ACP 扫描（0.10.0）

### 4.1 清单数据

新增 `src/yuki_agent_connector/acp_agents.json`，打进 wheel。每项：

```json
{
  "id": "antigravity",
  "name": "Antigravity",
  "executables": ["agy"],
  "args": ["acp"],
  "dirs": {"win32": ["%LOCALAPPDATA%/agy/bin"]}
}
```

- `npm`（可选）：npm 包名，只在 Windows 解析 `node.exe` 启动方式时使用（§4.4）；包的 `bin` 名取 `executables` 第一项。没有核实过包名的不写（Kilo）。
- `apps`（可选）：`.app` 内的相对可执行路径（如 Junie 的 `Junie.app/Contents/MacOS/junie`），只在 macOS 查 `/Applications` 与 `~/Applications`。
- `dirs`（可选）：只有某个 Agent 自己的安装脚本使用的目录才写在这里，按平台（`all`、`win32` 等）分组（如 `~/.opencode/bin`）；通用目录放在 `search_dirs()` 里。
- 不放安装指引链接：Desktop 不显示，避免变成另一套安装器。
- 清单只给建议。用户选中候选后参数仍可编辑；不在清单里的 Agent 照旧可以手填。

### 4.2 查找目录 `search_dirs()`

按顺序去重，只收录存在的绝对目录：

1. 进程 PATH 的每一项。
2. 用户目录：`~/.local/bin`、`~/.cargo/bin`、`~/.bun/bin`、`~/.yarn/bin`、`~/.volta/bin`。
3. Homebrew：`/opt/homebrew/bin`、`/usr/local/bin`、`/home/linuxbrew/.linuxbrew/bin`。
4. npm 全局前缀：环境变量 `NPM_CONFIG_PREFIX`，或 `~/.npmrc` 的 `prefix=`。POSIX 取 `<prefix>/bin`，Windows 取 `<prefix>` 本身。默认在 Windows 上是 `%APPDATA%\npm`。**不运行 `npm`**。
5. Node 版本管理器（每个已装版本一项，按版本号降序）：
   - nvm：`~/.nvm/versions/node/*/bin`
   - fnm：`$FNM_DIR` 或平台默认目录下的 `node-versions/*/installation/bin`
   - mise：`~/.local/share/mise/installs/node/*/bin`
   - asdf：`~/.asdf/installs/nodejs/*/bin`
   - pnpm：`$PNPM_HOME`，或 macOS 的 `~/Library/pnpm`、Linux 的 `~/.local/share/pnpm`
6. Windows：`%LOCALAPPDATA%\Microsoft\WinGet\Links`、`~\scoop\shims`。
7. 清单里的 `extra_dirs`。

**来源标注**（`channel`）由目录推断：

| `channel` | 推断依据 |
| --- | --- |
| `homebrew` | 找到的路径解析后在 `Cellar` 或 `Caskroom` 下 |
| `npm` | 目录是 npm 全局前缀，或解析后在 `node_modules` 里 |
| `nvm`、`fnm`、`volta`、`mise`、`asdf`、`pnpm`、`bun` | 按所在目录 |
| `user` | `~/.local/bin` |
| `app` | `.app` 包内 |
| `path` | 以上都不是 |

只用来显示，不参与判断。

### 4.3 候选格式与 `refresh`

`discover --driver acp --json` 返回：

```json
{"id": "<sha256(source)>", "driver": "acp", "agent": "antigravity", "name": "Antigravity",
 "channel": "homebrew", "label": "Antigravity（Homebrew）", "command": "/opt/homebrew/bin/agy",
 "args": ["acp"], "source": "path:/opt/homebrew/bin/agy"}
```

- 同一文件解析后相同（且参数相同）的只留第一个。nvm 多版本各算一项，版本号体现在路径里。
- `source` 沿用 `path:`，所以现行 `refresh()` 不用改；只有 Windows 的 npm 启动方式新增 `npm-node:<包目录>:<bin 名>` 一种来源，由 `refresh()` 重新解析。
- `instance configure` 带 `candidateId` 且驱动是 `acp` 时，命令取候选的 `command`，参数取候选的 `args`；请求里显式给了 `args` 的，以请求为准。现行 `driver not in {"codex","claude","acp"}` 的校验不变，CLI `discover --driver` 的 choices 加上 `acp`。

### 4.4 启动环境（D6）

- POSIX：ACP 驱动 `spawn_agent_process` 时，`env["PATH"] = <命令所在目录> + os.pathsep + 原 PATH`。只对 ACP 驱动这样做：Codex、Claude 是原生二进制，现行行为不变。
- Windows：清单项有 `npm` 时，候选的 `command` 是 PATH 上找到的 `node.exe`，`args` 是 `[<包目录>/<package.json 里 bin 指向的脚本>, *清单参数]`。显示给用户的“程序”是 `node.exe`，所以标签写明是哪个 Agent。找不到 `node.exe` 就不产生这个候选。
- 不读取用户的登录 shell 环境，不运行 `$SHELL -ilc`。Agent 自己执行命令时用什么 PATH 由 Agent 决定，验收时记录 `agy` 的实际情况（§5 V5）。

### 4.5 ACP 诊断（D7）

`diagnose` 对 ACP：

1. `refresh`。
2. 启动进程并 `initialize(protocol_version=1)`，限时 20 秒。
3. 返回：

```json
{"id": "...", "available": true, "agent": {"name": "Antigravity ACP Server", "version": "1.5.14"},
 "protocol": 1, "auth_methods": ["oauth-personal", "..."]}
```

4. 结束进程。

| 情况 | 返回的 `problem` |
| --- | --- |
| 找不到程序 | `native_not_installed` |
| 进程启动后立即退出、握手超时，或输出不是 JSON-RPC | `native_diagnostic_failed`，带 `error_type` |
| 协商版本不是 1 | `native_protocol_unsupported` |

`available: true` 只表示协议握手成功，**不表示已登录、有额度或能完成委派**，文档和 Desktop 文案都这样写。

### 4.6 SDK 1.1.0（D2）

- 升级连接器的 `pyproject.toml`、`uv.lock`。
- grep `connect_mcp`、`disconnect_mcp`、`PlanUpdateFile`、NES 相关名字，确认连接器没有用到。
- 仓库根目录 `yuki acp` 适配器的 0.12.1 不在本轮。

## 5. 方案 B：Antigravity 验收要点

预计不需要 Antigravity 专用代码。以下逐项用真实 `agy` 核实，结论写进现行合同：

| # | 核实项 | 现行驱动的预期 | 不成立时 |
| --- | --- | --- | --- |
| V1 | 无范围委派：`session/new` → prompt → `completed` | 文本、`tool_call` 进展、终态正常 | 记录差异，修驱动 |
| V2 | 收窄范围：`_set_scope_mode` 选中 `default`（`ASKING_MODES` 第一项）；范围内只选 Agent 给的 `allow_once`；范围外作为卡片上报 | `agy` 的权限选项里有 `kind: allow_once` | 没有 `allow_once` 时，现行规则是范围内也上报，不改 |
| V3 | **用户允许规则是否越过 `default`**：`agy` 的 `default` 模式描述是“按你的权限设置询问”。在临时的 `~/.gemini/antigravity-cli/` 设置里允许某条命令，看收窄范围下会不会不发 `request_permission` 就执行 | 未知 | 这是 #650 在 Claude 上遇到过的同类问题。成立时报告所有者决定：对 `agy` 的收窄范围返回 `scope_unsupported`，或接受并在工具说明里写明。**不做静默兜底** |
| V4 | 完全范围：不改模式，`agy` 发来的请求都选 `allow_once` | 同其他 ACP Agent | — |
| V5 | `agy` 执行终端命令时用的 PATH 与 shell（Desktop 最小 PATH 下能否找到 `git`、`rg`） | 未知 | 记录事实；需要时另立项 |
| V6 | 改向：`agy` 的 `initialize` 没有声明 `_meta.steering`，所以没有 `steer` 能力，回合进行中再发 prompt 返回 `conflict` | 与 Gemini CLI 相同 | — |
| V7 | 交还与续接：`detach release` 时调 `session/close`；用 `session/list` 找回原 cwd，`session/resume` 续接 | `agy` 支持这几个方法（F5 ③） | 修驱动 |
| V8 | 未登录：清掉临时 HOME 里的凭据，`session/new` 返回 `-32000`，映射为 `native_login_required` | 现行映射 | — |
| V9 | `agy` 发出 schema 1.35 新增的更新种类（notice、subagent 等）时，升级到 1.1.0 后能被解析、不被丢弃 | — | 记录 |

## 6. 方案 C：Yuki-Desktop

- `shared/connector.ts`：`ConnectorCandidate` 增加可选字段 `args`、`agent`、`name`、`channel`。
- `main/agent-connector.ts`：`discover()` 接受 `acp`，并透传上面这几个字段。
- `AgentConnector.tsx`：
  - `supportsDiscovery` 包含 `acp`，按钮文案是“查找本机 ACP Agent”。
  - 候选显示为“名称 · 来源 · 路径”。
  - 选中后把名称填进显示名（用户已改过的不覆盖），把 `args` 填进参数列表，参数仍可编辑。
  - 没找到时提示“没找到已知的 ACP Agent，可以手动选择程序”，并列出清单里的名称。
- ACP 实例复用现有「检查就绪」按钮（原来只对 Codex、Claude 显示），调用现有 `diagnose`，显示 Agent 名称、版本和协议版本，并写明“只检查了握手，不代表已登录”。
- 「选择程序」对话框加 `noResolveAliases`：手动选 `/opt/homebrew/bin/agy` 时保留这个路径，不再解析成带版本号的 Caskroom 路径（D5）。
- 三种语言的文案（`zh-Hans`、`zh-Hant`、`en`）同步。
- ACP 的安装指引不加（每家都不同）；候选里的 `guide` 字段暂不显示，避免变成另一套安装器。

## 7. ACP v2 评估（未来方案，本轮不实施）

### 7.1 v2 对连接器的影响

| v2 变化（F1 RFD） | 对连接器的影响 |
| --- | --- |
| 删除 Client 侧的 `fs/*`、`terminal/*` | 连接器的文件和终端回调整段删除，范围检查少一个执行面（是简化） |
| **删除 session modes** | `_set_scope_mode` 失效，收窄范围不能再靠“切到会询问的模式”。替代机制（如 `configOptions`）**未核实**。这是 v2 最大的阻塞点：找不到替代时，v2 会话上的收窄范围只能返回 `scope_unsupported` |
| `session/prompt` 很早返回 `messageId`；`state_update` 报 `running`／`idle`／`requires_action` | 执行 ID 可以改用原生 `messageId`，代替现在的 `owner:rpc-id`；准入判断更准 |
| 运行中可以插入或排队 prompt | 原生改向和排队可以取代 `_session/steering` 扩展，`queue` 不再是 `unsupported_action` |
| prompt 的 `idempotencyKey` | 用 operation ID 作为幂等键，正合“恢复不重发” |
| `session/load` 删除，改为 `session/resume`＋`replayFrom` | 续接逻辑简化 |
| `tool_call` 合并为 upsert；diff 改为 git patch；权限请求有 `title`＋`subject` | `_decide` 按 kind／locations／rawInput 判断范围的逻辑要重写；服务器卡片若读原生 payload，需要核对 `external_agents/cards.py` |
| `auth/login`、`auth/logout` | 诊断可以报告登录状态 |
| 子 Agent 作为子会话 | 对应现在的 followup 执行，需要重新映射 |

### 7.2 结论与启动条件

v2 有真实收益：幂等键、原生排队和改向、`messageId`。但同时：
- Client 侧必须 v1 和 v2 各写一套（F3）；
- Antigravity 只讲 v1；
- 删除 modes 后，收窄范围在 v2 上可能做不到。

同时满足以下条件时再立项：
1. v2 稳定（不再是 Preview）；
2. 所有者实际使用的 Agent 中，至少一个 v2 能力是必须的（例如需要原生排队），或者某个常用 Agent 不再讲 v1；
3. 核实 v2 下有不依赖 modes 的“询问后执行”手段，或者所有者接受 v2 会话不支持收窄范围。

届时的做法：先 `initialize(2)`，收到 `-32022` 或回的是 1 时，在发出其他请求前改走现行 v1 驱动（F2）。v2 部分单独成一个驱动文件，不和 v1 交叉。

## 8. 失败情形（先于代码写出，实施时先跑红）

**扫描（连接器）**

| # | 情形 | 期望 |
| --- | --- | --- |
| S1 | 假 HOME 里同时有 Homebrew 包装脚本（指向带版本号的 Caskroom）和 `~/.local/bin/agy` | 两个候选；`command` 是包装脚本和 `~/.local/bin/agy` 本身，不是 Caskroom 路径；`args == ["acp"]` |
| S2 | 包装脚本的目标升级后换了版本目录 | `refresh` 仍返回原包装路径，可执行 |
| S3 | 同一文件既在 PATH 上又在 `/opt/homebrew/bin` | 只出现一次 |
| S4 | nvm 有两个版本都装了 `gemini` | 两个候选，标签带版本号，高版本在前 |
| S5 | `~/.npmrc` 写了 `prefix=~/.npm-global` | 在 `~/.npm-global/bin` 找到 |
| S6 | 有同名但不可执行的文件、目录或断开的符号链接 | 不产生候选 |
| S7 | 清单里的可执行文件名一个都没有 | 返回 `[]`；Desktop 显示“没找到” |
| S8 | 扫描过程中 | 不启动任何子进程（替身记录启动次数，必须为 0） |
| S9 | Windows：`%APPDATA%\npm\gemini.cmd` 和包目录都在，PATH 上有 `node.exe` | 候选是 `node.exe` 加包内脚本加 `--acp`；没有 `node.exe` 时没有候选；`.cmd` 不会被选中 |
| S10 | Codex、Claude 改用 `search_dirs()` 后 | 现行 `test_codex_discovery.py`、`test_claude_discovery.py` 全部通过；nvm 下的 Claude npm 包新增能被找到 |
| S11 | 带 `candidateId` 的 ACP configure | 实例的 `command`、`args`、`installation` 等于候选；同时显式给 `args` 时以显式为准 |

**启动与诊断**

| # | 情形 | 期望 |
| --- | --- | --- |
| R1 | `#!/usr/bin/env node` 脚本放在同目录有 `node` 的临时目录里，用最小 PATH（`/usr/bin:/bin`）启动 ACP 驱动 | 握手成功；改动前的红跑报启动失败 |
| R2 | 诊断一个能握手的脚本化 ACP Agent | `available: true`，带名称、版本、`protocol: 1`；进程已结束；没有 `session/new` |
| R3 | 诊断一个不说 ACP 的程序（如 `/bin/cat`、立即退出的脚本） | 20 秒内返回 `native_diagnostic_failed`；没有残留进程 |
| R4 | 诊断一个回 `protocolVersion: 2` 的替身 | `native_protocol_unsupported` |
| R5 | SDK 1.1.0 下脚本化 Agent 发 `notice` 等 1.35 新种类 | 驱动收到；现行 ACP 测试全部通过 |

**Desktop**

| # | 情形 | 期望 |
| --- | --- | --- |
| U1 | 选 ACP 后点“查找” | 调 `discover('acp')`；候选带名称和来源；选中后显示名和参数自动填好 |
| U2 | 已手改显示名后再选候选 | 不覆盖显示名 |
| U3 | 候选参数被用户编辑后保存 | 保存的是编辑后的参数 |
| U4 | 握手检查成功 | 显示 Agent 与协议版本，不出现“账户检查完成”的原生文案（失败时的 problem 文案沿用现有通用路径，已有用例覆盖） |

## 9. 测试方案与产物

1. **连接器 E2E（无真实 Agent）**：
   - 用假 HOME 和假安装树（Homebrew 包装、Caskroom、nvm 多版本、npmrc 前缀、`.local/bin`、Windows npm 结构）跑真实 CLI `discover --driver acp --json`、`instance configure`、`diagnose`，覆盖 S1–S11、R1–R4。
   - 产物：`test-results/acp-discovery/<platform>.json`，含输入树清单、命令输出，以及启动次数（S8 为 0）。
2. **本机真实扫描（只读）**：在所有者 Mac 上跑 `discover --driver acp --json` 和 `diagnose`，确认找到 `/opt/homebrew/bin/agy`，握手为 Antigravity 1.5.x、协议 1。产物里路径的用户名改写为 `~`。
3. **Antigravity 真实委派（D10 同意后）**：
   - 沿用 `tests/integration/test_acp_connector_delegation_e2e.py` 的真实 Bot＋连接器框架，加一个需要显式开启的用例（`YUKI_REAL_AGY=<路径>`），覆盖 §5 的 V1–V8。
   - V3 用临时 HOME 下的 `agy` 设置，不改用户自己的设置。
   - 产物：`test-results/acp-antigravity/run.json`，含每项的原生请求和应答摘要、范围判断、终态。
   - 会消耗所有者的 Google 账号额度。
4. **探针脚本**：§1 F5 用的握手和建会话探针以 `packages/yuki-agent-connector/scripts/acp_probe.py` 的形式入库，只做 `initialize`，可选做 `session/new` → `session/close`，供以后核对新版本或新 Agent。
5. **Desktop**：`tests/e2e/agent-connector.spec.ts` 增加 U1–U4（fixture 返回 ACP 候选）；`tests/live/native-agent-discovery.spec.ts` 增加一个 ACP 只读扫描用例。

## 10. 版本、文档与发布

- 连接器源码 0.9.9 → **0.10.0**。版本出现在：`pyproject.toml`、`__init__.py`、`uv.lock`、`tests/test_protocol5_receipts.py` 的固定断言、README 的示例、运维文档；实施时 grep `0.9.9` 逐处核对。连接器↔服务器协议版本仍是 5。
- 文档：
  - [连接器现行合同](../../operations/local-agent-connector.zh-CN.md)：新增“ACP 扫描与诊断”一节，并写入 §5 的核验结论。
  - 英文 README 的 `discover` 用法。
  - 本任务书的实施状态。
- Desktop 需要随附新连接器运行时。按已有流程先重建 `.cache/connector-runtime` 再打包；连接器更新需要用户在 Desktop 里点击确认。
- 实施 PR **不发布**：不打 tag、不建 Release、不分发 Desktop 安装包。发布另由所有者决定。

## 11. 风险与回滚

- **误报**：同名不同物的程序会被当作候选，例如别的工具也叫 `goose`（Homebrew 的 `goose` formula 是数据库迁移工具）。由“握手检查”区分；扫描本身不运行程序（D4）。清单不收录 `docker` 这类高误报项。
- **PATH 前置**（D6）：把命令所在目录放在最前，可能让该目录里的同名工具盖过用户 PATH 里的版本。这个目录通常就是用户 shell PATH 里的目录（Homebrew、nvm），影响与用户在终端里直接运行该 Agent 相同。
- **清单过时**：各家参数会变（例如 Gemini 从 `--experimental-acp` 改为 `--acp`）。用户可以编辑参数，握手检查也能发现。清单随连接器发布更新。
- **回滚**：回退到连接器 0.9.9 即可。已经由候选配置的实例是普通 `path:` 安装来源加 `args`，0.9.9 能照常加载和启动；Windows 的 `npm-node:` 来源在 0.9.9 下 `refresh` 会落到“重新扫描”分支并报找不到，需要重新选择程序。

## 12. 待所有者确认

1. **D1**：ACP v2 本轮不做，按 §7.2 的条件再立项？（建议：是）
2. **D10**：同意用你已登录的 `agy` 跑 §9.3 的真实委派吗？会消耗该 Google 账号的额度。
3. 清单范围：§1.1 的 16 项是否合适？有没有你常用但不在表里的 Agent？
4. 如果 V3 发现 `agy` 的用户允许规则会越过 `default` 模式：对 `agy` 的收窄范围直接拒绝（`scope_unsupported`），还是接受并在工具说明里写明？

## 13. 实施记录（2026-12-01，本地，未提交）

所有者同意 D1（不做 v2），并决定实施方案 A＋C。D10（真实 `agy` 委派验收）未获同意，未做。

**连接器（Yuki 仓库，分支 `feat/acp-discovery`，源码版本 0.10.0）**

- `acp_agents.json`：16 项清单（§1.1）。
- `discovery.py`：`search_dirs()`、`npm_prefix()`、`channel()`、`npm_bin()`、`acp_candidates()`；Codex、Claude 的目录循环改用 `search_dirs()`；`refresh()` 新增 `npm-node:` 来源；ACP 的 `diagnose` 改为只握手。
- `drivers/acp.py`：`agent_environment()`（命令目录前置 PATH）、`handshake()`、`HANDSHAKE_SECONDS`；`initialize` 的能力与客户端信息提为常量，驱动与诊断共用。
- `cli.py`：`discover --driver acp`；带 ACP 候选的 `configure` 取候选参数。
- SDK 1.0.0 → 1.1.0；`pyproject.toml`、`__init__.py`、`uv.lock`、`test_protocol5_receipts.py`、README、运维文档第 5 行升到 0.10.0。
- 文档：[连接器现行合同](../../operations/local-agent-connector.zh-CN.md)“通用 ACP”一节与“0.10.0”一节；英文 README。

**Desktop（Yuki-Desktop 仓库，分支 `feat/acp-discovery`）**

- `shared/connector.ts`：候选与诊断的可选字段。
- `main/agent-connector.ts`：`discover('acp')`。
- `main/app.ts`：选择程序不解析符号链接。
- `AgentConnector.tsx`：ACP 的查找按钮、候选显示为“名称 · 来源 · 路径”、选中后填入名称（用户改过的不覆盖）和参数、找不到时的 ACP 专用提示、握手结果文案、单个候选时标题显示 Agent 名称。
- 三种语言文案：参数说明改为“让程序进入 ACP 模式的参数，例如 Antigravity 是 acp……”。

**验证**

- 连接器：`test_acp_discovery.py` 先写、先跑红（16 失败、2 通过；R1 确认失败原因是最小 PATH 下 `env: fakenode: No such file or directory`），实现后 18 项通过。连接器全量 567 通过、15 跳过（真实 Agent／桌面环境）；`ruff check`、`mypy --strict` 通过；根仓库 ACP 委派集成测试（真实 Bot＋连接器）通过。产物 `test-results/acp-discovery/darwin.json`。
- 本机真实只读检查（PATH 为 Finder 启动应用的 `/usr/bin:/bin:/usr/sbin:/sbin`）：扫描找到 `/opt/homebrew/bin/agy`（Homebrew，参数 `acp`）；握手 0.26 秒，Antigravity ACP Server 1.5.14，协议 1，四种登录方式；未建会话。产物 `test-results/acp-discovery/real-agy-darwin.json`。
- 构建的 wheel 含 `acp_agents.json`；Desktop 的运行时由 `scripts/build_runtime.py` 从该 wheel 安装。
- Desktop：Desktop 这边是先写实现、后写测试；为此在去掉实现的代码上跑了新测试，3 个 e2e 加 1 个单测全部失败，恢复实现后通过。`agent-connector.spec.ts` 28 项、`agent-connector.test.ts` 58 项通过；`tsc --noEmit`、eslint 通过；截图核对了“已找到”与自动填写的参数。
- 未做：Windows 实机（S9 只在 macOS 上模拟 `win32` 路径）、Linux 实机、真实 `agy` 委派（V1–V9）、Desktop 打包与签名。

**未提交、未推送、未发布**：两个仓库的改动都只在本地分支。连接器发布、Desktop 随附新运行时并打包，另由所有者决定。

## 14. 交付记录（2026-12-01）

- 后端 [#742](https://github.com/YuanYeYouTao/Yuki/pull/742) CI 全绿（含 Windows、macOS、Ubuntu 的连接器任务），squash 合并为 `9b6de989`。连接器↔服务器协议仍为 5，服务器代码未改，没有部署 Bot。
- Yuki-Desktop #101：契约 pin 到 `9b6de989`（client／admin 契约内容与哈希不变）。pin 推进后，`rich-media.spec.ts` 在三个平台都失败：测试辅助接口 `/__test/media-artifact` 发图片时仍读顶层 `event_id`，而后端 #738 起图片与文字分成两条，顶层没有这个值。改为取最后一条（图片那条）后，本机三个相关 spec 通过，CI 的 Linux、Windows 全部分片通过。mac-arm64 第 3 分片三次都因 GitHub macOS arm64 运行机容量不足，排队 15 分钟后被取消，没有开始执行。改在本机 macOS arm64 跑同一分片：109 通过、2 失败；失败的 `responsive-columns.spec.ts:21`、`voice.spec.ts:103` 在本机的 Desktop main（`d819c5e`）上同样失败，属于本机环境问题。squash 合并为 `c0f89dc`。
- 本地打包：从 `9b6de989` 重建 `.cache/connector-runtime`（0.10.0）后执行 `package:dir`；用 Yuki Local Signing 签名，`codesign --verify --deep --strict` 通过。替换 `~/Applications/Yuki.app` 前确认连接器名下没有在进行的委派（只有空闲的 `codex app-server proxy` 和手动接入的 `antigravity acp`），用户终端里独立运行的 agy 不受影响。
- 中途一次打包被 `checkConnectorRuntime` 拒绝：为了核对，直接运行了随附运行时，写入了 269 个 `.pyc`。重建干净的运行时后才打包。以后核对随附运行时，要用复制出来的副本。
- 待所有者操作：启动时的钥匙串密码（"yuki-desktop Safe Storage"）；在「设定 → 这台电脑」点「更新并保留资料」，把正在使用的连接器从 0.9.9 换成 0.10.0。之前手动接入的 agy 实例记录的是带版本号的 Caskroom 路径，建议编辑该实例，用「寻找本机 ACP Agent」重新选一次，换成 `/opt/homebrew/bin/agy`。
