# 本机 Agent 连接器

Yuki 继续运行在服务器，Codex、Claude Code 或 ACP Agent 留在用户电脑。电脑主动连接原 Yuki HTTP 服务上的 `/agents/v1/connect`，不用开放电脑入站端口，不上传原生登录文件，也不用在服务器安装 Codex。

连接器是同仓独立包 [yuki-agent-connector](../../packages/yuki-agent-connector/pyproject.toml)，当前版本 `0.10.15`，设备协议为 `5`。Bot 接受一段协议 `[min_connector_protocol, connector_protocol]`，范围内较旧的连接器照常连接，只用该协议已有的能力；低于下限或高于 Bot 最高协议的一端在握手时以 1008 `unsupported_connector_protocol` 被拒，连接器停在 `protocol_unsupported`，不循环重连，更新较旧的一端。Bot 改协议时先提高 `connector_protocol`、保留旧下限，等配套 Desktop 发版后再提高下限。手动安装需要 Python 3.12，配套桌面安装包随附独立运行时。它不安装 Bot，不运行另一个 Main／Work，不替原生 Agent 重建历史，也不直接发聊天消息。Yuki 经子任务工具委派、观察或接手本机 Agent；只有需要决定的事实以卡片交给发起它的工作，汇报仍通过 Main 的 `send`。

## 本机完整访问

桌面端“这台电脑”管理同一个 Connector。没有 Codex、Claude 或项目目录，也可以连接电脑；完整访问默认关闭，原生 Agent-only 配置不受它开启与关闭影响。开关沿本机 CLI `full-access --enabled true|false --json` 原子保存，云端不能替用户开启。当前系统账号能执行的 Shell、文件和浏览器操作就是访问范围，不另加命令白名单、项目授权或管理员角色。

`run_command`、`get_environment`、`computer` 和 `browser` 可选 `device`；不传继续使用 Yuki 自己的 Linux 电脑，传入则使用所选本机（`computer`／`browser` 见下文[屏幕与 Yuki 专用浏览器](#屏幕与-yuki-专用浏览器)）。首次结果与 Yuki 环境一致：派发被接纳后，服务器按原 run 读一次（最多等 4.5 秒），带回这段输出或已退出的状态，结果中的 `cwd` 是实际目录；省略 `cwd` 时在那台电脑的主目录执行，不沿用此前命令的目录。这次读取失败只少了早期输出，不改变已接纳的执行。后续 `read_command`／`control_command` 只认原 run，不能切换设备；普通 Shell 不要求先登记 Work。本机使用 PowerShell 或原 POSIX Shell，支持管道 stdin 与字节游标日志，不宣称已提供完整 PTY/ConPTY。关闭完整访问拒绝新的 Shell、文件、浏览器效果和 stdin，原查询、interrupt/cancel/close 仍可操作。已运行的任意用户脚本需显式取消；开关不撤销进程已经取得的操作系统权限。

本人电脑上的新命令在首次派发前已经离线时，服务器按原执行 ID 记录 `device_offline`、`executed=false`、`pending=false`，所属 Work 可以正常收尾。相同请求只查原执行，重连后仍可读取这份未执行回执。命令写出期间断线或查询原执行时离线，保留已知回执，未确认的结果仍为 `unknown`，不重新启动命令。

桌面管理的 Connector 由桌面进程以 `run --desktop-stdin` 启动，桌面持有其 stdin pipe；退出桌面进程或父进程意外结束时，EOF 沿原 Connector 关闭流程停止连接与自己持有的执行。窗口隐藏到托盘仍是 App 在运行。手动 CLI `run` 和用户明确安装的独立服务保留各自生命周期。设备撤销仍使用原凭据机制，Connector 重启后的旧进程失联保原回执与 unknown，不重新执行原命令。Windows 按本次 Job Object、POSIX 按本次进程组取消，不按同名进程扫描，不结束用户 daemon 或整个浏览器。

本机终端可以直接运行 OpenCLI 等已安装程序。Connector 不自研或捆绑浏览器 CLI，不管理第三方工具的扩展、调试会话、安装依赖或网页动作回执。OpenCLI 是示例，不是唯一允许的程序；工具缺失不阻止设备、Shell 和文件连接。第三方工具的实际许可、结果与后台进程沿原工具处理。

截图和下载文件先落本机，再走下面同一文件管线。原 stdin 接纳、CLI 进程退出和网页业务完成分别认实际输出；未知不自动重派原命令。关闭完整访问拒绝新命令和后续 stdin，已运行脚本或外部后台程序需要停止时显式取消原 run；不宣称能追入任意程序逐网页动作撤权。

`view_file(path, device)` 将所选本机字节准备为工具结果像素（`source="tool"`，归档为私有工具产物，回读沿原 tool_handle）；`send` 的文件给 `path` 与 `device` 时冻结一次原件后发送，沿原 artifact/source_key 恢复。`copy_file` 的 `device` 指源电脑、`to_device` 指写入目标电脑，可把聊天附件（按内部 `event_id`／`attachment` 核来源）、Yuki 环境 `/workspace` 中的 `path`、不可变 `artifact_id` 或本机 `path` 原样写入本机指定路径，也可把本机文件写入 Yuki 环境（经 Manager `workspace_write`）；先查原传输回执，成功不读源，未知不重传。字节分片仅在设备传输内部使用，不进入模型 JSON 或普通 stdout。文件路径是设备来源，聊天投递目标仍由原 send 合同选择。

实施证据与交付状态见[本次实施记录](local-device-full-access-implementation-20261029.md)。文件复制来源扩展见[2026-11-07 实施记录](file-copy-backend-implementation-20261107.md)。

## 从桌面连接

配套 Yuki Desktop 的「設定 → 這台電腦」统一管理 Codex、Claude Code 和通用 ACP Agent：确认当前 Yuki 与服务器地址，明确允许这位 Yuki 使用本机 Agent，再连接电脑。桌面准备随附运行时，以当前已登录的 Person 申请 `purpose=connector` 授权并完成配对，随后发现所选 Agent；多个候选时才需要选择。通用 ACP 选择实际程序并逐项填写其启动参数，不拆分 shell 命令。项目目录可省略，也可以沿已有原生会话继续。用户不需要安装 wheel、Python、修改 PATH 或另外抄配对码。原生 Agent 任务和终端执行在主侧栏「這台電腦」查看。

若本机默认目录已有独立连接器，桌面只读发现原配置及 OS 服务的实际 Python 来源，先展示已有连接。明确点击「使用已有连接」后只关联原运行时和数据目录，保留原 device、instance、journal 和服务。点击普通连接时也先沿用该原安装，不因尚未选中它就创建第二台设备。关联不重新配对或停止服务；迁入随附运行时属于另一个明确的更新操作。发现原配对配置而无法确认原服务运行时，会报告实际缺口，不覆盖配置或猜另一个执行来源。独立 SSH 隧道仍按其原方式管理，桌面不执行额外隧道脚本。

桌面版本与 Connector 版本分别显示。明确更新为随附版本时，沿原数据目录准备运行时并卸载该目录的旧用户服务注册，保留原设备、实例、配对和 journal；原连接停止时更新后仍停止，原连接运行时才恢复为桌面进程持有的 Connector。之后启动桌面会恢复所选已配对的桌面管理连接器，退出桌面进程会停止它；仅关联外置独立安装不会接管其启停。更新程序不会启动或重启用户的 Codex daemon。

桌面源码、五平台 CI 安装产物和正式 Release 是不同状态；实际可下载版本以桌面仓库对应产物为准。原生 Codex 仍需用户自行安装、登录并处理它自己的权限。服务已启动、服务器已连接和原生握手成功分别展示，不能代替实际模型任务的执行结果。现有独立安装及手动入口继续保留。

服务器部署者需提供同一服务的 HTTPS／WSS 入口：`/client/v1/` 和 `/agents/v1/` 转发给同一 Yuki 服务。`/agents/v1/connect` 需要 WebSocket Upgrade，远程画面与 QQ 登录还需为 [`/client/v1/computer/display`](../../src/yuki/client_api/http.py) 启用 Upgrade。已有 HTTPS 代理可直接复用域名与 443，不另开 Agent 端口；也可按 [Tailscale 接入指南](tailscale-connection.zh-CN.md)由服务器 Serve 提供私有 HTTPS 地址。其他域名、证书和代理配置见[桌面部署与远程入口](desktop-local-deployment.zh-CN.md)。电脑主动连出，不开放入站端口。下文 SSH 隧道是已有 SSH 用户的高级方式，不是普通桌面接入的默认前置条件。

设备身份是首次配对时由 Yuki 服务端随机生成的 UUID4 `device_id`，与独立 token 一同保存；不由 MAC、网卡、IP、主机名、服务器 URL 或 Tailscale 节点 ID 推导。原配置不变，同一 Yuki 更换 SSH、Tailscale 或普通 HTTPS 地址仍是原设备。

## 原安装更换服务器地址

Connector `0.4.1` 的安装级命令只更新原配置的连接地址：

```sh
yuki-agent-connector server --url https://yuki.example.ts.net
```

输入 Yuki 的 HTTP(S) base URL，保留实际路径前缀；CLI 转为对应的 `/agents/v1/connect` WS(S) 地址。远端仍需 HTTPS/WSS，只有本机 loopback 沿原合同允许 HTTP/WS。

连接器与 Yuki 在同一台主机上时（例如一台电脑既跑 Bot 又跑 Desktop），直接填回环地址 `http://127.0.0.1:18768`（CLI 转为 `ws://127.0.0.1:18768/agents/v1/connect`），不要经 Tailscale Serve 等代理绕回本机；端口以该主机 Bot 的实际监听端口为准。使用自定义目录时，在 `server` 前指定原 `--data-dir`／`--config`，不要另建目录。

保存保留原 device、token、instance、args、env、原生 owner、完整访问开关和服务来源，只供下次 Connector 启动使用，不启停服务。CLI 不连接目标或验证远端身份，需填写同一原 Yuki 的实际新地址；保存成功不证明新地址已连通。Desktop 的「設定 → 這台電腦」提供同一原连接器地址操作；「設定 → 連線」里的客户端地址独立保存，任一处改址都不自动修改另一处，也不要求两处使用相同 URL。

需要立即应用新地址时，可在桌面明确停止后再启动电脑连接，或沿下文用户服务命令停止再启动原服务。停止 Connector 可能取消它持有的本机 Shell，不能当作无影响的热迁移；Codex daemon 和其他原生 owner 仍按各自生命周期处理。保存时原服务停止就继续停止，原连接在线也不代表已经走新地址。

journal 按原 `device_id` 归属。新版本沿原初始化路径识别属于同一设备的旧 `[url, device_id]` namespace，仅转换旧归属表示，原操作、事件、执行 ID 和回执继续使用；不同设备不能认领另一设备的 journal。改址不要求清 journal、清配置、重新配对或先完成所有任务。未知结果仍按原请求查证，不重新提交。另一台 Yuki 或独立设备仍使用各自安装及配对凭据；换线路不用于搬运不同服务器的授权或任务。

## 安装与显式配对

安装本次构建的独立 wheel；正式包是否已发布应查发行回执，不把源码版本当成公开发行：

```sh
python -m pip install --upgrade /path/to/yuki_agent_connector-0.10.15-py3-none-any.whl
yuki-agent-connector --version
```

公网直连使用 HTTPS／WSS，反向代理把同一服务的 `/agents/v1/` 转发给 Yuki，并允许 WebSocket Upgrade。凭据不用 URL 查询参数传递。

已有 SSH 的远程部署也可以转发服务器的 loopback 服务，不必为连接器另开公网端口。在电脑保持这条隧道：

```sh
ssh -N -L 127.0.0.1:<本机空闲端口>:127.0.0.1:<服务器服务端口> <SSH主机>
```

随后把配对地址设为 `http://127.0.0.1:<本机空闲端口>`。配对 HTTP 和后续 WS 都只连接电脑 loopback，远程一段由 SSH 加密。隧道需要在连接器运行期间保持；使用已有 SSH 身份和主机校验。代理环境中把 `127.0.0.1,localhost,::1` 加入 `NO_PROXY`。

在 Yuki 管理端为真实内部 Person 明确签发电脑控制配对码：

```sh
yuki admin client pair --person <内部PersonID> --purpose connector
```

已认证的个人入口也可通过 `POST /client/v1/link-codes` 明确提交 `purpose="connector"`。普通聊天 token 或聊天配对码不能直接用于电脑连接；平台超管和 operator 也不自动获得别人的电脑控制权。

在电脑上执行：

```sh
yuki-agent-connector pair --url https://yuki.example.com --label "家里的电脑"
```

随后在隐藏输入中填一次性码。CLI 调用 `POST /agents/v1/pair`，保存独立电脑凭据并形成对应 WSS 或 loopback WS 地址；不打印 token。自动化可用 `--code-stdin` 从标准输入交付一次性码，或显式使用 `YUKI_CONNECTOR_CODE`，用后由调用方清理该变量。一次性码只能成功兑换一次。

默认配置和 journal 位于当前 OS 用户的数据目录，配置文件使用用户私有权限。所有命令支持在子命令之前指定 `--data-dir` 和 `--config`。一个安装目录保存一份已配对设备配置及其 journal；同一设备换址沿上面的 `server` 操作，不创建新 namespace。删除配置后重新配对会生成新设备 ID，不能靠 MAC 找回原设备，也不能通过复制另一安装的凭据搬运未决操作。

## 选择原生实例

实例指定电脑上真实安装的程序和 profile，默认任务目录可省略。程序路径、环境和 owner endpoint 留在电脑配置中，不作为模型工具参数传输。每个实例使用自己的稳定本地 ID，同一安装可登记多个 profile。目录用于任务上下文，可由单次任务覆盖；它不是 Yuki 的文件访问白名单。

Codex 发现覆盖 Windows 注册应用、PATH 原生程序、当前活动 npm 包，以及已安装 daemon 包的 `current/codex-package.json`。登记时保留安装来源，正常升级后重新解析该来源的程序；不枚举旧 release 或 npm 升级残留。手动路径仍按原路径处理；修复写死旧版本的实例时，在原实例中明确选择发现的安装，不换 device、instance 或原生 owner。

启动参数按字符串数组保留，空格与空参数不作为 shell 语法拆分。编辑未提供 `args` 时保留原参数，显式空数组才清空。本机状态投影供桌面编辑这些设置，不把参数加入云端 Agent 目录或诊断导出。

```sh
yuki-agent-connector instance add --label "Codex 日常账号" --driver codex --command /path/to/codex
yuki-agent-connector instance list
yuki-agent-connector doctor
```

Windows 的 `--command` 使用实际原生 `.exe` 路径，例如 `--command "C:\path\to\codex.exe"`；只有需要默认任务目录时才提供 `--cwd`。0.4.3 的默认 Codex 连接先调用所选安装支持的官方 daemon start，再经 `app-server proxy` 连接原 OS 用户／`CODEX_HOME` 的目标；已有原目标可用时复用，不把启动命令的退出码当成否定真实连接的门槛。后续断线恢复不重复启动准备，Yuki 不主动更新或重启 daemon。显式 `--socket` 或 `--endpoint` 只连接指定目标，不另起默认 daemon。proxy 从用户主目录启动，不依赖项目仍存在；相对 profile/socket 只在本次子进程中按原实例目录解析，原配置不改。已有会话按原 ID 与可确认的原来源恢复，不把另一 profile 的结果认作旧回执。

桌面显示的 Codex 桌面应用、后台服务安装包、npm 是程序来源，不是三种连接模式或运行状态；来源相同也不能单凭名称证明当前账号/会话。Claude Code 的 npm 安装由连接器随附的 SDK 调用所选 CLI，不要求用户另装 SDK或预先打开窗口。三类 Agent 保各自原生协议，电脑在线、找到程序、原生认证和实际任务成功分别核对。

Claude 使用已安装的真实 CLI：

```sh
yuki-agent-connector instance add --label "Claude" --driver claude --command /path/to/claude
```

连接器通过官方 Claude Agent SDK 指定这个 CLI，使用原生 preset 和用户／项目／本地设置。Windows `.cmd`／`.bat` 不能冒充原生 CLI。SDK 管理的新执行或明确 resume 与任意接管一个正在运行的独立 Claude 终端不同，工具按真实能力返回结果。

`discover --driver claude --json` 只读发现真实原生 Claude Code 程序；普通 `discover --json` 仍默认 Codex。候选包含 driver，编辑已有实例保留原 driver、args、env、socket、endpoint。Claude 的 `diagnose --instance ID` 从主目录调用原 CLI 的 `auth status`，不要求原项目仍存在；相对 `CLAUDE_CONFIG_DIR` 按原实例目录解析，仅对本次诊断派生绝对值以保留原 profile。诊断只报告是否就绪或需登录，不返回账号正文或发起模型任务；原生 CLI 太旧或诊断失败按实际问题报告。[原生命令说明](https://code.claude.com/docs/en/cli-reference)。

通用 ACP 使用明确安装的程序及参数：

```sh
yuki-agent-connector instance add --label "ACP Agent" --driver acp --command /path/to/acp-agent --cwd /path/to/project
```

按该程序说明逐项添加`--agent-arg=...`，不统一补`--stdio`；桌面每行一个参数，空行也会传入，不需要时移除。文件与终端回调在这台电脑执行。各 Agent 的 list／load／resume／steer 等能力以实际协商为准，不支持时不暗中改成取消重启或新建会话。

`discover --driver acp --json`（0.10.0 起）按内置清单 [`acp_agents.json`](../../packages/yuki-agent-connector/src/yuki_agent_connector/acp_agents.json) 只读查找常用 ACP Agent（Antigravity `agy acp`、Gemini CLI `gemini --acp`、OpenCode `opencode acp`、`claude-agent-acp`、`codex-acp` 等 16 项），候选带 `args`（进入 ACP 模式的参数）、`agent`、`name` 与 `channel`（`homebrew`、`npm`、`nvm`、`fnm`、`volta`、`mise`、`asdf`、`pnpm`、`bun`、`user`、`app`、`path`，只用于显示）。查找目录与 Codex、Claude 共用：PATH、`~/.local/bin` 等用户目录、Homebrew、npm 全局前缀（`NPM_CONFIG_PREFIX` 或 `~/.npmrc` 的 `prefix`，不运行 npm）、nvm／fnm／mise／asdf 的每个已装版本（新版本在前）、pnpm、Windows 的 `%APPDATA%\npm`、WinGet 链接与 scoop，以及清单项自己的安装目录（如 `%LOCALAPPDATA%\agy\bin`、`~/.opencode/bin`）和 macOS `.app`。扫描不启动任何程序。记录的是找到的路径本身（Homebrew 的 `/opt/homebrew/bin/agy`），不是解析后带版本号的 Caskroom 路径，`brew upgrade` 后实例仍可用。Windows 上 npm 安装的 Agent 只有 `.cmd`，候选改为 PATH 上的 `node.exe` 加包内 `bin` 脚本（来源 `npm-node:<bin>:<包目录>`，升级后按包重新解析脚本），`.cmd` 仍不能选；找不到 `node.exe` 就没有这个候选。`instance configure` 带 ACP 候选时取候选的参数，请求显式给 `args` 时以请求为准。

ACP 驱动启动 Agent 时把命令所在目录放在 PATH 最前：npm、Homebrew 与 Node 版本管理器把 `#!/usr/bin/env node` 脚本和它的 `node` 装在同一目录，而 Desktop 启动的连接器 PATH 只有系统目录。ACP 的 `diagnose --instance ID`（0.10.0 起）只做 `initialize`（20 秒内），返回 Agent 名称、版本、协商的协议版本与 `auth_methods`，随后结束进程，不建会话；找不到程序为 `native_not_installed`，协商结果不是 v1 为 `native_protocol_unsupported`，进程退出、超时或不是 ACP 为 `native_diagnostic_failed`（带 `error_type`）。`available: true` 只表示握手成功，不表示已登录、有额度或委派可用；未登录在第一次建会话时报 `native_login_required`。连接器只讲 ACP v1（SDK `agent-client-protocol` 1.1.0）；v2 仍是 Preview，暂不接入（[任务书](../history/2026-12/Yuki-ACP本机Agent扫描与Antigravity接入任务书-2026-12-01.md)）。

`doctor` 沿各驱动检查原生目标，不发模型任务；默认 Codex 会先准备其官方 daemon，ACP 可启动所选协议程序握手，Claude 用原CLI核认证状态。它不证明模型额度、实际执行或端到端委托已验收。Desktop 保存/删除后沿原设备状态通道刷新，0.4.3 按实例套用变化，不重启其他 Agent、Shell 或文件传输。独立 CLI 的文件变更在后续状态请求或重连时读取；旧运行版本由其原服务重新加载，桌面只报告尚未同步，不接管或自动重启它。

`instance configure`通过JSON的`create:true`与原调用方分配的ID一次新增，编辑仅提交实际变化字段；未传值不重写原配置。`instance remove ID`移除本机条目及加载后的当前候选，不删除原设备、原生数据、任务回执或停止其他工作。设备安全页的“移除”复用原撤销授权并隐藏已撤销电脑，历史仍归原Person；设备撤销后不再发远程控制。

Desktop 可以先登记原生安装并选择已有会话，不要求先选新项目。`instance configure` 的 JSON 和 `instance add` 都可省略 `cwd`：已有实例沿用原目录，新实例使用 `Instance` 原本的用户主目录默认值；只有显式选择目录才修改默认值。Claude／ACP 的会话目录仍按各自原生语义处理。登记和读取目录都不创建原生 thread。`status --json` 只读输出实际 `data_directory` 和安全元数据，不输出 token、env、owner endpoint 或 journal 正文。

由发现候选登记的 Codex 按原安装来源跟随正常程序升级。`discover --instance ID --json`只读解析该原实例当前路径，不启动原生程序或改配置。只改名称不顺便换程序、profile或原请求来源；明确选择候选或手工路径时才更新该字段，原来源消失则报告事实，不自动选另一安装。

`status --json` 的 `protocol` 是本机 Connector 协议，`GET /agents/v1/devices` 的 `min_connector_protocol`／`connector_protocol` 是服务器接受的协议范围。本机协议低于下限时更新连接器，高于上限时更新 Bot；服务端的 `unsupported_connector_protocol` 拒绝与撤权分别诊断，不改写原操作、原会话或登录。原生实例的 `status`／`error_type` 与 OS 服务是否运行、服务器设备是否在线是不同事实，不能互相代替。

真实连接和断开会发布现有的可丢弃刷新提示，Desktop 收到后重新读取目录；这个提示不是数据库回执，不增加 revision 或持久事件，也不通过定时轮询维持状态。

## 查询本机 Codex 额度

电脑所有者私聊发送 `/ai admin agent` 取得本人实例编号，再用 `/ai admin agent limits <实例ID>`。也可以让 Yuki 调 `yuki("agent limits <实例ID>")`。查询该实例的默认连接，不能用超管或借用权限代查。群消息、计划任务和自主唤醒都不触发查询。此处的实例编号是 Bot 目录里的编号，与本机 CLI 的 local ID 不同。

既有设备协议下，连接器按实例声明只读 `rate_limits` 能力。旧连接器未声明时提示更新。连接器只在请求时向该实例原生 owner 发 [Codex app-server 的 account/rateLimits/read](https://developers.openai.com/codex/app-server/#rate-limits-chatgpt)，不创建线程、发模型请求、轮询或读登录文件。按 `rateLimitsByLimitId` 中每组主次窗口报告，旧版只返回 `rateLimits` 时读单组。连接器只回传计量组标识、窗口字段、服务端限额状态和获取时间。错误不带原文和账户资料。

剩余百分比按 Codex 已取整的已用百分比折算，服务端明确返回的限额类型与普通用量是否可用另列。时间含时区。新请求重查，旧回执只反映当时读到的值。未报告、查询失败和余额为零各自展示。本机登录与 [Yuki 的 ChatGPT 订阅](../architecture/model-providers.md#官方用量和本机-codex)各自独立。

## 前台与用户服务

```sh
yuki-agent-connector run
```

前台连通后可安装独立用户服务：

```sh
yuki-agent-connector service install
yuki-agent-connector service start
yuki-agent-connector service status
yuki-agent-connector logs --lines 60
```

Windows 使用当前用户的 Task Scheduler，登录后运行，不使用 SYSTEM、提权或保存 OS 密码。Linux 使用 `systemd --user`，macOS 使用用户 LaunchAgent。它们使用同一 CLI 和配置，没有第二套桌面驱动；退出桌面窗口不会结束独立用户服务。Windows 注销和无用户会话的行为不能冒充常驻系统服务。

```sh
yuki-agent-connector service stop
yuki-agent-connector service uninstall
```

卸载服务不删除配置、journal、原生登录或用户会话。断网只断开传输，原生执行继续；停止连接器进程、OS 重启、原生 owner 退出是不同生命周期。Codex 停止客户端／proxy 不等于停止用户 daemon。Claude SDK／ACP 自己启动的进程依其真实生命周期处理，不套用 Codex 的存活结论。

## 桌面监督与状态行

`run --desktop-stdin` 时连接器在 stdout 每行写一个 JSON 对象，供 Desktop 解析；普通 `run` 与用户服务不写。每行都有 `type`，Desktop 忽略不认识的 `type` 与非 JSON 行（例如配置错误时原有的 `{"problem": ...}`）。连接状态行如下，同一状态连续出现只写一次（0.5.0 起另有[叫停、活动与权限行](#叫停活动与权限行)）：

```json
{"type": "state", "state": "connected"}
{"type": "state", "state": "disconnected", "reason": "http_502"}
{"type": "state", "state": "authorization_lost"}
{"type": "state", "state": "protocol_unsupported"}
```

- `connected`：握手成功并已发送 hello。
- `disconnected`：建连失败或连接关闭，随后自动重连；`reason` 为 `http_<状态码>`、`close_<关闭码>[:<原因>]`、`connection_lost` 或网络异常类型名，只是诊断信息。
- `authorization_lost`：握手得到 HTTP 401/403（凭据被撤销或无效）。连接器停止重连但不退出，原生 owner 保持运行，直到 Desktop 关闭 stdin。
- `protocol_unsupported`：服务端以 1008 + `unsupported_connector_protocol` 关闭。连接器停止重连但不退出，需更新较旧的一方。

授权丢失只认握手 401/403；其他握手状态（502/503/404/421/426 等）按 websockets 自带退避重试（初始 0–5 s 随机，之后 3.1 s 起按 1.618 倍增至 90 s），握手后的任何关闭（1011、其他 1008、4xxx）都重连。连接内部出现未预期异常时，`connector.log` 记录完整栈后进程以非零码退出，由 Desktop 退避重启；重启后进行中的终端与原生操作仍按 journal 规则为 `unknown`，不重派。每次状态变化同时在 `connector.log` 记一行 `connector_state <状态> [reason=…]`，可与服务端 `connector_connected`／`connector_disconnected` 日志对时。

### 叫停、活动与权限行

0.5.0 起 stdin 也有内容：Desktop 每行写一个 JSON 对象，EOF 仍表示停止运行。只认下面两种行，其他 `type`、空行和无法解析的行一律忽略：

```json
{"type": "control", "holder": "owner"}
{"type": "control", "holder": "none"}
```

`owner` 是 Desktop「停止」，`none` 是「繼續」。叫停标志只在连接器内存里（不写配置、journal 或服务端，也没有 CLI），所以 Desktop 每次拉起子进程后立即写一次当前 holder，重启不丢叫停。

stdout 新增三种行，不改变状态行的形状：

```json
{"type": "control", "holder": "owner", "since": "2026-11-10T08:00:00.123456Z", "reason": "desktop"}
{"type": "activity", "tool": "computer", "action": "click", "mode": "background", "phase": "start"}
{"type": "activity", "tool": "computer", "action": "click", "mode": "background", "phase": "end"}
{"type": "permissions", "screen": true, "input": false}
```

- `control`：启动时写一次（`holder:"none"`、`reason:"start"`），之后每次变化写一行。`reason` 为 `desktop`（stdin）或 `resume`（模型调用 `computer(action=resume, device)`）；本人在电脑上的输入只让 Yuki 让出，不改 holder、不写行。`since` 是 UTC ISO-8601。
- `activity`：`computer`／`browser` 每个真正执行的非读动作前后各一行，失败或异常也有 `end`；读动作（截图、快照、`resume`）和执行前就被拒绝的动作（`control_held`、`owner_active`、权限、锁屏、参数错误等）不写。0.6.0 起 `computer` 的行带 `mode`：`background` 为按窗口后台投递（不动本人光标与前台），`foreground` 为整屏全局输入；没有 `mode` 的旧行按前台理解。0.7.0 起 `end` 行另带 `route`（这次实际走过的投递途径：`global_input`、`window_events`、`accessibility`，按发生顺序去重）。Desktop 据此显示“Yuki 正在操作（背景／前台）”。
- `permissions`：启动时写一次，此后预检结果变化时写（每次 `computer` 动作与每 5 秒各读一次预检）。macOS 为 `CGPreflightScreenCaptureAccess`／`CGPreflightPostEventAccess` 的结果，Windows 两项恒为 `true`；不支持屏幕的平台（Linux、macOS 14 以下）不写。权限或显示器列表变化时（0.10.3 起含显示器热切换）同时把新的 `device_capabilities.computer` 发给服务端。

## 屏幕与 Yuki 专用浏览器

依据[统一 Computer Use 与 Browser Use 任务书](../history/2026-11/Yuki-统一ComputerUse与BrowserUse任务书-2026-11-09.md) §5.5、§5.7、§5.8 的阶段 3a 与 3b，实施与验证见[3a 记录](computer-browser-device-3a-20261110.md)与[3b 记录](computer-3b-20261110.md)。两工具都需要本机完整访问（截图同样算），关闭时返回 `full_access_disabled`。命令 ID 即模型调用键：输入动作先写连接器 journal，同键重试返回原回执，执行中崩溃为 `unknown`，绝不重派；读动作不写 journal，重试即重读。

**屏幕（`computer`）**：只在 macOS 14+ 与 Windows 声明 `device_capabilities.computer = {screen, input, displays:[{id, bounds, scale, primary}], windows}`（`windows: true` 自 0.6.0 起，表示支持按窗口后台操作），`get_environment(device)` 与 Client API 设备列表透出它。macOS 用 ScreenCaptureKit 截图（失败时退回 `CGWindowListCreateImage`），用私有事件源 `CGEventPost` 输入；Windows 用 GDI 截图、GDI+ 编 JPEG、`SendInput` 输入，进程为 per-monitor-v2 DPI。截图在来源处按服务端传来的 `max_dimension`／`max_pixels` 产出最终尺寸的 JPEG，经文件传输的读／释放循环回到服务端，释放即删除。`x,y` 是本次所附图像的像素，执行时按当下的显示几何换算（Retina、DPI、副屏负坐标），`display` 选显示器，省略为主显示器。截图（含 `resume`）都返回 `windows:[{id, app, title}]`：macOS 为 ScreenCaptureKit 中 layer 0、有标题的窗口（`id` 为 CGWindowID），Windows 为可见、有标题、非工具窗口且未被 DWM 隐藏的顶层窗口（`id` 为 HWND），都不含连接器自己。

**按窗口（`window`，0.6.0 起）**：截图只截该窗口（macOS ScreenCaptureKit 单窗口过滤器，Windows `PrintWindow(PW_RENDERFULLCONTENT)`），被遮挡也是它自己的画面；`x,y` 相对该窗口图像，执行时按窗口当下的位置与倍率换算；结果带 `window`、不带 `display`。输入只投给该窗口，不动本人光标、不改前台、不还原或抬起窗口，回执仍只是 `submitted` 加该窗口的新截图。macOS 先在**该窗口自己的**无障碍子树里找包含该点的最小元素：点击输入框设 `AXFocused`（读回不生效时在该点盖章点击）、可按的元素 `AXPress`、右键 `AXShowMenu`；没有可用元素时以及双击、移动、拖拽、滚轮，用投给该进程、带窗口字段的“盖章”鼠标事件（未公开字段与 `CGEventSetWindowLocation`，Cua 的做法）；`type`／`key` 先对该窗口设 `AXMain`（让它成为该 App 的键盘窗口，不激活 App；0.6.2 起，此前按键会落进同一 App 当时的键盘窗口，备忘录里 `cmd+n` 还会让它自己跳到前台），再用 `CGEventPostToPid` 投给该进程，落在该窗口的焦点；给 `x,y` 时先聚焦该处输入框。向 Electron／Chrome 投递前对该 App 设一次 `AXManualAccessibility`（打开网页无障碍树，最多等 4 秒）。Windows 只经 UI Automation：在该窗口子树里找元素，`click` 用 Invoke／Toggle／SelectionItem／ExpandCollapse，`scroll` 用 Scroll，`type` 需给 `x,y` 指向可写输入框，文字接在原值之后；`key`、双击、右键、移动、拖拽在 Windows 窗口模式不支持。CI 实测：经典 Win32 控件经 UIA 操作后目标窗口会被激活到前台（光标不动），实机是否如此待确认。macOS 上窗口不在本人当前的桌面空间（另一个 Mission Control 桌面、本人全屏 App 之外）时只能截图，任何输入都返回 `device_not_supported`（0.6.1 起；那里 AX 看不到它、盖章事件送不到，按键会让 App 新开窗口并抢到前台）。后台送不到时返回 `device_not_supported`，**从不自动改用前台**，模型可省略 `window` 改用整屏。按窗口操作在 macOS 上截图也需要辅助功能权限（读最小化状态）。

| 失败 | 何时 |
| --- | --- |
| `screen_permission_required`／`input_permission_required` | macOS 未授予屏幕录制／辅助功能（授权给 Desktop 所在的 Yuki.app）；不投递任何事件 |
| `display_locked` | macOS 锁屏或显示器休眠 |
| `display_unavailable` | 给出的 `display` 不在当前显示器列表里；省略 `display` 时为此刻没有可用的显示器（0.10.1 起：macOS 仍列出但已离开的显示器——尺寸 0、无当前模式——不算显示器）。不投递任何事件，回执为 `failed` |
| `desktop_unavailable` | macOS 控制台是其他用户或登录窗口；Windows 输入桌面不是 `Default`（锁屏、UAC） |
| `target_elevated` | Windows 目标窗口所属进程完整性级别高于连接器（UIPI 会静默丢弃输入） |
| `owner_active` | Yuki 上一次截图或输入之后出现了非 Yuki 输入（给 `window` 时还要求该窗口所属 App 是本人的前台 App 或在本人指针下）：等本人停手 1.5 秒（最多 10 秒）后拒绝，输入没有执行；重新截图后重试 |
| `window_not_found`／`window_unavailable` | 给出的窗口不存在或已关闭／已最小化或不可见（以系统状态为准，不靠截图像素）；Yuki 不还原窗口 |
| `control_held` | 本人在 Desktop 按了「停止」（叫停中） |
| `device_not_supported` | 0.7.0 起附事实原因 `cause`：`platform`（Linux、macOS 14 以下）、`off_space`（窗口不在本人当前桌面空间）、`no_background_route`（平台没有这种后台途径）、`no_control_at_point`（Windows 落点没有 UIA 控件）、`no_focused_field`（Windows 后台输入没有可写输入框）、`no_accessibility`（该窗口读不到无障碍信息）；服务端另给 `connector_outdated`（旧连接器缺少本次用到的能力，命令不发出）与 `own_computer_only`（`paste`、`wake` 等只属于 Yuki 自己的电脑）。`reason` 已是回执协议的派发事实，所以用 `cause` |
| `coordinate_out_of_range` | 0.7.0 起：坐标超出本次截图的像素范围（或 `scale=1000` 时超出 0–1000），附 `coordinates`、`width`、`height`；在任何输入之前拒绝，回执为 `failed` |
| `element_stale`／`element_not_visible` | 0.7.0 起：节点 id 已失效（同一窗口重新列出、节点销毁、连接器重启），附该窗口的新列表；节点当前不在画面内，附 `bounds`；都不执行，也不改按坐标点击 |

**Computer Use（0.7.0，[任务书](../history/2026-11/Computer-Use任务书-2026-11-15.md)）**：`device_capabilities.computer.features` 列出本机真实可用的新能力 `scale`、`zoom`、`elements`、`modifiers`、`triple_click`、`middle_click`、`key_repeat`、`route`、`cursor`。服务端把调用实际用到的新动作或参数与它对照，缺少就以 `device_not_supported`／`connector_outdated` 拒绝且不发出，0.6.x 不会静默忽略 `scale`、修饰键或 `element`；只用旧参数的调用照常发给旧连接器（截图尺寸改由服务端的 `COMPUTER_SCREENSHOT_*` 决定，旧连接器立即生效）。
- 坐标与回显：`x,y,x2,y2,region` 是本次所附图像的像素，传 `scale=1000` 时两个轴按 0–1000；越界以 `coordinate_out_of_range` 失败。输入结果回显 `point`（`point2`）、`scale`、`route` 与 `hit`（投递前落点控件 `{role,name}`：前台用系统级命中测试，macOS `AXUIElementCopyElementAtPosition`、Windows UIA `ElementFromPoint`；后台用该窗口自己的子树；在独立线程里最多等 0.5 s，超时或取不到就省略，不影响投递，也不占用输入的时间；带 `element` 时同样是实际落点的命中测试）；全屏截图回显 `cursor`（macOS 截图本来带指针，Windows 用 `DrawIconEx` 把指针画到缩放后的图上；按窗口截图不画）。
- 动作：点击类、`drag`、`scroll` 的 `text` 是这一次按住的修饰键（macOS 写进事件 flags；Windows 与点击、按键、滚动在同一批 `SendInput` 里按下和抬起，drag 时与鼠标按下同批、与抬起同批并在 `finally` 释放；`SendInput` 只插入一部分时补发已按下的键和鼠标键的抬起）；前台 `type`／`key` 给 `x,y` 时先在该处点击使其成为焦点；`triple_click`（macOS clickState 1→3，Windows 一批三次点击）、`middle_click`（macOS other-mouse，Windows 中键）、`key` 的 `repeat`（1–100，每次都检查 Desktop「停止」，中途叫停按已发送报 `unknown`）。按键与修饰键语法在共享模块 `actions.py`，未知键、未知修饰键在输入前 `invalid_arguments`。
- `zoom`、`elements` 是读动作：不写 journal，同键重试重新读取。
- `zoom`：`region` 按整张截图坐标，macOS 用 ScreenCaptureKit `sourceRect`（显示器与单窗口过滤器都按点、左上原点），Windows 对子区域 StretchBlt，窗口 `PrintWindow` 后裁剪；只缩不放。读动作，叫停期间照常可用。
- `elements`／`element`：`elements(window)` 列出该窗口的无障碍节点（macOS AX 子树，Windows UIA 控件视图），每行 `- role "name" [<window>.<tag>e<n>] (x0,y0,x1,y1)`，边界按该窗口图像（或 `scale=1000`），只列可见、非零尺寸的节点，无名纯容器去掉自己保留子节点；节点 id 按窗口只认最近一次列表，存在连接器进程内存中。点击、移动、拖拽起点、滚动、`type`、`key` 可传 `element`（与 `x,y` 互斥）。id 带着窗口：省略 `window` 时按该窗口执行，结果附该窗口图，走该窗口的后台途径，绝不落到本人当前的前台应用。执行时重读当前边界，单击左键且没有修饰键时先走无障碍动作（AXPress，UIA Invoke／Toggle／SelectionItem），否则按中心点经该窗口的后台途径投递（Windows 没有途径时 `no_background_route`）；按下或聚焦时节点才失效的报 `element_stale`；`type`／`key` 先聚焦该节点（Windows 后台为记住该节点的 Value，文字接在原值之后）。窗口不在本人当前桌面空间时 `elements` 也是 `off_space`。
- Windows 后台没有修饰键、三击、中键、按键、移动、拖拽的途径（`no_background_route`）；macOS 后台带修饰键、三击或中键时跳过无障碍动作，用带窗口标记的事件（`route: window_events`）。

**让出**：Yuki 的每个合成事件都带标记（macOS `kCGEventSourceUserData`、Windows `dwExtraInfo`）。每次全局输入前比较两件事实：最近一次输入时刻（macOS 对按键按下、鼠标键按下、拖拽与滚轮分别读 `CGEventSourceSecondsSinceLastEventType(CombinedSessionState)` 取最近一次，含屏幕共享与远程控制，只移动指针不算；Windows `GetLastInputInfo`，含远程桌面与指针移动），与 Yuki 上一次截图或 `computer` 输入（或 `resume`、Desktop「繼續」）结束的时刻；前者更晚即为本人在用电脑。这时 Yuki 不投递任何事件，等本人连续 1.5 秒没有输入（最多 10 秒），然后以 `owner_active` 拒绝这次输入——画面可能已变，模型重新截图后按新图重试；截图推进基准，所以重试照常执行。截图与快照从不等待；`browser` 不碰光标，不让出。按窗口的后台输入不碰光标，只在真正冲突时让出：该窗口所属 App 是本人的前台 App（`lsappinfo front`／`GetForegroundWindow`），或本人指针下的窗口属于它，并且基准之后有本人输入；投给其他 App 的后台输入不等待。后台事件不推进系统的输入计时，不会让 Yuki 自己的下一次输入让出。

**叫停**：只有 Desktop「停止」置 `holder=owner`。叫停期间 `computer` 与 `browser` 的所有输入都是 `control_held`，截图与快照照常可读。恢复只有 Desktop「繼續」与 `computer(action=resume, device)`，后者服务端只按设备归属本人核验。

**浏览器（`browser`）**：连接器找已安装的 Google Chrome（Windows 注册表 `App Paths`、Program Files、LocalAppData；macOS `/Applications`、`~/Applications`；Linux `PATH`），找不到返回 `browser_unavailable`，不下载浏览器。profile 在连接器数据目录 `chrome-profile/`，下载在 `downloads/`；参数 `--remote-debugging-port=0 --no-first-run --no-default-browser-check --disable-backgrounding-occluded-windows --disable-renderer-backgrounding --disable-background-timer-throttling`。先连该 profile 的 `DevToolsActivePort`，失败才启动；Chrome 在新会话（macOS／Linux）或 `CREATE_BREAKAWAY_FROM_JOB`（Windows）中启动，连接器重启不关闭它；本人关闭后下一次动作重新打开。CDP 驱动与 Yuki 环境共用 `cdp.py`，在连接器的一个线程里长驻。

**风险（已接受）**：`--remote-debugging-port` 让本机任何进程都能连接这个 Chrome 并完全控制它。该 profile 只有 Yuki 打开过的页面与在其中登录的账号，不含本人日常 Chrome 的登录态；本人不要在 Yuki 专用 Chrome 里登录不希望本机其他程序能读取的账号。

## 代理与凭据

服务器 WSS 使用标准代理环境和系统选择，原生程序继承当前 OS 用户的环境。可在前台启动前设置 `HTTPS_PROXY`／`ALL_PROXY`、`NO_PROXY` 和实际 CA 变量；例如将 HTTPS 代理指向本机 Mihomo 的真实端口。端口取用户现有配置，程序不写死代理地址。

原生 Codex owner 的本地连接不走公网代理。服务器地址需直连时，把实际主机加入 `NO_PROXY`。用户服务与临时 shell 的环境不同：Linux／macOS 安装器保存其明确支持的原用户环境，Windows 服务按当前用户会话环境启动；修改代理后核服务的真实环境并重启，不能凭当前终端能访问就声称服务已生效。

不要把 Codex／Claude API key、登录文件或 connector token 发到聊天里。实例目录只展示名称、类型与能力；本机原生认证继续留在原程序的用户存储中。

## 状态、断线与原执行

多个委派可以属于同一项工作。回答设备问题时，Desktop 与 Main 竞争同一个原问题，服务端按实例、原操作或会话、连接和问题标识在登记答复时核实已有接纳。已被处理的问题不会再派发，明确未成功的答复仍可按实际状态处理。断线后的未知回执沿原操作查证。移交会话后，旧命令仍可按原调用查询。暂停父项保留已派发的运行，交还关系也不会取消用户的原生任务。

工具目录返回内部 device／instance／session／execution ID；本地名称、路径和 native thread ID 不用于重建人物或执行归属。一个 Person 可从 QQ、TG、App 或 ACP A 查询本人获准的原操作，各入口的公共聊天历史仍分开。

`list/get` 只查询；`watch` 仅指定 session 时持续监督该会话，指定 execution 时只监督该轮；`prompt/queue` 委托新输入；仅支持 `steer` 的驱动可纠偏指定活跃执行。[原生 Claude](../../packages/yuki-agent-connector/src/yuki_agent_connector/drivers/claude.py) 用 `queue` 追加输入，具体在哪个回合取用由 CLI 决定。`respond` 回答原问题；`cancel` 定向取消；`detach` 结束监督。detach、Work 完成、聊天重置和断网都不能顺手关闭用户整个 daemon 或其他会话。

确认丢失后按原 operation／run 查询。unknown 不代表未执行，不换 ID 重发。所有改动类动作登记后立即返回，写出由服务器承接，设备的回执作为可重传事件到达并在结算后 ACK（协议 5，见下文 0.9.0 一节），设备不读不答也不会占住 Yuki 的工作。设备离线或确认没有原记录时，显式释放只解除 Yuki 的所属关系（回执 `released_without_device`），原生状态保持未知。

`list` 与会话级 `get`（不带 operation_id）是在线只读查询：目录与历史能读到什么取决于驱动。通用 ACP 的会话级 `get` 只给当前持有的会话或执行状态，回传 `history_available: false`，不加载原生历史。在线读会等设备回复，设备连接断开时随之失败。所以“不占住工作”的承诺覆盖所有改动类动作和按原 operation 的查询，不覆盖这两种在线读。查证设备重连后的回执丢失只按原 ID 进行：控制动作只在目标仍未结算或发起它的 Work 仍未结束时读回，之后保持未知回执；设备对原 ID 答 not_found 只作为这条连接上的诊断显示，连接结束即失效。

Claude（连接器 0.8.0 起）每条输入用自己的 UUID 写入并开启 `--replay-user-messages`；CLI 取用这条输入时回放同一 UUID，才算接纳，prompt 返回只表示已写入（`submitted`）。prompt 只接受空闲会话，会话正执行自己发起的回合（例如后台任务完成通知）或已有输入排队时直接返回冲突。`queue` 追加一条输入，落点由 CLI 决定：它在当前回合的下一个工具边界并入（回执 `disposition: merged_into_running_turn`，只告知这条追加的去向，不转交该回合的结果、问题或控制），或在回合结束后开启新回合（`started_new_turn`，归追加它的操作）；挂起的权限请求会让它一直排着。这不是 steer：Claude 不能把输入绑定到指定回合，也不能撤回排队中的单条输入（interrupt 只停止当前回合，排队输入随后仍会执行），对排队输入的 cancel 返回 `queued_input_not_withdrawable`。行为依据 2026-11-18 在隔离目录用 Claude Code 2.1.311 做的实测；连接器启动时读取 CLI 的 `-v`，低于 2.1.311 时不声明 prompt／queue（返回 `cli_outdated` 并说明原因），查询与控制照常。子代理的帧（带 `parent_tool_use_id`）不算 CLI 自行开启的回合。还排在 CLI 里的输入，其操作被 detach 后，它开启或并入的回合不归任何操作；回合的所有接收者被 detach 后，仍挂起的权限请求转为只含元信息的无主等待。写入的 prompt 并入 CLI 自行开启、无主的回合时，该回合余下的结果归这条 prompt 的操作（`disposition: merged_into_unowned_turn`）。0.9.0 起，委派持有 SDK owner 期间 CLI 自行开启的回合归该委派的后续执行，只有 owner 被 detach 或释放之后才是无主（见下文 0.9.0 一节）；输入并入这种后续执行的回合时与并入运行中回合相同（`merged_into_running_turn`，`merged_into_execution` 为该自启回合，0.10.6 起），回合的结果、请求与任务仍只归后续执行。0.10.5 起 Claude 声明 `followup`：空闲时（没有回合或后续执行）SDK owner 消失，连接器向仍持有、未 detach 的 owner 操作报一条 `status: unknown`、`reason: native_sdk_connection_lost`，不指明执行。

没有任何操作或 watch 接收的原生等待（例如 CLI 为已完成后台任务自行开启的回合请求 Bash 权限）只上传元信息：工具名、请求 ID、SDK owner 连接 ID 与时间，不上传命令、路径或正文。会话查询的 `pending_unowned_requests` 列出仍待处理者，仅该电脑所属人物族可见；只能以 deny 回答（内容未上传，盲目允许等于批准看不见的命令），允许须在本机 Claude 中处理。回答绑定原 SDK owner 与仍挂起的原 callback，只消费一次。重要事件先进入服务器原回执和 Work 私有输入，再确认设备事件；同一事件重传不重复产生输入。高频 token 不作为持久进度洪流，原生完整上下文不灌入 Yuki 的公共历史。

Work 恢复缺失的工具结果时，按原调用派生的请求键和原 Work、action、actor 读取本地
operation 回执，包括没有 run 的 steer／respond／cancel／detach。它与公开查询共用原结果
投影，但不联网、不重新派发，也不要求设备在线或原人物仍启用。控制已接纳不等于原生任务
完成；未知保留原操作 ID，已知失败仍是失败。公开查询和新效果继续核当前权限，隐私清退
已删除的回执不从当前设备或其他操作重建。

**执行中读 ACP 正文**

委派还在执行时，先用 `get_tasks(id=委派ID)`，同时对照多份委派用 `get_tasks(parent=父项ID)`。Bot 只读该委派已经收到的事件，权限沿用原委派和授权撤销时间。连接器只把原 prompt 的公开 `agent_message_chunk` 文字送回这项委派，不转给中途加入的观察者。思考、用户输入、仅发给 assistant 的文字和工具参数都不作公开正文。

- 相邻两条具名消息的 `messageId` 不同时，上一条作为 `acp_message` 进入 `recent_messages`。同一 ID 的文字即使被工具打断，也只合并发布一次。发言可跨轮查询，按 `operation_id`、`execution_id` 和 `message_id` 区分来源。
- 遇到工具调用或更新、计划、权限请求，或消息标识出现或消失时，尚不能确认完整的新增文字合并为 `acp_preview`。例如同一消息先说「找到」，查完文件又说「两处」，两次工具前分别记录「找到」和「两处」。随后切到另一条具名消息时，才发布「找到两处」。`latest_preview` 只显示在途操作最近一段预览，后续工具活动不挤掉它。新发言或操作结束后不再显示旧预览，原片段仍可用 `view="timeline"` 回查。
- 没有消息 ID 的执行者也能在这些断点给出预览。只有连续文字、还没遇到断点时，不会逐片写库。最后一段随原 `result` 交回。预览与发言只作进展，不登记等待、不唤醒父项，也不证明完成。

这些字段沿用协议 5 的进展事件。旧连接器没有上送的正文，升级 Bot 无法补回。旧 Bot 仍能保存新版连接器的原始进展事件。

结果之后的活动与后台任务（#843）。父 Work 用 `get_tasks(id=委派ID)` 读[公开发言与最新活动](../architecture/main-agent-runtime.md#外部-agent-委派)，用 `view="timeline"` 看原事件。卡片的 `after_result` 统计父项拿到的那份结果之后到达的事件，`background` 汇总执行者公开的后台任务事实，时间线从新到旧。三种驱动能证明的不同：

- Claude（连接器 0.10.6 起）：SDK 的 `task_started`／`task_progress`／`task_notification`／`task_updated` 帧作为进度上报，只带 `native_task` 下的 task ID、类型、tool_use ID、描述（SDK 给的任务描述，后台命令可能就是命令本身）、最近工具名、用量、Claude 报的状态和 `ended`（SDK 认定这条回执结束了任务），不上传输出文件、摘要或进程列表。帧按 task ID 归首帧到达时持有会话的操作：当前回合、委派的后续执行，或空闲时的 owner 操作；该操作已 detach 时丢弃。CLI 在我们的输入尚未被取用时自行开始的回合（或只报了 running、尚未取用输入）没有确定的持有者，其间首次出现的任务不归任何操作。任务帧可以晚于所在后续回合的结果，它只送达已登记的后续操作：连接器不因此重新登记已结束的后续操作，Bot 也不为它新开后续操作。回合结果附 `background_tasks`，列出归本回合、到回合结束仍未见结束回执的任务，空列表表示没有。驱动只报告见过的帧：能证明的是 CLI 报过这个 task ID、收到过结束回执及 Claude 报的结束状态；只见过 `pending` 等非结束帧的任务不说明它执行过，未见回执的任务只是 open，不声称仍在运行，CLI 退出或 SDK 连接丢失后它会一直 open。连接器只在 SDK owner 存活期间按 task ID 记住任务的归属与描述，进程结束后即释放。
- 通用 ACP 驱动没有上报后台任务列表，`background` 为 `unknown`。回合结束之后的公开文字记入原时间线（0.10.4），计入 `after_result`，不并入下一轮。
- Codex 与 0.10.6 之前的连接器：不公开后台任务，`background` 为 `unknown`；结果之后若还有事件，同样只计入 `after_result`。

这些事实都是普通进度：不唤醒父 Work，不改委派结算，原生的 `failed` 等结束状态只说明那个任务，不说明委派失败。

设备撤销后，已有长连接也不能继续接纳新效果；已发生的原回执仍按事实保留。配对、在线、目录、原生接纳、执行终态、Work 完成和聊天送达是分别核对的事实。

## 验证范围

[`test_external_agent_bridge.py`](../../tests/integration/test_external_agent_bridge.py) 使用真实 HTTPS／WSS、临时 SQLite、真实 Work 控制和可控本机协议对端，覆盖配对、内部 ID、进度／问题／终态可靠入账、精准目标、撤销、断线与原操作恢复；它不调用真实模型或发送 QQ 消息。

运行 `.venv/bin/python -m pytest -q tests/integration/test_acp_connector_delegation_e2e.py -k public_reports`，通过真实连接器和脚本化 ACP 进程，核对两次工具之间的发言、无 ID 的预览、仅供助手阅读的文字过滤、终态与续派。产物见 `test-results/acp-connector-delegation/public-progress.json`。授权撤销和跨人读取另见 [委派进展验收](../../tests/integration/test_delegation_progress_e2e.py)。

独立包分别验证 Codex 原生 RPC、Claude SDK 解析、通用 ACP stdio 回调及 journal。真实 Codex daemon 只读验证、独立 wheel 安装、Windows 用户服务、Linux／macOS 实机、Claude 真实账户与完整服务器到本机付费执行须在交付记录中逐项报告；不把协议替身、版本号或健康检查写成这些验收已经完成。

### 显式真实 Codex 验收

[`test_local_codex_bridge_live.py`](../../tests/integration/test_local_codex_bridge_live.py) 默认跳过。需要真实付费模型验收时，在项目测试环境另装独立连接器，并显式选择用户已经运行的 Codex：

```powershell
python -m pip install -e packages/yuki-agent-connector
$env:YUKI_REAL_CODEX_TEST = "1"
$env:YUKI_CODEX_BINARY = "/path/to/native/codex.exe"
python -m pytest tests/integration/test_local_codex_bridge_live.py -q -s
```

也可显式指定 `YUKI_CODEX_SOCKET`／`YUKI_CODEX_ENDPOINT` 和结果文件 `YUKI_REAL_CODEX_REPORT`。不设置原 owner 时，由官方 proxy 解析当前 profile；测试不会启动或重启 daemon。

需要核验原生审批回传时可另设 `$env:YUKI_REAL_CODEX_APPROVE_ISOLATED = "1"`。这只授权测试构造的两条完整 PowerShell 命令：在该唯一临时目录写入带本轮随机标记的 `probe.txt`，再读回同一文件。测试核对原生请求的 cwd、单条 commandActions 完整命令和可用的普通 `accept`，使用服务器内部问题 ID 经公开 `respond` 回答；不选 execpolicy amendment，不改原用户策略，其他命令、目录、审批和用户问题一律保留失败。

该测试运行真正的 Connector／journal／CodexDriver，经隔离 HTTPS／WSS 和临时业务库，在唯一临时目录中新建自己的原生任务，写入并读回探针文件，核对工具进度、终态与原 Work 私有回执。它只清退自己的原生会话，不触碰用户已有线程；没有上述显式授权时，原生审批仍会明确报告并停止测试。使用真实模型会产生其正常调用费用。测试成功仍须分别记录版本、文件证据、原回执与原生清退结果，不代表生产服务器或真实 QQ 投递已经上线。

2026-10-23 在 Windows 上以 `codex-cli 0.163.0` 和连接器 `0.1.0` 完成一次真实模型全链路验收：原生审批经内部问题 ID 回答，隔离目录写入和读回各有一条成功命令回执，最终标记与文件内容一致，原执行终态进入原 Work 的 continuation；测试通过，耗时 34.98 秒。9 条重要事件中含 3 条工具回执，其中首次沙盒执行失败、随后精确授权后的写入与读回成功，失败事实仍保留。该次缓存字段未提供，记录为 unknown。测试只归档自己的新原生会话，未停止用户 daemon；这份记录不涵盖生产上线、真实 QQ 投递、Claude 付费执行或其他 OS 的实机服务验收。


## 0.10.14 原生回合与清理回执

观察 Claude 会话时，从忙碌变成空闲只说明会话状态。连接器等原生结果，不生成完成回执。
观察卡片用 `execution_id`、`execution_status` 分别展示原执行和状态，正文为空也能区分成功和失败。
Bot 收到本机清理的 `run_not_found` 或 `process_owner_lost` 时停止重复清理，保留进程结果未知。
设备离线、查询被拒都不证明退出。迟到的真实退出回执仍归原运行，已结束任务不会重新启动。

## 0.10.13 让别人取回文件

协议仍为 5。能往这台电脑放文件的人，也能读取和取回 `Yuki-Received` 里的文件，例如请这台电脑上的 Agent 改好的图片（见[个人客户端 API · 让别人和我的电脑互传文件](../architecture/client-api.md#让别人和我的电脑互传文件)）。两个方向是同一项授权，更新连接器后，以前给的授权自动能取。连接器用单独的 `fetch` 命令打开文件：解开链接后不在这个文件夹里的一律返回 `outside_received_folder`，不会退回到能读任意路径的 `stat`。本机「完整访问」关闭时一律拒绝。0.10.12 照常连接，放文件不受影响，只是取不了，Yuki 会说明需要更新。

## 0.10.12 接收别人放来的文件

协议仍为 5。机主可以让另一个 Person 往这台电脑放文件（见[个人客户端 API · 让别人和我的电脑互传文件](../architecture/client-api.md#让别人和我的电脑互传文件)）。文件只落在主目录的 `Yuki-Received` 下，每次传输一个子文件夹；对方只能给一个普通文件名，带路径的名字返回 `invalid_file_name`。连接器只接收，不向对方提供读取、命令或画面。文件不自动删除，由机主自己清理。本机「完整访问」关闭时一律拒收。0.10.11 照常连接，只是收不了，Yuki 会说明需要更新。

## 0.10.11 ACP Agent 的中途发言

协议仍为 5，只加事件字段。ACP Agent（如 Antigravity）运行中说给用户的文字按 `acp_message`、`acp_preview` 上报，父任务用 `get_tasks` 能看到它说到哪里；此前这些文字只在结束时随结果一起交回。仅供助手阅读的文字不上报。分段与展示规则见上文 ACP 驱动一节。0.10.10 照常连接，只是没有中途发言。需要在 Desktop 更新连接器后生效，Bot 不用另行升级。

## 0.10.10 授权不需要连接器声明

协议仍为 5。机主可以把任一已配置的实例授权给另一个 Person（见[个人客户端 API · 授权他人使用我的 Agent](../architecture/client-api.md#授权他人使用我的-agent)），是否可授权不看连接器声明，因此实例目录项不再带 `environment`，`dedicated-environment` 命令删除，`status --json` 不再有 `dedicated_environment` 与 `isolation`。0.10.9 写进配置文件的 `dedicated_environment` 在读取时忽略，下次保存配置时消失。服务器不读这些字段，0.10.9 连接器照常连接，其实例同样可授权。

[委派范围](../../src/yuki/external_agents/subtasks.py)取决于新建还是接续。新会话省略 `scope` 时按完全访问处理。接续时，无论机主或被授权人，省略 `scope` 都沿用该会话最近的范围。显式指定时，机主可另定，被授权人只能维持或收窄。原生驱动还要检查会话是否支持变更，例如收窄 Claude 的 auto 会话仍可能返回 `scope_conflict`。

## 0.10.9 只读标签页（#893）

协议仍为 5，只加字段。
设备 `get_environment` 的结果增 `browser{browser, tabs}`：Yuki 专用 Chrome 已打开的标签页
（`id`、`url`、`title`、打开它的 `work_id`）。读取时可以接上前一个连接器进程留下的 Chrome，但不会
启动 Chrome。模型因此能在第一次 `browser` 前选定已有页面，不必先省略 `tab` 失败一次；省略 `tab` 仍只选
当前 Work 打开的页面，显式选中别的 Work 的页面也不改变它的归属。Yuki 自己环境的 `get_environment`
同样增 `browser_tabs`。验证见 [#893 实验](../history/experiments/agent-os-2026-12-17/c/README.md)。

## 0.10.8 省略 tab 与已关闭 tab 分开提示（#883）

协议仍为 5，只改 `tab_not_found` 的说明文字。`browser` 省略 `tab` 时仍只选当前 Work
最近用过、由它打开的标签页，不落到别的 Work 或无主页面上；没有时的提示说明这一规则，
并照旧附全部标签页（`id`、`url`、`title`、所属 `work_id`），从中显式选 `tab` 即可继续。
给出的 `tab` 已关闭或不存在时另有一句提示。Yuki 自己的环境与本人电脑共用这份
`cdp.py`，验证见 [真实 Chromium 的标签页用例](../../tests/unit/test_computer_driver.py)，
产物 `test-results/tool-intent-873/browser-tabs.json`。

## 0.10.7 按次选择 Claude 主会话模型（#859）

协议仍为 5。支持输入的 Claude 实例声明 `model`。用户明确指定时，例如
`start_subtask(goal="复查实现", executor={"agent": "<实例 ID>", "model": "opus"})`，
新进程（包括恢复或分叉）将选择交给 Claude SDK 的 `model`，不改实例配置。省略时使用原默认。
存活进程的追加输入沿用启动选项，冲突返回 `model_conflict`。选择只约束主会话的启动参数。
用户要求包括所有子代理时用 `model_scope="all"`，需要 `model_all` 能力，当前无驱动保证。
旧连接器、Codex 与 ACP 不声明 `model`，明确指定时会收到不支持的回执。

在 `get_tasks(id=委派ID)` 核对请求、驱动接受的启动值和实际报告的模型。模型别名可能和
实际模型名不同。Claude 的 AssistantMessage 有原生 message ID 时才按请求记用量快照，
带 parent_tool_use_id 的消息沿原生工具和任务关联归原回合，无法定位的子消息不归给新回合。
子消息先到时，只在该 SDK 进程存活期间保留未关联的模型、用量和标识，收到关联帧后补记。
已见消息在回合结束后重放时仍归原执行，不开启新回合。忽略思考块和工具参数。
ResultMessage 的 usage、modelUsage、total_cost_usd 和后台任务累计量单列，覆盖范围可能重叠。
`get_tasks(id=根任务ID, native_usage=true)` 只加总能归属的请求快照，缺项保留未知。
不扫描本机会话文件，不为这些进度唤醒父任务。

验证见 [SDK 回放](../../packages/yuki-agent-connector/tests/test_claude_models.py) 和
[Bot 与 Connector 断线回环](../../tests/integration/test_claude_model_selection_e2e.py)。
产物在 `test-results/connector-stability/model-selection.json` 和
`test-results/delegation-models/claude-sdk.json`，使用受控 CLI 对端，无付费调用。

## 0.10.6 Claude 后台任务帧归原回合（#843）

协议仍为 5，不加能力声明。Claude 驱动把 SDK 的四种 task 帧作为进度上报，只带 `native_task` 下的结构化字段（含 `ended`），按首帧到达时持有会话的操作归属，结果附 `background_tasks`（见上文“状态、断线与原执行”）。后续回合结果之后的任务帧不再让连接器重新登记该后续操作，实例改配置时旧驱动能按时停下。排队输入并入已归后续执行的自启回合时只得到并入回执，结果与请求不再双投。SDK owner 结束后不再保留任务描述。旧 Bot 把它们当普通进度保存；Codex、ACP 驱动不变。

验证：[`test_claude_native_tasks.py`](../../packages/yuki-agent-connector/tests/test_claude_native_tasks.py) 用真实 SDK 解析与确定性 transport，覆盖回合内外、CLI 自行开启的后续回合、排队并入（含并入已持有的后续回合）、输入未取用或已 detach 时的无主回合、SDK 退出后释放任务记录、detach 后丢弃与不上传的字段，产物 `test-results/connector-stability/claude-native-<场景>.json`（5 份）。Bot 侧见 [`test_claude_observability_e2e.py`](../../tests/integration/test_claude_observability_e2e.py)（真实 Bot、连接器与 Claude 驱动，CLI 为确定性 stream-json 对端）、[`test_external_agent_observability_e2e.py`](../../tests/integration/test_external_agent_observability_e2e.py)、[`test_delegation_result_review_e2e.py`](../../tests/integration/test_delegation_result_review_e2e.py) 与 [`test_acp_connector_delegation_e2e.py`](../../tests/integration/test_acp_connector_delegation_e2e.py)，产物 `test-results/external-agent-observability/<执行者>-<场景>.json`。未用真实 Claude 账户或付费模型。

## 0.10.5 Claude 声明 followup，空闲 owner 消失时告知持有者（#844）

协议仍为 5，`followup` 是可选能力声明，旧连接器、Codex 与 ACP 行为不变。Claude 本来就把持有 owner 期间
CLI 自行开启的回合作为后续执行上报；声明 `followup` 后，Bot 才让已读过该委派本轮结果的父 Work 用普通等待
等它的下一份结果，而不是立即拿到旧终态；显式 `all` 等待里登记时已结束的委派仍按终态满足。空闲时 SDK owner 消失原本只发给监督（此时没有当前操作），父项会一直等；现在同一条
`native_sdk_connection_lost` 也发给仍持有的 owner 操作，Bot 据此判定不再有后续结果并向等待交付 unknown。
owner 已 detach 或释放时不发。

声明 `followup` 的实例在握手与目录里带 `owners`：本进程活着的 SDK owner 实际取用并仍持有的操作 ID
（`session.owner_operation`）。CLI 回放 UUID 取用输入时加入，SDK owner 消失或 detach 时移除；被拒绝或尚未
取用的输入从不出现，重启后的新进程为空。持有集合变化时，驱动只递增一个计数；连接器在下一条事实写入日志前
比较这个计数，需要时在同一条 socket 上先发一次目录、再发该事实，不为每条进度比较列表或重编码目录。
`owners` 只放在 Bot 的连接内存里，不入库。Bot 以此判断等待能否跟进下一份结果：没有持有者就按原终态交付；
实例在新连接上首次可用（进程重启、升级或替换连接）而声明里没有该记录的 owner 时，已登记的等待收到一次
`unknown`（`original_owner_not_attached`），目录不再列出该实例（配置删除）时同样如此；启动中暂不可用的实例不作判断，普通 socket 重连与 Bot 重启时
声明仍包含该 owner，不受影响。离线仍由设备离线事实覆盖。

验证：[`test_claude_phase2.py`](../../packages/yuki-agent-connector/tests/test_claude_phase2.py) 用真实 SDK
与确定性 transport：空闲 owner 消失时持有者收到这条事实，detach 后不收到。
[`test_owner_catalog.py`](../../packages/yuki-agent-connector/tests/test_owner_catalog.py)：`owners` 只含实际
取用的输入，busy 时被拒的输入不在其中，失联、detach、重启后为空；真实 `Connector` 在接纳事件之前发出列出
新 owner 的目录。Bot 侧见
[`test_delegation_next_result_e2e.py`](../../tests/integration/test_delegation_next_result_e2e.py) 与
[`test_delegation_owner_e2e.py`](../../tests/integration/test_delegation_owner_e2e.py)，产物
`test-results/delegation-next-result/<场景>.json`、`test-results/delegation-owner/<场景>.json`。

## 0.10.4 保留 ACP 回合停止原因和后续文字

协议仍为 5。ACP 的停止原因随本轮结果保存。已结束回合之后到达的文字记入原委派时间线，
不改写已交付的摘要，不凭消息内容自动重开回合。是否还有独立审查等后台活动，以实际通知为准。

## 0.10.3：macOS 显示器热切换后连接器不再永久报 `display_unavailable`

- 问题：2026-12-10–12-11 所有者的 Mac mini 在实体外接屏（ID `1`）断开并切到虚拟显示器（ID `12`、`13`，UU 远程可正常看到桌面）后，已运行中的连接器 `get_environment` 返回 `displays: []`，`computer` 截图连续返回 `display_unavailable`；同一份连接器运行时新起进程却能立刻读到虚拟显示器 `13`，切回原 ID `1` 后同一个旧进程又恢复正常。
- 原因：连接器是长驻 `asyncio` 进程，没有 macOS 主线程事件泵。`SkyLight` 中 `CGDisplayCopyDisplayMode`（`SLDisplayCopyDisplayMode` → `findDirectDisplay` → `findDisplay`）在首次调用时经 `initDisplays` 建一次进程内链表 `gDisplayList`，并在 `ProcessNotifier` 注册热插拔回调；既没有先建好主连接的 WindowServer Mach port，也没有在主线程消费事件队列时，进程启动后新分配的显示器 ID 永远不会进入 `gDisplayList`，`CGDisplayCopyDisplayMode` 对新 ID 恒返回 `None`，被 0.10.1 的空模式过滤跳过，导致 `displays()` 为空、`computer` 报 `display_unavailable`。另外，`Desk.watch()` 原本每 5 秒只轮询权限变化，不感知显示器列表变化，导致空闲期间切换显示器后服务端的 `device_capabilities.computer.displays` 滞后。
- 修复：`MacScreen` 初始化时即在主线程以 `NSApplicationActivationPolicyProhibited` 建立后台 AppKit 连接并做一次非阻塞事件排空（早于 `initDisplays`），随后在主线程每次 `computer`、`terminal/status`、`watch` 及主线程 `displays()` 读取前调用 `refresh()`（零等待 `distantPast()` 排空待处理事件），让 `SkyLight` 实时更新 `gDisplayList`；`Desk.watch()` 同时检测显示器列表变化并在变更时发布新的 `catalog`（不重发 `permissions` 行）。
- 验证：先写失败情况再实现。[`test_screen_native.py`](../../packages/yuki-agent-connector/tests/test_screen_native.py) 在真实 macOS 上由独立子进程热插拔一块 HiDPI（2x）`CGVirtualDisplay` 再销毁，走 `Desk.execute()`（`asyncio.to_thread`）与 `Desk.facts()`：修复前新显示器不在 `displays()` 中且截图报 `display_unavailable`，修复后热插拔与销毁后的新显示器均能读出正确尺寸与倍率并成功截图；产物 `test-results/device-computer/native-display-hotplug.json` 与截图。[`test_desk_e2e.py`](../../packages/yuki-agent-connector/tests/test_desk_e2e.py) 的真实连接器进程在空闲期间切换显示器（`[RETINA]` → `[]` → `[虚拟屏 13]`），修复前超时收不到 `catalog`，修复后自动发布更新后的 `device_capabilities.computer.displays` 且不误发 `permissions` 行；产物 `test-results/device-computer/display-catalog-<platform>.json`。
- 不涉及 Bot 与设备协议（仍为 5）；在 Desktop 随附新连接器并点「更新连接器」后生效。

## 0.10.2：Codex 线程设置先记入 journal，各退出路径都恢复（#781）

- 问题：完全范围把 Codex 线程设为 `never`＋`dangerFullAccess`，原设置只在内存里，回执写入后才落 journal。连接器在改设置之后、回执之前退出，或恢复失败后重启，原设置就丢了；恢复失败后驱动重连也不再试，只等同一线程下一次带范围的操作结束。codex-cli 0.172.0 实测（隔离 `CODEX_HOME`，未登录，回合因 401 失败，没有模型计费）：Yuki 设的设置随线程保存，app-server 重启后 `thread/resume` 仍报 `never`＋`dangerFullAccess`。用户之后在自己的 Codex 里继续这个线程时，就既没有沙箱也不审批。旧注释“只会多询问”对完全范围不成立，已改正。
- 修复：线程原设置在第一次 `thread/settings/update` 之前经驱动的内部事件写入 journal 的 `thread_settings` 表（按原生 owner 来源与线程，记下第一次改动的操作），恢复成功才删除。连接器每次连上 owner（启动和重连）先处理这些线程，再恢复各操作：没有仍在观察的带范围操作占用的线程立即恢复，被占用的在该操作结束时恢复。重启时回执里还没有 `thread_settings_before` 的操作取 journal 里的原设置；恢复时 Yuki 的输入既不在回合里也不在队列里，说明它没进 Codex，范围随即结束并恢复。放宽结果不确定（答复前断线）时保留原设置并恢复；被明确拒绝时线程没变，删除记录。owner 重启后线程未加载，`thread/settings/update` 回 `thread not found`，恢复前先 `thread/resume`。恢复期间另一个带范围的操作接手同一线程时，原设置留给它结束时恢复。
- 验证：先写失败情况再实现。[`test_codex_settings_restore.py`](../../packages/yuki-agent-connector/tests/test_codex_settings_restore.py) 经真实 Connector 与 Journal 驱动 app-server 替身，崩溃用 SIGKILL 结束一个真实连接器子进程（[`codex_scope_connector.py`](../../packages/yuki-agent-connector/tests/fakes/codex_scope_connector.py)）：R1 Codex 已应用放宽、答复未到；R2 放宽后、回执前（新线程／已有线程 × owner 仍加载／已重启）；R3 恢复被拒后重启；R4 恢复时断线后重连；R5 放宽结果不确定；R6、R7 守住不提前恢复运行中的回合、不重复恢复、被拒的放宽不留记录。修复前 R1–R5 共 8 例线程停在 `never`＋`dangerFullAccess`，修复后都回到原设置，且再重启一次不再发设置；产物 `test-results/codex-settings-restore/<test>.json`（owner 收到的每次设置与线程最终设置）。真实 Codex 的 K1–K3（`test_codex_real_scope.py`）要付费模型回合，本次未跑。
- 仍有的竞态：恢复与同一线程上新带范围操作的设置几乎同时发出时，后到 Codex 的那次生效（此前也有）。0.10.1 及更早连接器内存里没恢复成功的设置不在 journal 里，升级后找不回；升级时仍在运行的带范围操作，其回执里的原设置会补记入 journal。
- 不涉及 Bot 与设备协议（仍为 5）；在 Desktop 随附新连接器并点「更新连接器」后生效。

## 0.10.1：已离开的显示器不再让 `computer` 变成 `action_unknown`

- 2026-12-05 02:52–02:53（UTC+8）所有者的 Mac mini 未锁屏、显示器点亮，`computer` 连续三次（两次不写 journal 的读动作、一次 `key`）返回 `action_unknown`，同期 `run_command` 正常。连接器日志三条 `Native operation uncertain … (ZeroDivisionError)`，journal 里 `key` 的回执为 `unknown`／`native_result_not_confirmed`／`ZeroDivisionError`；`key` 没有投递（随后 `run_command` 读到未锁屏，锁屏发生在 10:53:14 PST，由另一条 `run_command` 的 `SACLockScreenImmediate` 引起）。
- 原因：`CGGetActiveDisplayList` 仍可能列出已经离开的显示器（显示器休眠、换成虚拟显示器、远程控制改变拓扑；这台 Mac mini 上实测显示器 ID 在 `1`（2560×1440 实体屏）与 `19`（1920×1080 虚拟屏）之间切换）。已离开的 ID 在 CoreGraphics 里真实读到 0×0 尺寸、没有当前模式，`MacScreen.displays()` 在 `pixels[0] / bounds.size.width` 处除零。异常发生在任何投递之前，却落入连接器“派发后异常不能证明没执行”的通用分支，服务端据此回 `action_unknown`（“动作可能已经执行”）。
- 修复：`displays()` 跳过没有当前模式或尺寸为空的显示器，不发布、不作为目标；省略 `display` 且此刻没有可用显示器时返回 `display_unavailable`（`failed`，不投递），不再提示“找不到显示器 None”。派发后的未知异常日志带完整 traceback。
- 验证：先写失败情况再实现。[`test_screen_native.py`](../../packages/yuki-agent-connector/tests/test_screen_native.py) 在真实 macOS CoreGraphics 上把一个已离开的 ID 混入活动列表（只替换列表，几何全是真实读数），修复前复现同一行 `ZeroDivisionError`，修复后只列真实显示器、只剩离开的 ID 时截图为 `display_unavailable`；产物 `test-results/device-computer/native-departed-display.json`。[`test_desk_e2e.py`](../../packages/yuki-agent-connector/tests/test_desk_e2e.py) 的真实连接器进程在没有显示器时截图、`key`、`click` 都是 `failed`／`display_unavailable`、没有投递，显示器回来后截图恢复；产物 `test-results/device-computer/no-display-<platform>.json`。
- 不涉及 Bot 与协议；在 Desktop 随附新连接器并点「更新连接器」后生效。

## 0.10.0：ACP 本机 Agent 查找与握手诊断

- `discover --driver acp`、ACP 候选参数、共用查找目录、Windows npm Agent 经 `node.exe` 启动、ACP 启动时命令目录前置 PATH 与只握手的 `diagnose`，见上文“通用 ACP”一节。Codex、Claude 的扫描改用同一组目录，nvm 等目录里的安装也能找到；原有来源与升级后重新解析不变。
- SDK `agent-client-protocol` 1.0.0 → 1.1.0（v1 schema 1.23.0 → 1.35.0），wire 仍为 `protocolVersion=1`；1.1 的破坏性变更只涉及连接器未使用的不稳定特性。
- 验证：[`test_acp_discovery.py`](../../packages/yuki-agent-connector/tests/test_acp_discovery.py) 先写失败情况（任务书 §8 S1–S11、R1–R4）再实现：假安装树覆盖 Homebrew 包装与升级、重复目录、nvm 多版本、npm 前缀、不可执行文件、扫描不启动进程、Windows npm、nvm 中的 Claude、候选参数写入实例；真实子进程覆盖最小 PATH 下 `#!/usr/bin/env` 脚本启动、握手诊断不建会话、退出／静默／版本不符／缺失四种失败。产物 `test-results/acp-discovery/<platform>.json`。本机真实只读检查（最小 PATH）：找到 `/opt/homebrew/bin/agy`（Homebrew，参数 `acp`），握手为 Antigravity ACP Server 1.5.14、协议 1，产物 `test-results/acp-discovery/real-agy-darwin.json`。未用真实 Antigravity 跑委派。

## 0.9.9：委派范围放宽组合命令（#647 D1）

所有者 2026-11-23 批准（[任务书](../history/2026-11/Yuki-委派范围组合命令与工具说明任务书-2026-11-22.md) §12）。此前 `commands` 不含 `*` 时，命令里只要出现 ``; & | < > ` $ ( )`` 或换行就整条判外，Claude 常写的 `cd <目录> && pytest`、`pytest; git status` 几乎都作为卡片回到父任务。

- **分段**：在原文每一处 `&&`、`||`、`;` 切开，每段按原有前缀规则判断，所有段都在范围内才算范围内。切分位置不看引号：引号里的分隔符只会多切一刀，让命令更容易判外，不会少切；所以不论 shell 的引号规则如何，shell 真正的命令边界都落在切分点上（转义另见下文“以反斜杠结尾的段”）。整条命令还须能被 `shlex.split` 解析，失败判外。
- **`||` 也放行**：每段都要命中所有者给的前缀，`||` 只决定某个已授予的命令跑不跑，不会让未授予的程序运行；`cmd || true` 这类写法在授予 `true` 时也能用。单个 `|`（管道）仍判外。
- **`cd`**：一段正好是 `cd <绝对目录>`、目录解析符号链接后在 `write_paths` 内时放行。只接受绝对目录：连接器不知道 shell 当时的实际目录（Claude Code 的 Bash 跨调用保留 cwd），bash 的 `CDPATH`、zsh 的 `cdpath`／`cdable_vars` 也会让相对目录落到别处；含 `..` 的判外，因为 shell 默认按文字先处理 `..` 再解析符号链接，与连接器的解析可能不同；`~`、通配符、`{`、`^`、`#`、反斜杠会被 shell 展开或转义，判外；选项（`-P`、`--`、`-`）、无目录、两个目录判外。所有者方案里“后续段的相对路径按这个 cwd 理解”因此收窄为：`cd` 之后的相对目录 `cd` 一律判外；其他段的命令前缀照旧只比文字，不受 cwd 影响。
- **Codex 的 shell 包装**：真实 codex-cli 0.169/0.171 的命令审批里 `command` 是 `/bin/zsh -lc '<脚本>'` 包装后的整条命令（#720 观察），此前除 `*` 外前缀一律匹配不到。Codex 驱动先识别包装再判断：正好三个词 `<shell> -lc <脚本>`，shell 是 `bash`、`zsh`、`sh`，写成裸名或 `/bin`、`/usr/bin`、`/usr/local/bin`、`/opt/homebrew/bin` 下的绝对路径；识别后对脚本按上面的规则分段判断。以这些 shell 开头但形态不完全符合的（`-c`、`-l -c`、没有脚本、脚本后还有词、引号外还有 `; …`、引号不配对、其他目录或相对路径下的 `zsh`）判外；不以它们开头的命令照旧整条判断。`*` 不做这项识别。字符串形态的 `command` 用 `shlex.split` 还原 argv，列表形态直接取。Claude 驱动的 Bash 命令是模型写的原文、不带包装，不做这项识别（R3 用真实 Claude 确认）；ACP（含 codex-acp）的 `execute` 不做这项识别，codex-acp 是否带包装没有核实。
- **仍判外**：管道、重定向（含 `2>&1`、heredoc）、`$`（含 `$()`、`${}`、`$VAR`）、反引号、换行与回车（含命令末尾的换行，0.9.9 之前末尾换行会被去掉）、后台 `&`、子 shell 与分组、空段（`;;`、首尾分隔符）、以反斜杠结尾的段、`shlex` 解析失败。段首尾只去掉 ASCII 空格与制表符，此前的 Unicode 空白（NBSP、U+3000 等）不再被去掉。`*` 的语义不变。
- **不覆盖**：用户 shell 的别名、函数、`chpwd`／autoenv 一类钩子（`cd` 进 `write_paths` 会触发它们，钩子可能执行 Agent 写进该目录的文件，与 `pytest` 执行 `conftest.py` 同类）；同一条命令里前面的段在 `cd` 运行前新建的符号链接（判定时解析，运行时可能已变）；PowerShell、cmd.exe 的语法（切分不依赖引号，但没有实测）。Claude Bash 执行的 `cd` 会让它之后的 Bash 调用都在那个目录运行。
- Codex 验证：[`test_codex_shell_wrapper.py`](../../packages/yuki-agent-connector/tests/test_codex_shell_wrapper.py) 先写失败情况 W1–W6，在加包装识别前先跑红（8 条判内的包装命令被上报），之后全部通过。需显式开启的 [`test_codex_real_compound.py`](../../packages/yuki-agent-connector/tests/test_codex_real_compound.py)（`YUKI_REAL_CODEX_HOME`、`YUKI_REAL_CODEX_BINARY`）在测试自己启动的 app-server 上让 Codex 以提升权限各跑一次 `cd <写入路径> && ls` 与 `cd <范围外> && ls`：codex-cli 0.169.0 上，加识别前两条都上报（`command` 为 `/bin/zsh -lc 'cd … && ls'`），加识别后前者自动批准、后者上报；产物 `test-results/scope-compound/codex-real-<platform>.json`。0.171.0 没有在本机跑。
- 验证：[`test_scope_compound_commands.py`](../../packages/yuki-agent-connector/tests/test_scope_compound_commands.py) 先写失败情况 U、P、R、S、G、N、Q、E、X、B、C（各种绕过构造）与 W、I、D、H，在 0.9.8 代码上先跑红（必须判内的组合命令、末尾换行、末尾反斜杠、Claude 驱动用例失败），实现后全部通过。H 在本机真实 shell（bash、zsh `-f`、dash、sh）里执行所有判内的命令（固定用例加固定种子 647 的 4000 条随机拼接），`PATH` 只放记录调用的桩，核对每次调用的 argv 以某个前缀的完整词序列开头、运行目录是起始目录或在 `write_paths` 内；产物写到 `test-results/connector-stability/scope-compound-<platform>.json`，其中写明局限：只看得到经 `PATH` 找到的程序，看不到绝对／相对路径的程序、别名、函数、钩子与 PowerShell，没有违例只说明在这份语料和这些 shell 上没有观察到差异，不是安全证明。
- Bot：`start_subtask` 的范围说明同步改写（工具清单缓存失效一次）。Bot 新、连接器旧时，说明比实际宽松，组合命令照旧作为卡片回来，方向安全。连接器需要发布并在 Desktop 点击「更新连接器」后生效。

## 真实 Agent 核验：Codex 范围、用户 hook、claude-agent-acp 0.110.0（#650，2026-11-23）

连接器行为未变，版本仍为 0.9.8；以下是在真实 Agent 上补做的核验，用例都需显式开启。

- **Codex 范围**：[`test_codex_real_scope.py`](../../packages/yuki-agent-connector/tests/test_codex_real_scope.py) 用真实 CodexDriver 连测试自己在回环地址上启动的 `codex app-server`（单独的 `YUKI_REAL_CODEX_HOME`，只放 `auth.json`；不碰用户的 home、daemon 与线程），线程原设置为 `never`＋`dangerFullAccess`。macOS arm64 上 codex-cli 0.169.0 与 0.171.0 都通过，产物写到 `test-results/codex-real-scope/`：
  - K1：`thread/settings/update` 收窄生效，范围外的写入以命令审批上报、拒绝后没有写出，范围内写入照常；Yuki 的回合结束后线程回到原设置。
  - K2：恢复时连接断开，`scope_restore_failed` 带原设置上报，线程保持收窄（只会多询问）；驱动重连后不自动重试，同一线程下一次带范围的操作结束时恢复成原设置（不是收窄后的设置）。连接器重启后内存里的原设置不再保留。
  - K3（记录在案的竞态与 A4）：Yuki 收窄之后、它排队的输入开始之前，用户开的回合沿用收窄的设置（原本不询问的线程向用户的客户端发了审批），Yuki 的观察只收到 `answer_at:"native_terminal"`，Yuki 回答返回 `not_owner`；之后线程回到原设置。
  - 真实命令审批的 `command` 是 `/bin/zsh -lc '…'` 包装后的整条命令，范围的命令前缀匹配不到，除 `"*"` 外都作为卡片上报（只会多询问）。0.9.9 起 Codex 驱动先剥这层包装再判断，见上文 0.9.9 一节。
- **用户 PreToolUse hook 返回 allow**：`test_scope_user_allow_rules.py` 新增 H1／H2，项目 `settings.local.json` 里的 hook 代替用户自己的 hook，对所有工具返回 allow。Claude Code 2.1.323 与 claude-agent-acp 0.110.0（内置 Claude Code 2.1.330）在收窄范围里都调用了 hook，`Bash` 仍作为请求上报、文件没有写出；对照：去掉 `ask` 覆盖后，同一 hook 让命令不经请求直接写出文件。即 `ask` 压过 hook 的 allow，不需要另加处理。
- **claude-agent-acp 0.110.0** 仍尊重 `_meta.claudeCode.options.settings.permissions.ask`：R2 通过；对照去掉覆盖后，用户 allow 的 `touch` 与 MCP 工具都不经请求写出文件。
- 运行：`YUKI_REAL_CODEX_HOME=<只含 auth.json 的目录> YUKI_REAL_CODEX_BINARY=<codex> pytest tests/test_codex_real_scope.py`；`YUKI_REAL_CLAUDE=1`、`YUKI_REAL_CLAUDE_AGENT_ACP=<路径> pytest tests/test_scope_user_allow_rules.py -k "h1 or h2"`。都使用真实模型，会产生正常调用费用。

## 0.9.8：用户 allow 规则不再越过委派范围（MCP 工具与 ACP）

- **Claude 的 `ask` 覆盖包含 MCP 工具**：收窄的范围在 `settings` 的 `permissions.ask` 中加入 `mcp__*`，用户 allow 的 MCP 工具也要先经 `can_use_tool`，由连接器上报（范围只授予文件、命令与联网，不授予 MCP 工具，范围内也不自动批准）。此前 MCP 工具不在清单内，用户已 allow 的 MCP 工具在带范围的委派里不经连接器直接执行。完全范围不变（auto 模式，只对 SendMessage 询问）。
- **ACP 会话带上同一 `ask` 覆盖**：claude-agent-acp 在任何模式下都加载用户的设置，`default` 模式下用户已 allow 的命令与 MCP 工具不发 `session/request_permission` 就执行。收窄的范围现在在 `session/new`、`session/load`、`session/resume` 的 `_meta.claudeCode.options.settings` 里带上 `permissions.ask`（claude-agent-acp 把 `_meta.claudeCode.options` 作为 SDK 选项传给 Claude，`ask` 压过 allow），之后照旧 `session/set_mode` 到会询问的模式，按范围判断。其他 ACP Agent 忽略这个 `_meta`；codex-acp 等 Agent 自己的规则会不会越过询问模式没有验证。无范围与完全范围不带覆盖。连接器持有的会话开时没带覆盖（无范围或完全范围）、之后来了收窄的范围时返回 `scope_conflict`，不发 prompt、不改模式，释放后再委派；带覆盖开的会话照常接受之后的无范围或完全范围 prompt。
- 验证：[`test_scope_user_allow_rules.py`](../../packages/yuki-agent-connector/tests/test_scope_user_allow_rules.py) 先写失败情况 C1–C2、A1–A5：Claude 驱动的 `ask` 含 `mcp__*`、MCP 请求上报；脚本化 ACP Agent 模拟加载用户 allow 规则（被 allow 的工具不发请求，除非会话带了匹配的 `ask`），收窄范围的 new／load／resume 后两类请求都上报、没有绕过执行，无范围与完全范围不带覆盖，冲突返回 `scope_conflict`。另有两个需显式开启的真实 Agent 用例（`YUKI_REAL_CLAUDE=1`、`YUKI_REAL_CLAUDE_AGENT_ACP=<claude-agent-acp 路径>`），以项目 `settings.local.json` 的 allow 规则代替用户自己的规则，产物写到 `test-results/scope-user-allow-rules/`：修复前 Claude Code 2.1.323 用户 allow 的 MCP 工具不经回调写出范围外文件，claude-agent-acp 0.108.0 在 `default` 模式下用户 allow 的 `touch`（cwd 内、`write_paths` 外）与 MCP 工具都没有请求就写出文件；修复后两者都作为请求上报、文件没有写出。
- **不在本版本内**：用户 PreToolUse hook 返回 allow 时是否越过 `ask`；Read、Glob、Grep 等只读工具与 `ask` 清单之外的其他工具；codex-acp、Gemini CLI 自己的规则。
- Bot 无需改动；需要发布并在 Desktop 点击「更新连接器」后生效。

## 0.9.7：ACP 范围随会话保留

- **detach 不再删除 ACP 范围**：范围记在会话上，不再记在委派上。Yuki 的 prompt 还在运行时 detach 委派（带不带 `release` 都一样），连接器代为执行的 `terminal/create` 与 `fs/write_text_file` 回调仍按该范围检查，范围外返回 `invalid_params`（`outside_delegated_scope`）。这覆盖该回合余下的部分、之后 Agent 自行开启的回合（detach 后无主），直到连接器关闭会话；会话上的下一次 prompt 用它自己的范围替换（不叠加）。权限请求的自动批准仍要有持有该回合的委派：detach 后不再自动批准，请求照旧交给仍在接收的监督，没有接收者时只能 deny。此前 detach 立刻删掉范围，而 `release` 要等回合结束才关闭会话；这段时间以及不带 `release` 时会话之后的回合里，这两种回调不做检查，直接执行。
- **不在本版本内**：ACP 模式收窄后的恢复；`session/close` 失败或传输异常时的处理与上报。会话在发送 `session/close` 之前已从连接器移除，之后到达的回调返回错误，不执行。连接器为会话启动、Agent 到关闭时仍未释放的终端不随会话结束，停止驱动时会因会话已不存在而报错（此前即如此）。
- 验证：[`test_acp_detach_keeps_scope.py`](../../packages/yuki-agent-connector/tests/test_acp_detach_keeps_scope.py) 用真实驱动对脚本化 ACP Agent：回合中 detach（带与不带 `release`）后，范围内的写入与命令照常执行，范围外的被拒绝且没有落盘或启动；不带 `release` 时 Agent 自行开启的回合同样受限，同一会话上下一次带新范围的 prompt 按新范围判断；带 `release` 时会话在回合后关闭。产物写到 `test-results/connector-stability/acp-detach-scope-<release>-<platform>.json`。未用真实 ACP Agent 运行。
- Bot 无需改动；需要发布并在 Desktop 点击「更新连接器」后生效。

## 0.9.6：Codex 移动目的地、本回合授权与 ACP 绝对路径

- **Codex 文件改动核对移动目的地**：`item/started` 中 `fileChange` 的每项改动，连接器读取 `path`、`kind.type` 与 `kind.move_path`，源 `path` 与移动目的地都在 `write_paths` 内才自动批准，有路径在范围外就作为卡片上报；审批的 `grantRoot` 缺省或为 null 时跳过检查，非 null 时也要判在范围内。这不是完整的原生 `FileUpdateChange` 校验：`diff` 等其他字段不检查。以下结构错误同样整项上报：`changes` 不是非空列表、某项不是对象、`path` 为空或不是字符串、`kind` 不是对象、`kind.type` 不恰为字符串 `add`／`delete`／`update`（列表、对象等不算）。`move_path` 缺省或为 null 表示没有移动目标；非 null 时须为非空字符串，且只能出现在 `update`，否则也按结构错误上报。系统解析不了的路径（不存在的用户的 `~user/…`、含 NUL）在 `Scope.writes`（三个驱动共用）中判在范围外，不再抛异常。此前只核对 `path`：源在范围内、目的地在范围外的移动会被回 `accept`；空路径、`kind` 不是对象的改动也会被自动批准；`changes` 为对象或 null、`path` 不是字符串、路径含 NUL 或 `~不存在的用户` 时处理该消息抛出异常，那条审批既不回答也不上报。
- **Codex 权限授予只限本回合**：`item/permissions/requestApproval` 照旧从不自动批准。连接器先选回答：用 `response` 对象；只有 `response` 缺省或为 null 时，才由 `option_id` 构造 `{"decision": option_id}`（两者都没有返回 `response_required`）。所选回答按以下顺序处理：① `decision` 为 `decline`／`cancel` 时优先，不看其他字段，改为原生的空授予 `{"permissions": {}, "scope": "turn"}`；② 否则 `scope` 不是 `"turn"`（`"session"`、`null`、`"TURN"`、数字、列表、对象）返回 `turn_only`，不发送；③ 否则按 codex-cli 0.169.0 生成的 `PermissionsRequestApprovalResponse` schema 校验（随包携带；整数不接受 `1.0`，因为 Codex 的 serde 不把浮点数解码为整数；`format: uint` 按 64 位 `usize` 限在 0 到 2⁶⁴−1），`accept`、`acceptForSession`、`decision` 为对象、没有 `permissions`、`network.enabled` 或 `strictAutoReview` 不是布尔／null、`fileSystem` 字段类型不对、`globScanMaxDepth` 小于 1 等返回 `response_required`，不发送；④ 通过 schema 后缺省的 `scope` 补成 `"turn"`，再按原有规则检查 `decision`：仍带非一次性的 `decision`（例如合法授予附带 `decision` 对象）返回 `one_time_only`。通过 schema 与一次性 `decision` 检查后才发送。被拒绝的回答不消耗请求，可以重新回答。schema 允许 `permissions` 带它不认识的字段，连接器照原样转发（0.169 的 Codex 忽略它们）。授予不按委派范围裁剪：卡片由所有者决定，范围只决定哪些请求可以不问而自动批准；Codex 源码注释说核心会把授予与原请求取交集，这一点未经实测。此前回答原样转发：`scope: "session"` 让授予延续到之后的回合（包括用户自己的），不合 schema 的回答被 Codex 当作空授予、请求随之结束。
- **ACP 回调只认绝对路径**：ACP 协议要求 `fs/read_text_file`、`fs/write_text_file` 的 `path` 与 `terminal/create` 的 `cwd` 为绝对路径。相对路径（包括 `~/…`）一律返回 `invalid_params`（`absolute_path_required`），有无范围都一样，范围判断的路径因此就是实际读写、启动的路径；`terminal/create` 不带 `cwd` 时在会话的 cwd 启动（合法缺省），`command` 是程序名，不按路径检查。此前相对路径按会话 cwd 判断范围，却相对连接器进程的工作目录读写和启动，落到范围之外。
- **原生模式与连接器自己执行的边界**（不变）：ACP Agent 自己的编辑与命令在 Agent 进程里执行，连接器只在 Agent 发 `session/request_permission` 时看得到，`workspace-write` 下 cwd 内的写入不询问、连接器拦不住；连接器自己执行的只有 `fs/*` 与 `terminal/create` 回调。Codex 的沙箱与审批策略由 Codex 执行，连接器只决定发来的审批。
- **已知问题（0.9.6 未修）**：
  - ACP 委派的范围仍在 detach 时立刻删除，会话生命周期内的范围保留不在本版本内（已在 0.9.7 修复，见上文“0.9.7”一节）。
  - Codex：`item/started` 中 `fileChange` 项的 `id` 为列表、对象等不可哈希的值（不符合 schema）时，处理该通知仍会抛异常，读循环随之结束，连接器报 `native_event_stream_lost`（原生事件流中断）；`id` 为整数或 null 时不会中断，该项的审批因找不到记录的路径而上报。审批的 `grantRoot` 缺省或为 null 时跳过检查；非 null 时仍按 `str()` 后的值判断：空字符串（即 cwd）、数字或其他非字符串值会被转换成相对 cwd 的路径，cwd 在范围内时可能被自动批准。
  - Codex 命令审批的 `command` 是含非字符串元素的列表（不符合 0.169 schema）时仍可能让那条审批出错；授予中的路径是否为 Codex 能本地化的绝对路径不在 schema 内，Codex 无法本地化时会中断该回合；`format: uint` 按 64 位平台判断。
- 测试限制：以上行为由脚本化 ACP Agent 与 Codex app-server 替身验证；合法样例按 codex-cli 0.169.0 生成的 schema 校验，故意构造的畸形样例跳过该校验；未用真实 Codex、Claude 或 ACP Agent 运行，也未实测 Codex 收到授予后的实际权限效果（例如是否与原请求取交集、路径能否本地化）。
- 验证：[`test_codex_file_change_scope.py`](../../packages/yuki-agent-connector/tests/test_codex_file_change_scope.py)、[`test_codex_permission_grants.py`](../../packages/yuki-agent-connector/tests/test_codex_permission_grants.py) 与 [`test_acp_absolute_callback_paths.py`](../../packages/yuki-agent-connector/tests/test_acp_absolute_callback_paths.py) 用真实驱动对 app-server 替身与脚本化 ACP Agent。按 `codex app-server generate-json-schema`（codex-cli 0.169.0）生成的 schema 校验的是合法样例：合法的 `item/started`、`itemId` 为字符串且 `grantRoot` 为字符串或 null 的文件改动审批参数、全部权限审批参数，以及连接器实际发出的权限回答；故意畸形的改动、`grantRoot` 与所有者回答跳过 schema 校验。
- 依赖：连接器显式依赖 `jsonschema`（原本已随 `claude-agent-sdk` 安装，锁文件没有新增包）。Bot 无需改动；需要发布并在 Desktop 点击「更新连接器」后生效。

## 0.9.4：通用 ACP 的改向、拒绝与续接目录

- **改向（steer）**：Agent 在 `initialize` 结果顶层 `_meta.steering.supported` 声明 `_session/steering` 扩展时（codex-acp 2.9.0、claude-agent-acp 0.109.1 已声明），实例声明 `steer`。`message_task(mode=steer)` 只发给 Yuki 正在进行的那次 prompt（`execution_id` 必须是它，否则 `execution_mismatch`、不发送），请求带 `_meta.steering.idleBehavior: "promptRequired"`，绝不由改向另开一个无主回合。Agent 回 `injected` 时回执与 Codex 的 steer 相同（`status: running`、`pending: true`、`admitted: true`），追加内容之后的输出仍归原 prompt；回 `promptRequired`（回合已在 Agent 一侧结束）时返回 `turn_not_running`，确定未执行。未声明该扩展的 Agent 不声明 `steer`，steer／queue 仍是 `unsupported_action`，回合进行中再发 prompt 仍是 `conflict`；ACP 没有原生排队，`queue` 不模拟。
- **拒绝**：不再按选项 ID 字面量（`cancel`）推断“拒绝会结束整个回合”，删除 `reject_ends_prompt`。拒绝后的结果以 Agent 实际返回为准：codex-acp 回 prompt `stopReason: cancelled`，委派按 cancelled 结算；Gemini CLI 等只让该工具失败（`tool_call_update` `status: failed` 作为进展上报），回合继续并按其真实终态结算。服务器对无人接收的等待发出的 `deny` 映射为 Agent 自己给出的一次性 reject 选项（没有则为 cancelled 结果）；此前返回 `invalid_option`，交还时的拒绝结算在 ACP 上无法完成。
- **续接目录**：prompt 回执带会话的 `cwd`，随原 journal 响应保存。恢复一个本连接器不再持有的会话（释放后或 Agent 进程重启后）时，Agent 有 `session/list` 仍按原生目录取 cwd；没有（Gemini CLI 只声明 `loadSession`）时用本连接器 journal 中该会话创建时记录的 cwd，命令里给的 `cwd` 不会替代它；没有记录（会话不是经本连接器创建的）仍返回 `cwd_unknown`。记录的就是会话原本的 cwd，范围按现有规则判断：只有范围覆盖整个 cwd 才用 `workspace-write`，否则切到会询问的模式，不因续接扩大写入范围。
- **SDK**：ACP Python SDK 由 0.12.1 升到 1.0.0（连接器只用稳定 v1 的连接方法与 `acp.schema` 模型，不涉及已删除的 `acp.helpers`，wire 仍为 `protocolVersion=1`）。仓库根目录 `yuki acp` 适配器仍锁 0.12.1，不在本次范围。
- 验证：[`test_acp_steer_reject_resume.py`](../../packages/yuki-agent-connector/tests/test_acp_steer_reject_resume.py) 用真实 stdio 驱动对脚本化 ACP Agent；[`test_acp_connector_delegation_e2e.py`](../../tests/integration/test_acp_connector_delegation_e2e.py) 用真实 Bot＋连接器完成一次委派的改向、交还与在原目录续接，产物 `test-results/acp-connector-delegation/run.json`。

## 0.9.0：委派、观察、范围与设备协议 5

依据[第二阶段任务书](../history/2026-11/Yuki-外部Agent委派与协作第二阶段任务书-2026-11-18.md)（§4、§15 的实验事实）。

**回执走事件流（协议 5）**：改动类 Agent 命令（prompt、queue、watch、steer、respond、cancel、detach）不再以 RPC 应答；journal 完成命令时在同一事务写一条回执事件 `{"kind":"receipt","operation_id":<命令 id>,"payload":{"result":…},"sequence","operation_state"}`，随事件流重传到服务器在结算提交后 ACK 为止。重复的命令 ID 不重新执行，只重发已记录的回执。读命令（list、get）与设备资源命令（文件、终端、屏幕、浏览器）仍是 RPC。服务器不再在重连时读回未应答的操作，只在显式查询时按原 ID 查证。

**能力**：实例按实际支持声明 `scope`、`observe`、`release`。

**观察（observe）**：watch 带 `observation:"observe"` 时只看：转给它的权限与提问只上传元信息（`native_request_id`、工具名、`observed:true`），不登记为可由 Yuki 回答；以观察 watch 为目标的回答、输入、steer、cancel 返回 `observe_only`。用户终端里的 Claude 会话读实例自己 `CLAUDE_CONFIG_DIR` 下的会话注册表：等批准时上报一条只含元信息的权限事件，离开等待时 `permission_resolved`，回合结束 `execution_status:"completed"`，进程消失 `status:"unknown", reason:"not_live"`；不读也不答终端里的批准框。

**范围（scope）**：prompt／queue 可带 `scope:{write_paths, network, commands}`，映射只收窄、映射不了就上报：
- Claude：保留用户的设置来源，`add_dirs=write_paths`，并用 `settings` 的 `permissions.ask` 覆盖 Bash、Edit、Write、MultiEdit、NotebookEdit、WebFetch、WebSearch、MCP 工具（`mcp__*`，0.9.8 起）与 SendMessage，让每次副作用调用都经连接器按范围自动批准或上报（用户已 allow 的规则在委派会话里不再越过范围）；SendMessage 与 MCP 工具从不自动批准；命令按下文“命令前缀”判定，路径先解析再判断。进程开时没带范围、之后来了带范围的输入时返回 `scope_conflict`。
- Codex：用 `thread/settings/update` 在 Yuki 首次接触线程时收窄为 `on-request`＋`workspaceWrite{writableRoots, networkAccess}`（审批人为用户），Yuki 的回合结束或释放时恢复原设置；接口不可用时返回 `scope_unsupported`，不在无范围的情况下执行。恢复发生在回合结束之后，紧接着开始的回合仍可能沿用收窄后的设置（竞态，见任务书 §16）。线程原设置在第一次改动之前写入连接器 journal，恢复成功才删除（0.10.2 起）。恢复失败（例如连接断开）以 `scope_restore_failed` 带原设置上报，线程保留 Yuki 设的设置（完全范围时比原设置宽），驱动重新连上 owner、连接器重启后以及同一线程下一次带范围的操作结束时再恢复；连接器在改设置之后、回执之前退出，重启后同样恢复。沙箱内的命令本来不发审批；发来的命令审批通常要沙箱外权限或联网，连接器回 `accept` 只表示同意这一次请求，之后命令在哪里、以什么权限运行、是否成功由 Codex 决定。
- ACP：收窄的范围在 `session/new`／`session/load`／`session/resume` 时带上与 Claude 相同的 `ask` 覆盖（`_meta.claudeCode.options.settings`，0.9.8 起；claude-agent-acp 按 SDK 选项传给 Claude，其他 Agent 忽略）；连接器持有的会话开时没带这个覆盖（无范围或完全范围）、之后来了收窄的范围时返回 `scope_conflict`。带范围的会话显式 `session/set_mode` 到会询问的模式（`default`、`read-only`，范围覆盖整个 cwd 时才用 `workspace-write`），没有就返回 `scope_unsupported`；按 `request_permission` 的 kind、locations 与 rawInput 判断，范围内只选 Agent 给出的一次性 allow（`allow_once`）选项，Agent 没给这个选项时即使范围内也作为卡片上报；`execute` 的命令由 Agent 自己执行，有没有沙箱看 Agent。连接器自己的回调：`terminal/create` 按 `[command, *args]` 判定、`fs/write_text_file` 按路径判定，范围外都直接拒绝（进度 `scope_refused`，返回 `invalid_params`），不出卡片；范围内由连接器以本人权限执行（终端不经 shell 直接启动进程）。
- 命令前缀（三个驱动共用 `Scope.runs`；组合命令 0.9.9 起，见下文 0.9.9 一节）：列表命令先 `shlex.join`；去掉首尾空白后为空判外；`commands` 含 `*` 判内；整条命令 `shlex.split` 失败（引号不配对、末尾反斜杠）判外；然后在原文里每一处 `&&`、`||`、`;` 切开（引号内的也切，只会多切一刀），每段都在范围内才算范围内。每段去掉首尾的 ASCII 空格和制表符后：为空判外；含 ``; & | < > ` $ ( )``、换行或回车中任一字符判外（管道、重定向、`2>&1`、命令替换、后台 `&`、子 shell）；以反斜杠结尾判外（`\||` 在 POSIX shell 里是字面 `|` 加管道）；否则须等于某个前缀或以“前缀加一个 ASCII 空格”开头（`git log` 匹配 `git log -5`，不匹配 `git logx`、`git push`；前缀后跟制表符不算），或者正好是 `cd <绝对目录>`，目录解析符号链接后在 `write_paths` 内（不带选项，不含 `..`、`~`、`* ? [ {`、`^`、`#`、反斜杠；相对目录判外）。前缀授予的是“这个程序带任意参数”，`env`、`xargs`、`sh` 一类包装命令写成前缀就相当于全部命令。判定不看 cwd，也不检查命令会写哪些路径：`write_paths` 约束不了已批准的命令——Claude 批准后由 Claude CLI 以本人权限运行，连接器不加沙箱；Codex 见上；ACP 见上。范围外的命令：原生 Agent 的审批作为卡片上报，ACP 连接器代开的终端直接拒绝；`commands` 含 `*` 时即使 `write_paths`、`network` 收窄，任何命令也通过命令检查。
- Codex 审批种类（0.9.5 起）：`commands` 不含 `*` 时，只有 `kind` 缺省或为 `command` 的命令审批才可能按前缀自动批准；`writeStdin`（往已在运行的终端写输入）、`humanCommand`、显式 null 及其他取值一律上报。前缀只担保启动那个程序，担保不了写给 `python`、`bash` 这类交互程序的输入。`writeStdin` 审批参数里没有输入内容字段，卡片可能看不到要写什么，看不到时拒绝或问用户；Codex 在什么情况下为一次写入发出这种审批不在连接器控制之内。连接器 `initialize` 没有声明 `requiredHumanApproval`，今天收不到 `humanCommand`；`commands` 含 `*` 时不做 `kind` 检查，其余条件照旧（不得带 `additionalPermissions`，带 `networkApprovalContext` 时范围须允许联网，命令须为字符串或列表、去掉首尾空白后非空），都满足才自动批准；将来声明该能力时须重新决定 `*` 下的 `humanCommand`。文件改动审批（`item/fileChange/requestApproval`）不看 `kind`。回退到 0.9.4 或更早会重新放宽这一点。
- 已知缺陷（0.9.6 及更早）：ACP：Yuki 的 prompt 还在运行时释放（detach）委派，连接器立刻删掉该委派的范围，而会话要等回合结束才关闭；这段时间里 `terminal/create` 与 `fs/write_text_file` 回调因为没有范围而不做检查，会直接执行。已在 0.9.7 修复，见上文“0.9.7”一节。0.9.5 列出的另外两项（Codex 移动目的地、`item/permissions/requestApproval` 的 `scope: "session"`）已在 0.9.6 修复，见上文“0.9.6”一节。
- `commands` 中的 `*`（0.9.1 起，三个驱动共用）：表示用户授予所有命令，带 shell 控制符的命令也算范围内；它不放宽 `write_paths` 与 `network`。
- 工作目录（0.9.3 起）：委派的 `cwd` 可以写成相对本人主目录的 `~/…`，连接器在本机展开后再交给原生 Agent（Claude、Codex、ACP 均同）；此前 Claude SDK 把 `~` 当字面目录，报“工作目录不存在”，委派没有启动。范围里的路径原本就会展开。
- 完全范围（0.9.2 起，[任务书](../history/2026-11/Yuki-委派原生完全访问任务书-2026-11-20.md)）：`write_paths` 含根目录 `/`、`network` 为 true、`commands` 含 `*` 时不收窄，原生按自己的完全访问模式运行，没有新协议字段。Claude 以 `permission_mode="auto"` 打开，不再带副作用工具的 `ask` 覆盖，只保留 SendMessage 询问（上报）；auto 模式仍上交的请求除提问与 SendMessage 外都由连接器批准；以 auto 打开的进程只接受完全范围的输入，非完全或无范围的输入返回 `scope_conflict`，释放后再委派；以 `ask` 覆盖打开的进程可以接受完全范围的输入。Codex 线程设置改为 `approvalPolicy: never`＋`sandboxPolicy: dangerFullAccess`（这是放宽，不是收窄），原设置先写入 journal，Yuki 的回合结束或释放时与收窄一样恢复，回执带 `thread_settings_before`。ACP 没有标准的完全访问模式，不调 `session/set_mode`，保留 Agent／用户自己的模式，Agent 仍发来的任何 `request_permission` 都选它给出的一次性 allow，文件与终端回调照常执行；没有会询问模式的 Agent 也接受完全范围。

**归属**：Codex 上 Yuki 的输入一律 `thread/queue/add`，按 `clientUserMessageId` 归属回合，不用 `turn/start`；只回答 Yuki 自己开启的回合的请求，用户 TUI 回合的请求只上传元信息（`answer_at:"native_terminal"`），回答返回 `not_owner`。ACP 没有接收者的权限请求只传元信息、只能 deny。Claude 在委派持有期间自行开启的回合（后台任务通知、ScheduleWakeup）以 `owner_operation_id`＋`followup_execution` 上报，由原生 `ResultMessage` 收尾；ACP v1 不报告自发回合结束，因此回合外进展（`tool_call`、`plan`、`usage_update` 等）和范围内自动批准的权限只记入原持有操作的时间线，不开启无法自动结束的运行中 `followup`（避免后台续跑结束后空闲会话永久标为运行中）；只有真正需要回答的回合外权限请求才开启 `followup`，回答或撤回后即以 `native_turn_end_not_reported` 收尾。owner 被 detach 后转为无主。

**活会话与交接**：恢复一个连接器不持有的 Claude 会话前读会话注册表，活着就返回 `session_live_elsewhere`（可选 `fork`、`handoff`）；`fork:true` 以 `fork_session` 得到新会话，原会话不动。检测与打开之间有竞态，不对用户文件加锁。detach 带 `release:true` 时在回合边界关闭 Yuki 持有的原生进程（Claude SDK 客户端；ACP 会话或进程；Codex 只退订自己的客户端，从不动 daemon），用户可以 `claude --resume`／`codex resume` 接回而不分叉。

## 协议 4：原回执、持续监督与断流恢复（历史基线）

Bot 与 Connector 0.4.0 配套升级，WSS hello 使用 `protocol_version=4`。原 device、instance、
session、execution、operation ID 和 journal 保留。旧 watch 在升级时明确保留单轮范围；新 watch
只给 session 时观察后续各轮，单轮结束只是一条进度。detach 或原 Work 结束时退出监督，不关闭
用户的原生会话。指定 execution 的 watch 不追踪其他轮次。

Bot 主动停机时，[YukiServer](../../src/yuki/main.py) 在 Uvicorn 排空连接前标明服务正在关闭。WebSocket 仍正常移除并释放待决 RPC。关机引起的断开不记作设备掉线，不向父任务投递 `device_offline`；正常运行时设备自行断开仍按原操作记录。重连沿用原操作和回执。见[双向断线验收](../../tests/integration/test_bot_connector_shutdown_e2e.py)。

本机 journal 保存原命令、原响应与最新回执。事件和响应沿同一个 SQLite sequence 排序，
事件附带完整 `operation_state`，查询返回同一份投影。服务器按 `state_sequence` 接纳新事实，
不再靠事件有没有再次携带 admitted 来猜状态。断流变成 unknown，已确认接纳和原 ID 保留；
迟到进度不会复活完成或 detached 的观察。原命令是否成功仍不明确时，按原 client ID 查证，
不重发 prompt 或 queue。

实例分别启动，连接状态通过原 socket 的 catalog 更新。Codex 的正常 EOF、异常断开和 proxy
退出进入同一条恢复链，重连所选原 owner 后恢复 journal 中的观察。原生问题属于产生它的
RPC 连接；重连后即使请求数字重复，也不能用旧问题的回答批准新请求。Claude SDK 和 ACP
失去自己持有的执行流时记录 unknown，不声称可以接管已经消失的旧进程。

设备离线和原生实例离线分别呈现；设备离线时，未结束操作的查询返回 unknown，并附最后
确认的原回执。连接和断流事实进入原 Work 输入，由 Main 决定是否通过 send 汇报。任务没有
独立的 reporting 模式；日常聊天的 engage=quiet 和 SELF 安静工作的规则仍保留。

重要事件按 sequence 逐条从 journal 读取并流水发送，流量由 WebSocket 写入背压控制。
ACK 只在服务器提交后删除本机原件，不再阻塞下一条发送。断网重传未 ACK 原事件，不重派
原生操作；读端继续处理 RPC。事件发送、目录发送或读取任一退出，都结束该连接，避免看似
在线却不再上传进度。旧协议事件在服务端已提交但 ACK 丢失时，升级重传仍认原 event_id 和
原事实，不重复生成 Work 输入。

原生完整 diff 不作为持久进度上传；保留文件路径、命令结果、计划、问题、子 Agent 和工具
调用里程碑。需要细节时显式查询原生历史。以上为实现合同，实际测试与上线回执见本次交付记录。
